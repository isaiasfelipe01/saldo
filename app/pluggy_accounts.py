"""A conta Pluggy de cada pessoa.

O banco de dados é compartilhado, a conta Pluggy não: cada usuário informa o próprio Client ID e Client Secret.
Só o dono dos primeiros dados usa as chaves configuradas no servidor. Ninguém mais cai nelas por engano.
O Client Secret é guardado criptografado e nunca é devolvido por nenhuma rota.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Optional

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth import LEGACY_USER_ID, current_user_id
from app.config import settings
from app.pluggy import PluggyClient, PluggyError

MISSING = "Antes de conectar um banco, informe as chaves da sua conta Pluggy em Ajustes, Minha conta Pluggy."


class SupabaseCredentials:
    def _t(self):
        from app.database import supabase_client
        return supabase_client.table("pluggy_credentials")

    def get(self, user_id: str) -> Optional[dict]:
        return (self._t().select("*").eq("user_id", user_id).limit(1).execute().data or [None])[0]

    def save(self, row: dict) -> None:
        self._t().upsert(row, on_conflict="user_id").execute()


store = SupabaseCredentials()


def _cipher() -> Fernet:
    """Chave derivada de um segredo que só o servidor tem. Se ele mudar, cada pessoa informa as chaves de novo."""
    base = settings.jwt_secret or f"{settings.supabase_service_role_key}|{settings.app_api_token}"
    if not base.strip("|"):
        raise HTTPException(status_code=503, detail="Servidor sem chave de criptografia configurada.")
    key = hmac.new(base.encode("utf-8"), b"saldo-pluggy-secret-v1", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt(secret: str) -> str:
    return _cipher().encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt(value: str) -> str:
    try:
        return _cipher().decrypt(value.encode("ascii")).decode("utf-8")
    except InvalidToken as error:
        raise HTTPException(status_code=409, detail="Informe de novo as chaves da sua conta Pluggy em Ajustes.") from error


def client_for(user_id: str) -> PluggyClient:
    """O cliente da conta Pluggy desta pessoa."""
    if user_id == LEGACY_USER_ID:
        if not settings.pluggy_client_id or not settings.pluggy_client_secret:
            raise HTTPException(status_code=503, detail="Pluggy não configurada no servidor.")
        return PluggyClient(settings.pluggy_client_id, settings.pluggy_client_secret)
    row = store.get(user_id)
    if not row:
        raise HTTPException(status_code=409, detail=MISSING)
    return PluggyClient(row["client_id"], decrypt(row["client_secret_enc"]))


def status(user_id: str) -> dict:
    """De onde vêm as chaves: `server` (dono), `own` (as próprias) ou `none`. Nunca inclui o segredo."""
    if user_id == LEGACY_USER_ID:
        return {"source": "server", "client_id": None}
    row = store.get(user_id)
    return {"source": "own", "client_id": row["client_id"]} if row else {"source": "none", "client_id": None}


def check_credentials(client: PluggyClient) -> None:
    """Faz o login na Pluggy antes de guardar, para a pessoa saber na hora se copiou errado."""
    try:
        client._get_api_key()
    except PluggyError as error:
        cause = error.__cause__
        if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code < 500 and cause.response.status_code != 429:
            raise HTTPException(status_code=422, detail="A Pluggy não aceitou essas chaves. Copie o Client ID e o Client Secret de novo.") from error
        raise HTTPException(status_code=502, detail="A Pluggy está indisponível agora. Tente salvar de novo em alguns minutos.") from error


router = APIRouter(prefix="/pluggy", tags=["conta Pluggy"])


class CredentialsInput(BaseModel):
    client_id: str = Field(max_length=200)
    client_secret: str = Field(max_length=400)


@router.get("/account")
def get_account(user_id: str = Depends(current_user_id)):
    return status(user_id)


@router.put("/account")
def put_account(data: CredentialsInput, user_id: str = Depends(current_user_id)):
    if user_id == LEGACY_USER_ID:
        raise HTTPException(status_code=400, detail="Sua conta já usa as chaves configuradas no servidor.")
    client_id, secret = data.client_id.strip(), data.client_secret.strip()
    if not client_id or not secret:
        raise HTTPException(status_code=422, detail="Informe o Client ID e o Client Secret.")
    check_credentials(PluggyClient(client_id, secret))
    store.save({"user_id": user_id, "client_id": client_id, "client_secret_enc": encrypt(secret),
                "updated_at": datetime.now(timezone.utc).isoformat()})
    return status(user_id)
