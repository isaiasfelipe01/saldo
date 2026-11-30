"""Login, cadastro por convite, sessões e convites, com um banco em memória no lugar do Supabase."""

import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException

from app import auth
from app.auth import LEGACY_USER_ID

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def signing_key(monkeypatch):
    monkeypatch.setattr(auth.settings, "jwt_secret", "chave-de-teste")


class MemoryStore:
    """Mesma interface de auth.SupabaseStore, guardada em dicionários."""

    def __init__(self):
        self.users = {LEGACY_USER_ID: {"id": LEGACY_USER_ID, "email": None, "name": None, "password_hash": None,
                                       "is_admin": False, "failed_logins": 0, "locked_until": None, "last_login_at": None,
                                       "created_at": "2026-09-17T12:13:12+00:00"}}
        self.sessions, self.invites, self.categories = {}, {}, []
        self.break_categories = False

    # usuários
    def user_by_email(self, email):
        return next((u for u in self.users.values() if u.get("email") == email), None)

    def user_by_id(self, user_id):
        return self.users.get(user_id)

    def insert_user(self, row):
        self.users[row["id"]] = {"failed_logins": 0, "locked_until": None, "last_login_at": None,
                                 "created_at": auth._iso(NOW), **row}
        return self.users[row["id"]]

    def update_user(self, user_id, patch):
        self.users[user_id].update(patch)
        return self.users[user_id]

    def delete_user(self, user_id):
        self.users.pop(user_id, None)
        self.categories = [c for c in self.categories if c["user_id"] != user_id]

    def list_users(self):
        return list(self.users.values())

    def insert_categories(self, rows):
        if self.break_categories:
            raise RuntimeError("falha ao criar categorias")
        self.categories += rows

    # sessões
    def insert_session(self, row):
        row = {"id": str(uuid.uuid4()), "revoked_at": None, **row}
        self.sessions[row["id"]] = row
        return row

    def session_by_hash(self, token_hash):
        return next((s for s in self.sessions.values() if s["token_hash"] == token_hash), None)

    def update_session(self, session_id, patch):
        self.sessions[session_id].update(patch)

    def revoke_sessions(self, user_id, except_id=None):
        for s in self.sessions.values():
            if s["user_id"] == user_id and s["id"] != except_id and not s["revoked_at"]:
                s["revoked_at"] = auth._iso(NOW)

    # convites
    def insert_invite(self, row):
        row = {"id": str(uuid.uuid4()), "used_at": None, "used_by": None, "revoked_at": None,
               "created_at": auth._iso(NOW), **row}
        self.invites[row["id"]] = row
        return row

    def invite_by_hash(self, code_hash):
        return next((i for i in self.invites.values() if i["code_hash"] == code_hash), None)

    def claim_invite(self, invite_id):
        invite = self.invites[invite_id]
        if invite["used_at"] or invite["revoked_at"]:
            return False
        invite["used_at"] = auth._iso(NOW)
        return True

    def release_invite(self, invite_id):
        self.invites[invite_id].update(used_at=None, used_by=None)

    def finish_invite(self, invite_id, user_id):
        self.invites[invite_id]["used_by"] = user_id

    def list_invites(self):
        return list(self.invites.values())

    def revoke_invite(self, invite_id):
        invite = self.invites.get(invite_id)
        if not invite or invite["used_at"] or invite["revoked_at"]:
            return False
        invite["revoked_at"] = auth._iso(NOW)
        return True


def invite(store, *, days=7, claim_legacy=False, **extra):
    code = auth.new_invite_code()
    store.insert_invite({"code_hash": auth.sha256(code), "claim_legacy": claim_legacy,
                         "expires_at": auth._iso(NOW + timedelta(days=days)), **extra})
    return code


def sign_up(store, code, email="ana@exemplo.com", password="senha-boa-123", name="Ana Souza", **extra):
    return auth.register(store, name=name, email=email, password=password, invite_code=code, now=NOW, **extra)


def status_of(error: pytest.ExceptionInfo) -> int:
    return error.value.status_code


# --------------------------------------------------------------------------- senha, e-mail, código

def test_password_hash_round_trips_and_every_hash_has_its_own_salt():
    first, second = auth.hash_password("senha-boa-123"), auth.hash_password("senha-boa-123")

    assert first != second and first.startswith("scrypt$")
    assert auth.verify_password("senha-boa-123", first) and auth.verify_password("senha-boa-123", second)
    assert not auth.verify_password("senha-ruim", first)
    assert not auth.verify_password("senha-boa-123", "lixo") and not auth.verify_password("x", "scrypt$1$2$3$4$5")


def test_password_rules_email_and_name_are_checked():
    for bad in ("curta", "x" * 129, " espaco-no-inicio", "espaco-no-fim "):
        with pytest.raises(HTTPException) as error:
            auth.check_password_rules(bad)
        assert error.value.status_code == 422
    auth.check_password_rules("oito-caracteres")

    assert auth.normalize_email("  Ana@Exemplo.COM ") == "ana@exemplo.com"
    for bad in ("", "sem-arroba", "a@b", "a b@c.com", "a@" + "x" * 260 + ".com"):
        with pytest.raises(HTTPException):
            auth.normalize_email(bad)
    assert auth.clean_name("  Ana   Souza ") == "Ana Souza"
    with pytest.raises(HTTPException):
        auth.clean_name("   ")


def test_invite_codes_are_short_unambiguous_and_forgiving_to_type():
    code = auth.new_invite_code()

    assert len(code) == 9 and code[4] == "-" and not set(code.replace("-", "")) & set("01OIl")
    assert auth.canonical_code(code.lower()) == code
    assert auth.canonical_code(code.replace("-", " ")) == code
    assert auth.canonical_code(" " + code.replace("-", "") + " ") == code
    assert len({auth.new_invite_code() for _ in range(50)}) == 50


# --------------------------------------------------------------------------- tokens

def test_access_token_carries_the_user_and_expires():
    user_id = str(uuid.uuid4())
    token = auth.make_access_token(user_id, NOW)
    assert auth.read_access_token(token, NOW) == user_id
    assert auth.read_access_token(token, NOW + timedelta(minutes=auth.ACCESS_MINUTES - 1)) == user_id

    with pytest.raises(HTTPException) as error:   # passou dos 30 minutos
        auth.read_access_token(token, NOW + timedelta(minutes=auth.ACCESS_MINUTES + 1))
    assert error.value.status_code == 401 and error.value.headers == {"WWW-Authenticate": "Bearer"}
    assert error.value.detail == "Sessão expirada."


def test_tampered_foreign_or_wrong_kind_tokens_are_refused():
    user_id = str(uuid.uuid4())
    good = auth.make_access_token(user_id)
    forged = jwt.encode({"sub": user_id, "typ": "access", "exp": 4102444800}, "outra-chave", algorithm="HS256")
    unsigned = jwt.encode({"sub": user_id, "typ": "access", "exp": 4102444800}, None, algorithm="none")
    refresh_like = jwt.encode({"sub": user_id, "typ": "refresh", "exp": 4102444800}, auth._signing_key(), algorithm="HS256")
    no_user = jwt.encode({"sub": "nao-e-uuid", "typ": "access", "exp": 4102444800}, auth._signing_key(), algorithm="HS256")

    for bad in (good[:-3] + "abc", forged, unsigned, refresh_like, no_user, "lixo", ""):
        with pytest.raises(HTTPException) as error:
            auth.read_access_token(bad)
        assert error.value.status_code == 401


def test_the_bearer_header_is_parsed_strictly():
    user_id = str(uuid.uuid4())
    token = auth.make_access_token(user_id)

    assert auth.current_user_id(f"Bearer {token}") == user_id
    assert auth.current_user_id(f"bearer  {token} ") == user_id
    for bad in (None, "", token, "Basic abc", "Bearer", "Bearer "):
        with pytest.raises(HTTPException) as error:
            auth.current_user_id(bad)
        assert error.value.status_code == 401


# --------------------------------------------------------------------------- cadastro

def test_registering_with_an_invite_creates_the_account_categories_and_a_session():
    store = MemoryStore()
    result = sign_up(store, invite(store))
    user_id = result["user"]["id"]

    assert result["user"] == {"id": user_id, "name": "Ana Souza", "email": "ana@exemplo.com", "is_admin": False}
    assert user_id != LEGACY_USER_ID and auth.read_access_token(result["access_token"], NOW) == user_id
    assert store.users[user_id]["password_hash"] != "senha-boa-123"
    names = {(c["name"], c["type"]) for c in store.categories if c["user_id"] == user_id}
    assert ("Supermercado", "expense") in names and ("Salário", "income") in names
    assert ("Pagamento Cartão", "income") in names and ("Transferência Entre Contas", "expense") in names
    assert {c["living_cost"] for c in store.categories if c["name"] == "Supermercado"} == {True}
    assert {c["living_cost"] for c in store.categories if c["name"] == "Lazer"} == {False}
    assert store.session_by_hash(auth.sha256(result["refresh_token"]))["user_id"] == user_id


def test_an_invite_works_once_and_only_while_it_is_valid():
    store = MemoryStore()
    code = invite(store)
    sign_up(store, code)

    with pytest.raises(HTTPException) as error:
        sign_up(store, code, email="outra@exemplo.com")
    assert status_of(error) == 400

    expired, revoked = invite(store, days=-1), invite(store)
    store.revoke_invite(store.invite_by_hash(auth.sha256(revoked))["id"])
    for code in (expired, revoked, "ZZZZ-ZZZZ", ""):
        with pytest.raises(HTTPException) as error:
            sign_up(store, code, email="terceira@exemplo.com")
        assert status_of(error) == 400 and "convite" in error.value.detail.lower()


def test_the_same_email_cannot_register_twice_and_keeps_the_invite_free():
    store = MemoryStore()
    sign_up(store, invite(store))
    second = invite(store)

    with pytest.raises(HTTPException) as error:
        sign_up(store, second)
    assert status_of(error) == 409
    sign_up(store, second, email="outra@exemplo.com")   # o convite não foi gasto


def test_the_first_access_invite_takes_over_the_existing_data_and_makes_an_admin():
    store = MemoryStore()
    result = sign_up(store, invite(store, claim_legacy=True), email="dono@exemplo.com", name="Dono")

    assert result["user"]["id"] == LEGACY_USER_ID and result["user"]["is_admin"] is True
    assert len(store.users) == 1 and store.categories == []   # nada de usuário novo nem categorias novas
    assert store.users[LEGACY_USER_ID]["email"] == "dono@exemplo.com"

    # ninguém mais consegue assumir a conta antiga
    with pytest.raises(HTTPException):
        sign_up(store, invite(store, claim_legacy=True), email="intruso@exemplo.com")


def test_a_failure_halfway_leaves_no_half_made_account_and_frees_the_invite():
    store = MemoryStore()
    code = invite(store)
    store.break_categories = True
    with pytest.raises(RuntimeError):
        sign_up(store, code)

    assert store.user_by_email("ana@exemplo.com") is None and len(store.users) == 1
    store.break_categories = False
    assert sign_up(store, code)["user"]["email"] == "ana@exemplo.com"


# --------------------------------------------------------------------------- login

def account(store, email="ana@exemplo.com", password="senha-boa-123"):
    return sign_up(store, invite(store), email=email, password=password)["user"]


def test_login_with_the_right_password_returns_a_session_and_clears_failures():
    store = MemoryStore()
    user = account(store)
    store.users[user["id"]]["failed_logins"] = 3

    result = auth.login(store, email=" ANA@exemplo.com ", password="senha-boa-123", now=NOW)

    assert result["user"]["id"] == user["id"] and auth.read_access_token(result["access_token"], NOW) == user["id"]
    assert store.users[user["id"]]["failed_logins"] == 0 and store.users[user["id"]]["last_login_at"] == auth._iso(NOW)


def test_wrong_password_and_unknown_email_get_the_same_answer():
    store = MemoryStore()
    account(store)

    answers = []
    for email, password in (("ana@exemplo.com", "errada-123"), ("ninguem@exemplo.com", "qualquer-123"), ("invalido", "x")):
        with pytest.raises(HTTPException) as error:
            auth.login(store, email=email, password=password, now=NOW)
        answers.append((error.value.status_code, error.value.detail))
    assert set(answers) == {(401, "E-mail ou senha incorretos.")}


def test_five_wrong_passwords_lock_the_account_for_a_while():
    store = MemoryStore()
    user = account(store)

    for _ in range(auth.LOCK_AFTER):
        with pytest.raises(HTTPException) as error:
            auth.login(store, email="ana@exemplo.com", password="errada-123", now=NOW)
        assert status_of(error) == 401
    with pytest.raises(HTTPException) as error:   # agora nem a senha certa entra
        auth.login(store, email="ana@exemplo.com", password="senha-boa-123", now=NOW + timedelta(minutes=1))
    assert status_of(error) == 429

    later = NOW + timedelta(minutes=auth.LOCK_MINUTES + 1)
    assert auth.login(store, email="ana@exemplo.com", password="senha-boa-123", now=later)["user"]["id"] == user["id"]


def test_an_account_that_was_never_claimed_cannot_log_in():
    store = MemoryStore()   # a linha antiga ainda sem e-mail nem senha
    with pytest.raises(HTTPException) as error:
        auth.login(store, email="dono@exemplo.com", password="qualquer-123", now=NOW)
    assert status_of(error) == 401


# --------------------------------------------------------------------------- sessão

def test_refresh_gives_a_new_access_token_and_extends_the_session():
    store = MemoryStore()
    session = sign_up(store, invite(store))
    later = NOW + timedelta(days=30)

    renewed = auth.refresh_session(store, session["refresh_token"], later)

    assert auth.read_access_token(renewed["access_token"], later) == session["user"]["id"]
    assert "refresh_token" not in renewed
    stored = store.session_by_hash(auth.sha256(session["refresh_token"]))
    assert auth._when(stored["expires_at"]) == later + timedelta(days=auth.SESSION_DAYS)


def test_refresh_is_refused_after_logout_expiry_or_for_an_unknown_token():
    store = MemoryStore()
    session = sign_up(store, invite(store))

    with pytest.raises(HTTPException) as error:
        auth.refresh_session(store, session["refresh_token"], NOW + timedelta(days=auth.SESSION_DAYS + 1))
    assert status_of(error) == 401
    for token in ("nao-existe", ""):
        with pytest.raises(HTTPException):
            auth.refresh_session(store, token, NOW)

    auth.logout(store, session["refresh_token"])
    with pytest.raises(HTTPException) as error:
        auth.refresh_session(store, session["refresh_token"], NOW)
    assert status_of(error) == 401 and error.value.headers == {"WWW-Authenticate": "Bearer"}
    auth.logout(store, "nao-existe")   # sair duas vezes não é erro


# --------------------------------------------------------------------------- senha

def test_changing_the_password_needs_the_current_one_and_ends_the_other_sessions():
    store = MemoryStore()
    here = sign_up(store, invite(store))
    user_id = here["user"]["id"]
    other = auth.login(store, email="ana@exemplo.com", password="senha-boa-123", device="Tablet", now=NOW)

    with pytest.raises(HTTPException) as error:
        auth.change_password(store, user_id, "errada-123", "nova-senha-456")
    assert status_of(error) == 403
    with pytest.raises(HTTPException) as error:
        auth.change_password(store, user_id, "senha-boa-123", "curta")
    assert status_of(error) == 422

    auth.change_password(store, user_id, "senha-boa-123", "nova-senha-456", keep_refresh_token=here["refresh_token"])

    assert auth.refresh_session(store, here["refresh_token"], NOW)["user"]["id"] == user_id
    with pytest.raises(HTTPException):
        auth.refresh_session(store, other["refresh_token"], NOW)
    with pytest.raises(HTTPException):
        auth.login(store, email="ana@exemplo.com", password="senha-boa-123", now=NOW)
    assert auth.login(store, email="ana@exemplo.com", password="nova-senha-456", now=NOW)["user"]["id"] == user_id


# --------------------------------------------------------------------------- convites e administração

def test_an_admin_creates_an_invite_that_the_new_user_can_use_and_that_shows_its_status():
    store = MemoryStore()
    admin = sign_up(store, invite(store, claim_legacy=True), email="dono@exemplo.com", name="Dono")["user"]

    created = auth.create_invite(store, admin["id"], " para a Maria ", days=3, now=NOW)
    assert len(created["code"]) == 9 and created["note"] == "para a Maria"
    row = store.invite_by_hash(auth.sha256(created["code"]))
    assert auth.invite_status(row, NOW) == "active"
    assert auth.invite_status(row, NOW + timedelta(days=4)) == "expired"

    maria = sign_up(store, created["code"], email="maria@exemplo.com", name="Maria")
    assert maria["user"]["is_admin"] is False
    assert auth.invite_status(store.invite_by_hash(auth.sha256(created["code"])), NOW) == "used"
    assert store.invite_by_hash(auth.sha256(created["code"]))["used_by"] == maria["user"]["id"]

    other = auth.create_invite(store, admin["id"], None, now=NOW)
    assert store.revoke_invite(store.invite_by_hash(auth.sha256(other["code"]))["id"]) is True
    assert auth.invite_status(store.invite_by_hash(auth.sha256(other["code"])), NOW) == "revoked"
    assert store.revoke_invite(row["id"]) is False   # já usado


def test_only_admins_pass_the_admin_check(monkeypatch):
    store = MemoryStore()
    admin = sign_up(store, invite(store, claim_legacy=True), email="dono@exemplo.com")["user"]
    member = sign_up(store, invite(store), email="maria@exemplo.com")["user"]
    monkeypatch.setattr(auth, "get_store", lambda: store)

    assert auth.current_admin(admin["id"]) == admin["id"]
    for who in (member["id"], str(uuid.uuid4())):
        with pytest.raises(HTTPException) as error:
            auth.current_admin(who)
        assert status_of(error) == 403
