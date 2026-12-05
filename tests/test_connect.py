"""Conexão de bancos: token do widget preso ao usuário, de quem é cada banco e as páginas da WebView."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, connect
from app.auth import LEGACY_USER_ID
from app.current import app

USER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


def request(headers=None, scheme="http", netloc="testserver"):
    return SimpleNamespace(headers=headers or {}, url=SimpleNamespace(scheme=scheme, netloc=netloc))


def test_the_public_address_comes_from_the_proxy_headers_or_a_setting(monkeypatch):
    monkeypatch.setattr(connect.settings, "public_url", "")
    assert connect.public_base(request({"x-forwarded-proto": "https", "x-forwarded-host": "saldo.example.app"})) == "https://saldo.example.app"
    assert connect.public_base(request({"host": "10.0.2.2:8000"})) == "http://10.0.2.2:8000"
    assert connect.public_base(request({"x-forwarded-proto": "https, http", "x-forwarded-host": "a.app, b.app"})) == "https://a.app"

    monkeypatch.setattr(connect.settings, "public_url", "https://meu-dominio.app/")
    assert connect.public_base(request()) == "https://meu-dominio.app"


def test_the_token_is_tied_to_the_user_and_oauth_return_needs_https():
    secure = connect.connect_payload(USER, "https://saldo.example.app")
    assert secure == {"options": {"clientUserId": USER, "avoidDuplicates": True,
                                  "oauthRedirectUri": "https://saldo.example.app/pluggy/callback"}}

    local = connect.connect_payload(USER, "http://10.0.2.2:8000")
    assert "oauthRedirectUri" not in local["options"] and local["options"]["clientUserId"] == USER

    update = connect.connect_payload(USER, "https://saldo.example.app", item_id="abc")
    assert update["itemId"] == "abc"


@pytest.mark.parametrize("item_owner, registered_to, user, allowed", [
    (USER, None, USER, True),                       # conectou e ainda não registrou
    (USER, USER, USER, True),                       # registrando de novo (atualização)
    (OTHER, None, USER, False),                     # o banco foi conectado por outra pessoa
    (USER, OTHER, USER, False),                     # já registrado na conta de outra pessoa
    (None, None, LEGACY_USER_ID, True),             # banco antigo, sem dono: do primeiro dono dos dados
    (None, LEGACY_USER_ID, LEGACY_USER_ID, True),
    (None, None, USER, False),                      # banco antigo, sem dono: ninguém mais pode pegar
])
def test_only_who_connected_a_bank_can_register_it(item_owner, registered_to, user, allowed):
    item = {"id": "i1", "clientUserId": item_owner} if item_owner else {"id": "i1"}
    if allowed:
        connect.check_item_owner(item, user, registered_to)
    else:
        with pytest.raises(HTTPException) as error:
            connect.check_item_owner(item, user, registered_to)
        assert error.value.status_code in (403, 409)


class FakePluggy:
    def __init__(self):
        self.calls = []

    def _request(self, method, path, json=None, **_):
        self.calls.append((method, path, json))
        return {"accessToken": "token-do-widget"}


@pytest.fixture
def client(monkeypatch):
    fake = FakePluggy()
    monkeypatch.setattr(connect, "client_for", lambda user_id: fake)
    monkeypatch.setattr(connect, "registered_owner", lambda item_id: USER if item_id == ITEM else None)
    app.dependency_overrides[auth.current_user_id] = lambda: USER
    yield TestClient(app), fake
    app.dependency_overrides.clear()


ITEM = str(uuid.uuid4())


def test_the_endpoint_asks_pluggy_for_a_token_tied_to_the_logged_user(client, monkeypatch):
    http, fake = client
    monkeypatch.setattr(connect.settings, "pluggy_include_sandbox", True)

    response = http.post("/pluggy/connect-token", headers={"x-forwarded-proto": "https", "x-forwarded-host": "saldo.example.app"})

    assert response.status_code == 200
    assert response.json() == {"access_token": "token-do-widget", "include_sandbox": True, "update_item": None}
    method, path, payload = fake.calls[0]
    assert (method, path) == ("POST", "/connect_token")
    assert payload["options"]["clientUserId"] == USER
    assert payload["options"]["oauthRedirectUri"] == "https://saldo.example.app/pluggy/callback"


def test_updating_a_bank_needs_it_to_belong_to_the_logged_user(client):
    http, fake = client

    mine = http.post("/pluggy/connect-token", json={"item_id": ITEM})
    assert mine.status_code == 200 and mine.json()["update_item"] == ITEM and fake.calls[0][2]["itemId"] == ITEM

    theirs = http.post("/pluggy/connect-token", json={"item_id": str(uuid.uuid4())})
    assert theirs.status_code == 404 and len(fake.calls) == 1


def test_the_token_endpoint_needs_login():
    app.dependency_overrides.clear()
    assert TestClient(app).post("/pluggy/connect-token").status_code == 401


def test_the_connect_page_loads_the_pinned_widget_and_talks_to_the_app():
    page = TestClient(app).get("/pluggy/connect")

    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert page.headers["cache-control"] == "no-store"
    html = page.text
    assert connect.CONNECT_SDK in html and "SaldoApp" in html and "forceOauthInBrowser: true" in html
    assert "location.hash" in html and "__SDK__" not in html   # o token vem no fragmento, que não chega ao servidor
    for kind in ("success", "error", "close", "ready", "item"):
        assert f"'{kind}'" in html


def test_the_callback_page_hands_the_user_back_to_the_app():
    page = TestClient(app).get("/pluggy/callback")

    assert page.status_code == 200 and "saldo://pluggy/callback" in page.text


def test_an_item_made_in_the_persons_own_dashboard_is_accepted_but_never_someone_elses():
    someone = str(uuid.uuid4())
    connect.check_item_owner({}, someone, None, own_account=True)
    for item, registered in (({"clientUserId": str(uuid.uuid4())}, None), ({}, str(uuid.uuid4()))):
        with pytest.raises(HTTPException):
            connect.check_item_owner(item, someone, registered, own_account=True)
