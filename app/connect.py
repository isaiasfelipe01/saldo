"""Conexão de bancos pela Pluggy dentro do app: token do widget, página da WebView e retorno do OAuth.

Cada token do widget já nasce preso ao usuário logado (`clientUserId`), e um banco conectado só pode ser registrado
por quem o conectou. O app abre `GET /pluggy/connect` numa WebView e recebe o resultado por uma ponte JavaScript.
"""

from __future__ import annotations

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.auth import LEGACY_USER_ID
from app.config import settings
from app.database import supabase_client
from app.mobile import _user_id
from app.pluggy import PluggyClient, PluggyError

# Versão fixada do widget da Pluggy (a "latest" poderia mudar sem aviso).
CONNECT_SDK = "https://cdn.pluggy.ai/pluggy-connect/v2.8.2/pluggy-connect.js"

router = APIRouter(tags=["conexão de bancos"])


class ConnectTokenInput(BaseModel):
    """Para atualizar um banco já conectado (pedir a senha de novo), informe o item."""
    item_id: Optional[UUID] = None


def public_base(request: Request) -> str:
    """Endereço público do servidor (atrás do proxy do Vercel o esquema vem em X-Forwarded-Proto)."""
    if settings.public_url:
        return settings.public_url.rstrip("/")
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto.split(',')[0].strip()}://{host.split(',')[0].strip()}"


def oauth_redirect(base: str) -> Optional[str]:
    """A Pluggy só aceita HTTPS (ou deep link) como retorno do OAuth; localhost e http são recusados."""
    return f"{base}/pluggy/callback" if base.startswith("https://") else None


def connect_payload(user_id: str, base: str, item_id: Optional[str] = None) -> dict:
    options: dict = {"clientUserId": user_id, "avoidDuplicates": True}
    redirect = oauth_redirect(base)
    if redirect:
        options["oauthRedirectUri"] = redirect
    payload: dict = {"options": options}
    if item_id:
        payload["itemId"] = item_id
    return payload


def check_item_owner(item: dict, user_id: str, registered_to: Optional[str]) -> None:
    """Só quem criou a conexão a registra. Itens antigos (sem clientUserId) são só do primeiro dono dos dados."""
    if registered_to and registered_to != user_id:
        raise HTTPException(status_code=409, detail="Esta instituição já está conectada a outra conta.")
    created_by = item.get("clientUserId")
    if created_by:
        if created_by != user_id:
            raise HTTPException(status_code=403, detail="Esta conexão foi criada por outro usuário.")
    elif user_id != LEGACY_USER_ID:
        raise HTTPException(status_code=403, detail="Esta conexão não foi criada por este usuário.")


def registered_owner(item_id: str) -> Optional[str]:
    rows = supabase_client.table("pluggy_connections").select("user_id").eq("item_id", item_id).limit(1).execute().data or []
    return str(rows[0]["user_id"]) if rows else None


def _client() -> PluggyClient:
    if not settings.pluggy_client_id or not settings.pluggy_client_secret:
        raise HTTPException(status_code=503, detail="Pluggy não configurada no servidor.")
    return PluggyClient(settings.pluggy_client_id, settings.pluggy_client_secret)


@router.post("/pluggy/connect-token")
def create_connect_token(request: Request, data: Optional[ConnectTokenInput] = None, user_id: str = Depends(_user_id)):
    item_id = str(data.item_id) if data and data.item_id else None
    if item_id and registered_owner(item_id) != user_id:
        raise HTTPException(status_code=404, detail="Conexão financeira não encontrada.")
    try:
        token = _client()._request("POST", "/connect_token", json=connect_payload(user_id, public_base(request), item_id))
    except PluggyError as error:
        raise HTTPException(status_code=error.status_code if 400 <= error.status_code < 600 else 502, detail=str(error)) from error
    return {"access_token": token["accessToken"], "include_sandbox": settings.pluggy_include_sandbox,
            "update_item": item_id}


# --------------------------------------------------------------------------- páginas da WebView

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}

_CONNECT_PAGE = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Conectar banco</title>
<style>
  html, body { height: 100%; margin: 0; }
  body { font: 16px system-ui, sans-serif; background: #F6F4EF; color: #16181D; }
  body.dark { background: #0F1115; color: #F1EFE8; }
  #status { display: flex; align-items: center; justify-content: center; height: 100%; padding: 24px; text-align: center; }
</style>
</head>
<body>
<div id="status">Abrindo a Pluggy…</div>
<script src="__SDK__" onerror="fail('Não foi possível carregar a Pluggy. Confira a internet e tente de novo.')"></script>
<script>
  // O app abre esta página com os dados no fragmento (#token=...), que nunca chega ao servidor.
  var args = new URLSearchParams(location.hash.slice(1));
  if (args.get('theme') === 'dark') document.body.classList.add('dark');

  function send(type, data) {
    var message = JSON.stringify(Object.assign({ type: type }, data || {}));
    if (window.SaldoApp && window.SaldoApp.post) window.SaldoApp.post(message);
  }
  function fail(text) {
    document.getElementById('status').textContent = text;
    send('error', { message: text });
  }
  function itemOf(value) { return value && value.item ? { itemId: value.item.id, status: value.item.status } : {}; }

  window.addEventListener('load', function () {
    var token = args.get('token');
    if (!token) return fail('Faltou o código de acesso. Volte e tente de novo.');
    if (typeof PluggyConnect === 'undefined') return;   // o onerror do script já avisou
    try {
      var connect = new PluggyConnect({
        connectToken: token,
        includeSandbox: args.get('sandbox') === '1',
        updateItem: args.get('update') || undefined,
        language: 'pt',
        theme: args.get('theme') === 'dark' ? 'dark' : 'light',
        forceOauthInBrowser: true,
        onSuccess: function (value) { send('success', itemOf(value)); },
        onError: function (error) {
          var data = itemOf(error && error.data);
          data.message = (error && error.message) || 'Não foi possível conectar.';
          data.code = (error && error.code) || null;
          send('error', data);
        },
        onClose: function () { send('close'); },
        onEvent: function (event) { if (event && event.item) send('item', itemOf(event)); }
      });
      connect.init();
      document.getElementById('status').style.display = 'none';
      send('ready');
    } catch (error) {
      fail('Não foi possível abrir a Pluggy: ' + error.message);
    }
  });
</script>
</body>
</html>
"""

_CALLBACK_PAGE = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Voltando ao app</title>
<style>
  body { font: 17px system-ui, sans-serif; background: #F6F4EF; color: #16181D; margin: 0; display: flex;
         align-items: center; justify-content: center; min-height: 100vh; text-align: center; padding: 24px; }
  a { display: inline-block; margin-top: 18px; padding: 14px 24px; border-radius: 14px; background: #16181D; color: #fff;
      text-decoration: none; font-weight: 600; }
</style>
</head>
<body>
<div>
  <h1 style="font-size:22px;margin:0 0 8px">Autorização concluída</h1>
  <p style="margin:0;color:#6A6F7A">Volte ao app Saldo para terminar a conexão.</p>
  <a id="open" href="saldo://pluggy/callback">Voltar ao app</a>
</div>
<script>
  var target = 'saldo://pluggy/callback' + location.search;
  document.getElementById('open').href = target;
  setTimeout(function () { location.href = target; }, 400);
</script>
</body>
</html>
"""


@router.get("/pluggy/connect", response_class=HTMLResponse, include_in_schema=False)
def connect_page():
    return HTMLResponse(_CONNECT_PAGE.replace("__SDK__", CONNECT_SDK), headers=_HEADERS)


@router.get("/pluggy/callback", response_class=HTMLResponse, include_in_schema=False)
def callback_page():
    return HTMLResponse(_CALLBACK_PAGE, headers=_HEADERS)
