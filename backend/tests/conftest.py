"""Общая настройка тестов.

`app.main` читает JWT_SECRET/NAMESPACE на уровне модуля, а тесты поднимают
TestClient. Переменные выставляются здесь, до первого импорта приложения,
чтобы набор не зависел от порядка файлов и от окружения CI.
"""

from __future__ import annotations

import os

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-for-testing")
os.environ.setdefault(
    "MASTER_ENCRYPTION_KEY",
    "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
)
# Тесты не должны ходить в Kubernetes API: get_clients подменяется там, где
# нужен (test_zones, test_zone_update).
os.environ.setdefault("DNSADMIN_DB_PATH", "/tmp/dnsadmin-test.db")
