"""Аутентификация API: JWT (UI/админ) и scoped API-токены (агенты).

Токен агента — непрозрачная строка `dnsa_...`, в БД хранится только sha256.
Область действия:
  - `read`  — только GET/HEAD/OPTIONS;
  - `write` — мутации;
  - `zones`  — список зон (или `["*"]`), к которым разрешены мутации.
"""

from __future__ import annotations

import datetime
import os
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import db as _db

JWT_ALGORITHM = "HS256"
bearer_scheme = HTTPBearer(auto_error=False)

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def authenticate(cred: HTTPAuthorizationCredentials | None) -> dict[str, Any]:
    if cred is None or cred.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Требуется Bearer-токен",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = cred.credentials
    secret = os.environ.get("JWT_SECRET", "")

    # 1) JWT администратора (UI)
    if secret and token.count(".") == 2:
        try:
            payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
        except jwt.PyJWTError:
            payload = None
        if payload and payload.get("sub"):
            return {
                "sub": payload["sub"],
                "kind": "user",
                "scope": "write",
                "zones": ["*"],
                "token_id": None,
            }

    # 2) Одноразово выданный API-токен
    if token.startswith(_db.TOKEN_PREFIX):
        rec = _db.get_api_token(token)
        if rec is None:
            raise HTTPException(status_code=401, detail="Неверный или отозванный токен")
        expires_at = rec.get("expires_at")
        if expires_at:
            try:
                exp = datetime.datetime.fromisoformat(str(expires_at))
            except ValueError:
                exp = None
            if exp is not None and exp < datetime.datetime.utcnow():
                raise HTTPException(status_code=401, detail="Срок действия токена истёк")
        _db.touch_api_token(rec["id"])
        return {
            "sub": f"token:{rec['name']}",
            "kind": "token",
            "scope": rec.get("scope") or "read",
            "zones": _db.safe_json_list(rec.get("zones")) or ["*"],
            "token_id": rec["id"],
            "raw_token": token,
        }

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Неверный или просроченный токен",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _check_zone_scope(principal: dict[str, Any], request: Request) -> None:
    if principal["kind"] != "token":
        return
    zones = principal.get("zones") or ["*"]
    if "*" in zones:
        return
    zone = request.path_params.get("zone_name")
    if zone is None:
        # Не зонный эндпоинт (knot.conf, серверы, токены): мутации запрещены.
        if request.method in _MUTATING_METHODS:
            raise HTTPException(
                status_code=403,
                detail="Токен ограничен зонами; мутации вне зон запрещены",
            )
        return
    if zone.strip().rstrip(".") not in zones:
        raise HTTPException(
            status_code=403,
            detail=f"Токен не имеет доступа к зоне {zone}",
        )


def require_user(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict[str, Any]:
    """Зависимость FastAPI: JWT админа или API-токен, с проверкой области."""
    principal = authenticate(cred)
    if principal["kind"] == "token":
        if request.method in _MUTATING_METHODS and principal.get("scope") != "write":
            raise HTTPException(
                status_code=403,
                detail="Токен только для чтения (scope=read)",
            )
        _check_zone_scope(principal, request)
    return principal


def require_admin(
    principal: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Только администратор (JWT из UI), не API-токен."""
    if principal.get("kind") != "user":
        raise HTTPException(status_code=403, detail="Требуются права администратора")
    return principal
