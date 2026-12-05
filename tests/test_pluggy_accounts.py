import uuid

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, pluggy_accounts as accounts
from app.current import app
from app.pluggy import PluggyError

ANA, BIA = str(uuid.uuid4()), str(uuid.uuid4())


class Memory:
    def __init__(self):
        self.rows = {}

    def get(self, user_id):
        return self.rows.get(user_id)

    def save(self, row):
        self.rows[row["user_id"]] = row


@pytest.fixture
def memory(monkeypatch):
    fake = Memory()
    monkeypatch.setattr(accounts, "store", fake)
    monkeypatch.setattr(accounts.settings, "jwt_secret", "segredo-de-teste")
    monkeypatch.setattr(accounts.settings, "pluggy_client_id", "id-do-servidor")
    monkeypatch.setattr(accounts.settings, "pluggy_client_secret", "segredo-do-servidor")
    monkeypatch.setattr(accounts, "check_credentials", lambda client: None)
    yield fake
    app.dependency_overrides.clear()


def http_as(user_id):
    app.dependency_overrides[auth.current_user_id] = lambda: user_id
    return TestClient(app)


def test_only_the_owner_uses_the_server_keys(memory):
    assert accounts.client_for(auth.LEGACY_USER_ID).client_id == "id-do-servidor"
    with pytest.raises(HTTPException) as error:
        accounts.client_for(ANA)
    assert error.value.status_code == 409


def test_each_person_uses_their_own_keys_and_the_secret_is_stored_encrypted(memory):
    response = http_as(ANA).put("/pluggy/account", json={"client_id": " id-ana ", "client_secret": "segredo-ana"})

    assert response.status_code == 200 and response.json() == {"source": "own", "client_id": "id-ana"}
    assert "segredo-ana" not in str(memory.rows) and "segredo-ana" not in response.text
    client = accounts.client_for(ANA)
    assert (client.client_id, client.client_secret) == ("id-ana", "segredo-ana")
    # Outra pessoa não vê nem usa as chaves da Ana.
    assert http_as(BIA).get("/pluggy/account").json() == {"source": "none", "client_id": None}
    with pytest.raises(HTTPException):
        accounts.client_for(BIA)


def test_the_owner_cannot_replace_the_server_keys_by_accident(memory):
    owner = http_as(auth.LEGACY_USER_ID)
    assert owner.get("/pluggy/account").json()["source"] == "server"
    assert owner.put("/pluggy/account", json={"client_id": "x", "client_secret": "y"}).status_code == 400
    assert memory.rows == {}


def test_connecting_without_keys_explains_what_to_do(memory, monkeypatch):
    response = http_as(ANA).post("/pluggy/connect-token")
    assert response.status_code == 409 and "Minha conta Pluggy" in response.json()["detail"]


def test_the_account_routes_need_login(memory):
    app.dependency_overrides.clear()
    assert TestClient(app).get("/pluggy/account").status_code == 401


@pytest.mark.parametrize("pluggy_status, expected", [(401, 422), (400, 422), (503, 502), (429, 502)])
def test_bad_keys_are_told_apart_from_an_unstable_pluggy(pluggy_status, expected):
    class Failing:
        def _get_api_key(self):
            request = httpx.Request("POST", "https://api.pluggy.ai/auth")
            cause = httpx.HTTPStatusError("x", request=request, response=httpx.Response(pluggy_status, request=request))
            raise PluggyError("falhou") from cause

    with pytest.raises(HTTPException) as error:
        accounts.check_credentials(Failing())
    assert error.value.status_code == expected
