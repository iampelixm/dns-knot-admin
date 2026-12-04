<template>
  <el-container class="layout">
    <el-header class="header">
      <div class="title-row">
        <div class="title">dnsadmin</div>
        <nav class="nav-links">
          <router-link class="nav-link" to="/">Зоны</router-link>
          <router-link class="nav-link" to="/dns-servers">DNS-серверы</router-link>
          <router-link class="nav-link" to="/tsig-keys">TSIG-ключи</router-link>
          <router-link class="nav-link" to="/knot-conf">knot.conf</router-link>
          <router-link class="nav-link" to="/ingress-wizard">Ingress</router-link>
        </nav>
      </div>
      <el-button link type="danger" @click="logout">Выйти</el-button>
    </el-header>

    <el-main>
      <el-alert type="info" :closable="false" show-icon class="mb12">
        Ключи хранятся только в Secret <b>knot-axfr</b>. Здесь задаётся назначение
        (<code>transfer</code> / <code>update</code>) и <b>область действия</b> —
        для каких зон ключ работает. Отзыв убирает ключ из Secret, остальные не
        затрагиваются.
      </el-alert>

      <el-card shadow="never">
        <template #header>
          <div class="card-header">
            <span class="card-title">TSIG-ключи</span>
            <el-button size="small" :loading="loading" style="margin-left:auto;margin-right:8px" @click="load">
              Обновить
            </el-button>
            <el-button size="small" type="primary" @click="openCreate">Новый ключ</el-button>
          </div>
        </template>

        <el-table :data="keys" border size="small" v-loading="loading" empty-text="Ключей нет">
          <el-table-column label="ID" min-width="150">
            <template #default="{ row }">
              <span class="mono">{{ row.key_id }}</span>
              <el-tag v-if="row.drift" size="small" type="warning" style="margin-left:6px">
                {{ row.drift }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="Алгоритм" prop="algorithm" width="130" />
          <el-table-column label="Назначение" width="130">
            <template #default="{ row }">
              <el-tag size="small" :type="scopeType(row.scope)">{{ scopeLabel(row.scope) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="Действия (ACL)" min-width="220">
            <template #default="{ row }">
              <el-tag
                v-for="a in row.acls"
                :key="a.id"
                size="small"
                :type="a.action === 'update' ? 'warning' : 'success'"
                effect="plain"
                style="margin-right:4px"
              >
                {{ a.action }}: {{ a.address?.length ? a.address.join(', ') : 'любой' }}
              </el-tag>
              <span v-if="!row.acls.length" class="muted">нет ACL</span>
            </template>
          </el-table-column>
          <el-table-column label="Зоны" min-width="180">
            <template #default="{ row }">
              <el-tag v-for="z in row.zones" :key="z" size="small" style="margin-right:4px">{{ z }}</el-tag>
              <span v-if="!row.zones.length" class="muted">не закреплён</span>
            </template>
          </el-table-column>
          <el-table-column label="Статус" width="110" align="center">
            <template #default="{ row }">
              <el-tag v-if="row.status === 'active'" type="success" size="small">активен</el-tag>
              <el-tag v-else type="info" size="small">отозван</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="Действия" min-width="280">
            <template #default="{ row }">
              <el-button size="small" @click="openSecret(row)">Показать секрет</el-button>
              <el-button size="small" @click="openZones(row)">Зоны</el-button>
              <el-button
                v-if="row.status === 'active' && row.in_secret"
                size="small"
                type="warning"
                @click="revoke(row)"
              >Отозвать</el-button>
              <el-button size="small" type="danger" link @click="remove(row)">Удалить</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-card>
    </el-main>
    <AppFooter />
  </el-container>

  <!-- Создание ключа -->
  <el-dialog v-model="createVisible" title="Новый TSIG-ключ" width="760px" @closed="resetCreate">
    <el-form label-position="top">
      <el-row :gutter="12">
        <el-col :span="10">
          <el-form-item label="ID ключа">
            <el-input v-model="form.key_id" class="mono" placeholder="пусто = сгенерировать" />
          </el-form-item>
        </el-col>
        <el-col :span="7">
          <el-form-item label="Алгоритм">
            <el-select v-model="form.algorithm" style="width:100%">
              <el-option v-for="a in meta?.algorithms ?? ['hmac-sha256']" :key="a" :label="a" :value="a" />
            </el-select>
          </el-form-item>
        </el-col>
        <el-col :span="7">
          <el-form-item label="Назначение">
            <el-select v-model="form.scope" style="width:100%" @change="onScopeChange">
              <el-option label="AXFR (transfer)" value="axfr" />
              <el-option label="DNS Update" value="dns_update" />
              <el-option label="Оба" value="both" />
            </el-select>
          </el-form-item>
        </el-col>
      </el-row>
      <el-form-item label="Описание">
        <el-input v-model="form.description" placeholder="например: вторичка master, cert-manager" />
      </el-form-item>

      <el-divider content-position="left">ACL и область действия</el-divider>
      <p class="muted small-p" style="margin:0 0 8px">
        ACL ограничивает, <i>кто</i> и <i>что</i> может делать; «Зоны» — для каких зон
        ключ активен. Без зон ключ не действует ни на одну зону.
      </p>
      <el-alert
        v-if="scopeAllows('update') && form.acls.some(a => a.action === 'update' && !a.address.length)"
        type="warning"
        :closable="false"
        show-icon
        class="mb12"
        title="ACL update без адресов разрешает обновление любому, кто знает секрет. Укажите IP/CIDR."
      />
      <div v-for="(a, i) in form.acls" :key="i" class="acl-row">
        <el-row :gutter="8" align="middle">
          <el-col :span="7">
            <el-input v-model="a.id" class="mono" placeholder="id ACL" />
          </el-col>
          <el-col :span="5">
            <el-select v-model="a.action" style="width:100%">
              <el-option
                v-for="act in allowedActions"
                :key="act" :label="act" :value="act"
              />
            </el-select>
          </el-col>
          <el-col :span="7">
            <el-select
              v-model="a.address"
              multiple filterable allow-create default-first-option
              collapse-tags collapse-tags-tooltip
              placeholder="IP/CIDR, пусто = любой"
              style="width:100%"
            />
          </el-col>
          <el-col :span="5">
            <el-button type="danger" link size="small" @click="form.acls.splice(i, 1)">Убрать ACL</el-button>
          </el-col>
        </el-row>
        <el-form-item label="Зоны, где действует этот ACL" style="margin-top:6px">
          <el-select v-model="a.zones" multiple filterable style="width:100%" placeholder="выберите зоны">
            <el-option v-for="z in zones" :key="z" :label="z" :value="z" />
          </el-select>
        </el-form-item>
      </div>
      <el-button size="small" @click="addAcl">Добавить ACL</el-button>
    </el-form>

    <template #footer>
      <el-button @click="createVisible = false">Отмена</el-button>
      <el-button type="primary" :loading="creating" @click="create">Создать</el-button>
    </template>
  </el-dialog>

  <!-- Секрет -->
  <el-dialog v-model="secretVisible" title="Секрет TSIG" width="620px">
    <el-alert type="warning" :closable="false" show-icon class="mb12"
      title="Секрет показывается только по запросу. Скопируйте его в конфиг внешнего сервера." />
    <el-descriptions :column="1" border>
      <el-descriptions-item label="ID">{{ secretData.key_id }}</el-descriptions-item>
      <el-descriptions-item label="Алгоритм">{{ secretData.algorithm }}</el-descriptions-item>
      <el-descriptions-item label="Secret (base64)">
        <span class="mono">{{ secretData.secret }}</span>
      </el-descriptions-item>
    </el-descriptions>
    <template #footer>
      <el-button @click="secretVisible = false">Закрыть</el-button>
      <el-button type="primary" @click="copySecret">Копировать</el-button>
    </template>
  </el-dialog>

  <!-- Зоны -->
  <el-dialog v-model="zonesVisible" :title="`Область действия: ${zonesKey}`" width="620px">
    <p class="muted small-p">
      Ключ действует только на выбранные зоны (через его ACL в <code>zone[].acl</code>).
    </p>
    <el-alert
      v-if="!zonesKeyAcls.length"
      type="error" :closable="false" show-icon class="mb12"
      title="У ключа нет ACL — без ACL его нельзя привязать к зонам. Пересоздайте ключ с ACL."
    />
    <el-select v-model="zonesSel" multiple filterable style="width:100%">
      <el-option v-for="z in zones" :key="z" :label="z" :value="z" />
    </el-select>
    <template #footer>
      <el-button @click="zonesVisible = false">Отмена</el-button>
      <el-button
        type="primary" :disabled="!zonesKeyAcls.length"
        :loading="zonesSaving" @click="saveZones"
      >Сохранить</el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import AppFooter from "../components/AppFooter.vue";
import {
  AUTH_TOKEN_KEY,
  api,
  assignTsigZones,
  createTsigKey,
  deleteTsigKey,
  fetchTsigKeys,
  fetchTsigMeta,
  revealTsigSecret,
  revokeTsigKey,
  type CreateTsigAcl,
  type TsigKey,
  type TsigMetaResponse,
  type ZonesResponse,
} from "../api/client";
import { messageFromAxios } from "../utils/dns";

const router = useRouter();

const keys = ref<TsigKey[]>([]);
const zones = ref<string[]>([]);
const meta = ref<TsigMetaResponse | null>(null);
const loading = ref(false);

const SCOPE_LABEL: Record<string, string> = {
  axfr: "AXFR",
  dns_update: "Update",
  both: "AXFR + Update",
};

function scopeLabel(s: string): string {
  return SCOPE_LABEL[s] ?? s;
}

function scopeType(s: string): "success" | "warning" | "info" {
  if (s === "both") return "info";
  if (s === "dns_update") return "warning";
  return "success";
}

async function load() {
  loading.value = true;
  try {
    const [k, z] = await Promise.all([
      fetchTsigKeys(),
      api.get<ZonesResponse>("/api/zones"),
    ]);
    keys.value = k.keys;
    zones.value = z.data.zones.map((x) => x.name);
    if (!meta.value) meta.value = await fetchTsigMeta();
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось загрузить TSIG-ключи"));
  } finally {
    loading.value = false;
  }
}

// ---- create ----
const createVisible = ref(false);
const creating = ref(false);
const form = reactive<{
  key_id: string;
  algorithm: string;
  scope: string;
  description: string;
  acls: CreateTsigAcl[];
}>({ key_id: "", algorithm: "hmac-sha256", scope: "axfr", description: "", acls: [] });

const allowedActions = computed<string[]>(() => {
  if (form.scope === "both") return ["transfer", "update"];
  return [form.scope === "dns_update" ? "update" : "transfer"];
});

function scopeAllows(action: string): boolean {
  return allowedActions.value.includes(action);
}

function onScopeChange() {
  // Привести существующие ACL в соответствие с назначением.
  for (const a of form.acls) {
    if (!allowedActions.value.includes(a.action)) {
      a.action = allowedActions.value[0] as "transfer" | "update";
    }
  }
}

function addAcl() {
  const n = form.acls.length + 1;
  form.acls.push({
    id: `acl-${n}`,
    action: (allowedActions.value[0] as "transfer" | "update"),
    address: [],
    zones: [],
  });
}

function openCreate() {
  resetCreate();
  addAcl();
  createVisible.value = true;
}

function resetCreate() {
  form.key_id = "";
  form.algorithm = "hmac-sha256";
  form.scope = "axfr";
  form.description = "";
  form.acls = [];
}

function copyToClipboard(text: string, what: string) {
  if (!text) return;
  navigator.clipboard?.writeText(text).then(
    () => ElMessage.success(`${what} скопирован`),
    () => ElMessage.error("Не удалось скопировать"),
  );
}

async function create() {
  if (!form.acls.length) {
    ElMessage.error("Добавьте хотя бы один ACL");
    return;
  }
  creating.value = true;
  try {
    const res = await createTsigKey({
      key_id: form.key_id.trim() || undefined,
      algorithm: form.algorithm,
      scope: form.scope,
      description: form.description,
      acls: form.acls.map((a) => ({
        id: a.id.trim(),
        action: a.action,
        address: a.address,
        zones: a.zones,
      })),
    });
    ElMessage.success(`Ключ ${res.key_id} создан`);
    secretData.value = { key_id: res.key_id, algorithm: res.algorithm, secret: res.secret };
    secretVisible.value = true;
    createVisible.value = false;
    await load();
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось создать ключ"));
  } finally {
    creating.value = false;
  }
}

// ---- secret ----
const secretVisible = ref(false);
const secretData = ref({ key_id: "", algorithm: "", secret: "" });

async function openSecret(row: TsigKey) {
  secretData.value = { key_id: row.key_id, algorithm: row.algorithm, secret: "" };
  try {
    const data = await revealTsigSecret(row.key_id);
    secretData.value = { key_id: data.key_id, algorithm: data.algorithm, secret: data.secret };
    secretVisible.value = true;
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось прочитать секрет"));
  }
}

function copySecret() {
  copyToClipboard(secretData.value.secret, "Секрет");
}

// ---- zones ----
const zonesVisible = ref(false);
const zonesSaving = ref(false);
const zonesKey = ref("");
const zonesSel = ref<string[]>([]);

const zonesKeyAcls = computed(() => {
  const k = keys.value.find((x) => x.key_id === zonesKey.value);
  return k?.acls ?? [];
});

function openZones(row: TsigKey) {
  zonesKey.value = row.key_id;
  zonesSel.value = [...row.zones];
  zonesVisible.value = true;
}

async function saveZones() {
  zonesSaving.value = true;
  try {
    await assignTsigZones(zonesKey.value, zonesSel.value);
    ElMessage.success("Область действия сохранена, Knot перезапускается");
    zonesVisible.value = false;
    await load();
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось сохранить область действия"));
  } finally {
    zonesSaving.value = false;
  }
}

// ---- revoke / delete ----
async function revoke(row: TsigKey) {
  const used = row.zones.length ? ` Зоны: ${row.zones.join(", ")}.` : "";
  try {
    await ElMessageBox.confirm(
      `Отозвать «${row.key_id}»? Ключ будет удалён из Secret, остальные ключи не затронуты.${used}`,
      "Отзыв ключа",
      { confirmButtonText: "Отозвать", cancelButtonText: "Отмена", type: "warning" },
    );
  } catch {
    return;
  }
  try {
    await revokeTsigKey(row.key_id);
    ElMessage.success("Ключ отозван");
    await load();
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось отозвать ключ"));
  }
}

async function remove(row: TsigKey) {
  try {
    await ElMessageBox.confirm(
      `Удалить «${row.key_id}» и из Secret, и из истории?`,
      "Удаление ключа",
      { confirmButtonText: "Удалить", cancelButtonText: "Отмена", type: "warning" },
    );
  } catch {
    return;
  }
  try {
    await deleteTsigKey(row.key_id);
    ElMessage.success("Ключ удалён");
    await load();
  } catch (e) {
    ElMessage.error(messageFromAxios(e, "Не удалось удалить ключ"));
  }
}

function logout() {
  sessionStorage.removeItem(AUTH_TOKEN_KEY);
  router.push({ name: "login" });
}

onMounted(load);
</script>

<style scoped>
.layout {
  min-height: 100vh;
  flex-direction: column;
}
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  border-bottom: 1px solid var(--el-border-color);
  gap: 12px;
}
.title-row {
  display: flex;
  align-items: center;
  gap: 20px;
}
.title {
  font-size: 18px;
  font-weight: 600;
}
.nav-links {
  display: flex;
  gap: 14px;
}
.nav-link {
  color: var(--el-text-color-regular);
  text-decoration: none;
  font-size: 14px;
}
.nav-link.router-link-active {
  color: var(--el-color-primary);
  font-weight: 600;
}
.card-header {
  display: flex;
  align-items: center;
  gap: 8px;
}
.card-title {
  font-weight: 600;
}
.acl-row {
  padding: 10px;
  margin-bottom: 10px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}
.mb12 {
  margin-bottom: 12px;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.muted {
  color: var(--el-text-color-secondary);
}
.small-p {
  font-size: 12px;
}
</style>
