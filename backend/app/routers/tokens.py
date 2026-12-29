"""Выдача и отзыв API-токенов для агентов (только администратор из UI)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app import db as _db
from app.auth import require_admin

router = APIRouter(prefix="/api/tokens", tags=["API tokens"])


class TokenCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scope: str = Field(default="read", pattern="^(read|write)$")
    zones: list[str] = Field(default_factory=lambda: ["*"])
    expires_at: str | None = None


@router.get("")
def list_tokens(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """Список токенов (без секретов; плейнтекст показывается только при создании)."""
    return {"tokens": _db.list_api_tokens()}


@router.post("", status_code=201)
def create_token(
    body: TokenCreateBody,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        token = _db.create_api_token(
            name=body.name,
            scope=body.scope,
            zones=body.zones,
            expires_at=body.expires_at,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "status": "created",
        "token": token["token"],
        "id": token["id"],
        "name": token["name"],
        "scope": token["scope"],
        "zones": token["zones"],
        "expires_at": token["expires_at"],
        "warning": "Секрет показан один раз — сохраните его в менеджере секретов",
    }


@router.post("/{token_id}/revoke")
def revoke_token(
    token_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    if not _db.revoke_api_token(token_id):
        raise HTTPException(status_code=404, detail="Токен не найден или уже отозван")
    return {"status": "revoked", "id": token_id}


@router.delete("/{token_id}")
def delete_token(
    token_id: str,
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    if not _db.delete_api_token(token_id):
        raise HTTPException(status_code=404, detail="Токен не найден")
    return {"status": "deleted", "id": token_id}
