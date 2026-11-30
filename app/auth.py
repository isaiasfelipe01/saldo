"""Contas de usuário: cadastro por convite, login, sessões renováveis, convites e senha.

Segurança, em resumo:
- Senhas: scrypt (biblioteca padrão) com sal próprio; só o hash é guardado.
- Sessão = token de acesso curto (JWT, 30 min) + token de renovação aleatório (90 dias, deslizante) que o banco
  guarda só pelo hash. Sair do app, ou trocar a senha, revoga o token de renovação.
- Login: 5 erros seguidos travam a conta por 15 minutos; a resposta é a mesma para e-mail que não existe e senha
  errada, e o tempo de resposta também.
- Cadastro: só com convite de uso único e validade. O convite de primeiro acesso assume os dados que já existiam.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.config import settings

ACCESS_MINUTES = 30
SESSION_DAYS = 90
INVITE_DAYS = 7
PASSWORD_MIN = 8
PASSWORD_MAX = 128
LOCK_AFTER = 5
LOCK_MINUTES = 15
LEGACY_USER_ID = "00000000-0000-0000-0000-000000000001"

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sem 0/O e 1/I: o código é digitado à mão
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

# Categorias de quem acabou de entrar: as padrão do app e as que a sincronização usa para separar o que não é gasto.
# (nome, ícone, tipo, conta como custo de vida)
DEFAULT_CATEGORIES: list[tuple[str, str, str, bool]] = [
    ("Alimentação", "🍽️", "expense", True), ("Educação", "📚", "expense", True), ("Farmácia", "💊", "expense", True),
    ("Lazer", "🎮", "expense", False), ("Moradia", "🏠", "expense", True), ("Outros", "📦", "expense", False),
    ("Saúde", "❤️", "expense", True), ("Supermercado", "🛒", "expense", True), ("Transporte", "🚗", "expense", True),
    ("Vestuário", "👕", "expense", False),
    ("Freelance", "💻", "income", False), ("Investimentos", "📈", "income", False), ("Outros", "💰", "income", False),
    ("Presentes", "🎁", "income", False), ("Salário", "💼", "income", False),
]
SYSTEM_CATEGORIES: list[tuple[str, str]] = [
    ("Investimentos", "expense"), ("Pagamento Cartão", "expense"), ("Pagamento Cartão", "income"),
    ("Transferência Entre Contas", "expense"), ("Transferência Entre Contas", "income"),
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _when(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def fail(status: int, message: str, *, bearer: bool = False) -> HTTPException:
    return HTTPException(status_code=status, detail=message, headers={"WWW-Authenticate": "Bearer"} if bearer else None)


# --------------------------------------------------------------------------- senha

_SCRYPT = (2 ** 14, 8, 1)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str) -> str:
    n, r, p = _SCRYPT
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


_dummy: list[str] = []


def _dummy_hash() -> str:
    """Hash de mentira para gastar o mesmo tempo quando o e-mail não existe."""
    if not _dummy:
        _dummy.append(hash_password("senha-que-ninguem-usa"))
    return _dummy[0]


def check_password_rules(password: str) -> None:
    if len(password) < PASSWORD_MIN:
        raise fail(422, f"A senha precisa ter pelo menos {PASSWORD_MIN} caracteres.")
    if len(password) > PASSWORD_MAX:
        raise fail(422, f"A senha pode ter no máximo {PASSWORD_MAX} caracteres.")
    if password.strip() != password or not password.strip():
        raise fail(422, "A senha não pode começar nem terminar com espaço.")


def normalize_email(value: str) -> str:
    email = (value or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise fail(422, "Informe um e-mail válido.")
    return email


def clean_name(value: str) -> str:
    name = " ".join((value or "").split())
    if not name or len(name) > 80:
        raise fail(422, "Informe seu nome (até 80 letras).")
    return name


# --------------------------------------------------------------------------- convites

def new_invite_code() -> str:
    """Código de convite de 8 letras e números, em dois grupos: K7M4-9QXP."""
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def canonical_code(text: str) -> str:
    """Aceita o código digitado com espaço, minúsculas ou sem o traço."""
    raw = re.sub(r"[^A-Za-z0-9]", "", text or "").upper()
    return f"{raw[:4]}-{raw[4:]}" if len(raw) > 4 else raw


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- tokens

def _signing_key() -> bytes:
    """JWT_SECRET, se existir; senão uma chave derivada dos segredos que o servidor já tem."""
    base = settings.jwt_secret or f"{settings.supabase_service_role_key}|{settings.app_api_token}"
    if not base.strip("|"):
        raise fail(503, "Servidor sem chave de assinatura configurada.")
    return hmac.new(base.encode("utf-8"), b"saldo-access-token-v1", hashlib.sha256).digest()


def make_access_token(user_id: str, now: Optional[datetime] = None) -> str:
    now = now or _now()
    payload = {"sub": user_id, "typ": "access", "iat": int(now.timestamp()),
               "exp": int((now + timedelta(minutes=ACCESS_MINUTES)).timestamp())}
    return jwt.encode(payload, _signing_key(), algorithm="HS256")


def read_access_token(token: str, now: Optional[datetime] = None) -> str:
    """O usuário do token, ou 401. `now` existe para os testes; o validade é conferida aqui, com ele."""
    try:
        claims = jwt.decode(token, _signing_key(), algorithms=["HS256"],
                            options={"require": ["exp", "sub", "typ"], "verify_exp": False, "verify_iat": False,
                                         "verify_nbf": False})
    except jwt.PyJWTError as error:
        raise fail(401, "Sessão inválida.", bearer=True) from error
    if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= (now or _now()).timestamp():
        raise fail(401, "Sessão expirada.", bearer=True)
    try:
        user_id = str(uuid.UUID(str(claims["sub"])))
    except ValueError as error:
        raise fail(401, "Sessão inválida.", bearer=True) from error
    if claims.get("typ") != "access":
        raise fail(401, "Sessão inválida.", bearer=True)
    return user_id


# --------------------------------------------------------------------------- armazenamento

class SupabaseStore:
    """Tudo que o módulo lê e grava no banco, num lugar só (e trocável nos testes)."""

    def _t(self, name: str):
        from app.database import supabase_client
        return supabase_client.table(name)

    @staticmethod
    def _first(response) -> Optional[dict]:
        return (response.data or [None])[0]

    # usuários
    def user_by_email(self, email: str) -> Optional[dict]:
        # o e-mail é sempre gravado em minúsculas (normalize_email), então basta igualdade
        return self._first(self._t("users").select("*").eq("email", email).limit(1).execute())

    def user_by_id(self, user_id: str) -> Optional[dict]:
        return self._first(self._t("users").select("*").eq("id", user_id).limit(1).execute())

    def insert_user(self, row: dict) -> dict:
        return self._first(self._t("users").insert(row).execute())

    def update_user(self, user_id: str, patch: dict) -> Optional[dict]:
        return self._first(self._t("users").update({**patch, "updated_at": _iso(_now())}).eq("id", user_id).execute())

    def delete_user(self, user_id: str) -> None:
        self._t("users").delete().eq("id", user_id).execute()

    def list_users(self) -> list[dict]:
        return self._t("users").select("*").order("created_at").execute().data or []

    def insert_categories(self, rows: list[dict]) -> None:
        self._t("categories").insert(rows).execute()

    # sessões
    def insert_session(self, row: dict) -> dict:
        return self._first(self._t("auth_sessions").insert(row).execute())

    def session_by_hash(self, token_hash: str) -> Optional[dict]:
        return self._first(self._t("auth_sessions").select("*").eq("token_hash", token_hash).limit(1).execute())

    def update_session(self, session_id: str, patch: dict) -> None:
        self._t("auth_sessions").update(patch).eq("id", session_id).execute()

    def revoke_sessions(self, user_id: str, except_id: Optional[str] = None) -> None:
        query = self._t("auth_sessions").update({"revoked_at": _iso(_now())}).eq("user_id", user_id).is_("revoked_at", "null")
        if except_id:
            query = query.neq("id", except_id)
        query.execute()

    # convites
    def insert_invite(self, row: dict) -> dict:
        return self._first(self._t("invites").insert(row).execute())

    def invite_by_hash(self, code_hash: str) -> Optional[dict]:
        return self._first(self._t("invites").select("*").eq("code_hash", code_hash).limit(1).execute())

    def claim_invite(self, invite_id: str) -> bool:
        """Marca o convite como usado só se ainda estiver livre (duas pessoas não usam o mesmo)."""
        response = (self._t("invites").update({"used_at": _iso(_now())}).eq("id", invite_id)
                    .is_("used_at", "null").is_("revoked_at", "null").execute())
        return bool(response.data)

    def release_invite(self, invite_id: str) -> None:
        self._t("invites").update({"used_at": None, "used_by": None}).eq("id", invite_id).execute()

    def finish_invite(self, invite_id: str, user_id: str) -> None:
        self._t("invites").update({"used_by": user_id}).eq("id", invite_id).execute()

    def list_invites(self) -> list[dict]:
        return self._t("invites").select("*").order("created_at", desc=True).limit(100).execute().data or []

    def revoke_invite(self, invite_id: str) -> bool:
        response = (self._t("invites").update({"revoked_at": _iso(_now())}).eq("id", invite_id)
                    .is_("used_at", "null").is_("revoked_at", "null").execute())
        return bool(response.data)


_store: list[SupabaseStore] = []


def get_store() -> SupabaseStore:
    if not _store:
        _store.append(SupabaseStore())
    return _store[0]


# --------------------------------------------------------------------------- regras

def public_user(user: dict) -> dict:
    return {"id": str(user["id"]), "name": user.get("name") or "", "email": user.get("email") or "",
            "is_admin": bool(user.get("is_admin"))}


def provision_user(store, user_id: str) -> None:
    """Dá a quem entrou as categorias de partida (as que o usuário antigo também tinha ao começar)."""
    rows = [{"user_id": user_id, "name": name, "icon": icon, "type": kind, "is_default": True, "living_cost": living}
            for name, icon, kind, living in DEFAULT_CATEGORIES]
    rows += [{"user_id": user_id, "name": name, "icon": "•", "type": kind, "is_default": False, "living_cost": False}
             for name, kind in SYSTEM_CATEGORIES]
    store.insert_categories(rows)


def start_session(store, user: dict, device: Optional[str], now: Optional[datetime] = None) -> dict:
    now = now or _now()
    refresh = secrets.token_urlsafe(48)
    store.insert_session({"user_id": str(user["id"]), "token_hash": sha256(refresh), "device": (device or "Aparelho")[:80],
                          "expires_at": _iso(now + timedelta(days=SESSION_DAYS))})
    return {"access_token": make_access_token(str(user["id"]), now), "refresh_token": refresh,
            "expires_in": ACCESS_MINUTES * 60, "user": public_user(user)}


def _invalid_invite() -> HTTPException:
    return fail(400, "Código de convite inválido ou expirado.")


def register(store, *, name: str, email: str, password: str, invite_code: str, device: Optional[str] = None,
             now: Optional[datetime] = None) -> dict:
    now = now or _now()
    name, email = clean_name(name), normalize_email(email)
    check_password_rules(password)

    invite = store.invite_by_hash(sha256(canonical_code(invite_code)))
    if (not invite or invite.get("used_at") or invite.get("revoked_at")
            or (_when(invite.get("expires_at")) or now) < now):
        raise _invalid_invite()
    if store.user_by_email(email):
        raise fail(409, "Já existe uma conta com este e-mail.")
    if not store.claim_invite(str(invite["id"])):
        raise _invalid_invite()

    created_id = None
    try:
        if invite.get("claim_legacy"):
            legacy = store.user_by_id(LEGACY_USER_ID)
            if not legacy or legacy.get("password_hash"):
                raise _invalid_invite()
            user = store.update_user(LEGACY_USER_ID, {"name": name, "email": email, "password_hash": hash_password(password),
                                                      "is_admin": True})
        else:
            user = store.insert_user({"id": str(uuid.uuid4()), "name": name, "email": email,
                                      "password_hash": hash_password(password), "is_admin": False})
            created_id = str(user["id"])
            provision_user(store, created_id)
        store.finish_invite(str(invite["id"]), str(user["id"]))
    except Exception:
        # Nada de conta pela metade: desfaz o usuário recém-criado e devolve o convite, para a pessoa poder tentar de novo.
        if created_id:
            store.delete_user(created_id)
        store.release_invite(str(invite["id"]))
        raise
    return start_session(store, user, device, now)


def login(store, *, email: str, password: str, device: Optional[str] = None, now: Optional[datetime] = None) -> dict:
    now = now or _now()
    wrong = fail(401, "E-mail ou senha incorretos.")
    try:
        email = normalize_email(email)
    except HTTPException:
        verify_password(password or "", _dummy_hash())
        raise wrong
    user = store.user_by_email(email)
    locked = _when(user.get("locked_until")) if user else None
    if locked and locked > now:
        raise fail(429, "Muitas tentativas. Tente de novo em alguns minutos.")

    stored = (user or {}).get("password_hash")
    good = verify_password(password or "", stored or _dummy_hash()) and bool(user and stored)
    if not good:
        if user:
            failures = int(user.get("failed_logins") or 0) + 1
            patch: dict[str, Any] = {"failed_logins": failures}
            if failures >= LOCK_AFTER:
                patch.update(failed_logins=0, locked_until=_iso(now + timedelta(minutes=LOCK_MINUTES)))
            store.update_user(str(user["id"]), patch)
        raise wrong
    user = store.update_user(str(user["id"]), {"failed_logins": 0, "locked_until": None, "last_login_at": _iso(now)}) or user
    return start_session(store, user, device, now)


def refresh_session(store, refresh_token: str, now: Optional[datetime] = None) -> dict:
    now = now or _now()
    session = store.session_by_hash(sha256(refresh_token or ""))
    if not session or session.get("revoked_at") or (_when(session.get("expires_at")) or now) <= now:
        raise fail(401, "Sessão expirada. Entre de novo.", bearer=True)
    user = store.user_by_id(str(session["user_id"]))
    if not user:
        raise fail(401, "Sessão expirada. Entre de novo.", bearer=True)
    store.update_session(str(session["id"]), {"last_used_at": _iso(now), "expires_at": _iso(now + timedelta(days=SESSION_DAYS))})
    return {"access_token": make_access_token(str(user["id"]), now), "expires_in": ACCESS_MINUTES * 60,
            "user": public_user(user)}


def logout(store, refresh_token: str) -> None:
    session = store.session_by_hash(sha256(refresh_token or ""))
    if session and not session.get("revoked_at"):
        store.update_session(str(session["id"]), {"revoked_at": _iso(_now())})


def change_password(store, user_id: str, current: str, new: str, keep_refresh_token: Optional[str] = None) -> None:
    user = store.user_by_id(user_id)
    if not user or not user.get("password_hash") or not verify_password(current or "", user["password_hash"]):
        raise fail(403, "A senha atual está incorreta.")
    check_password_rules(new)
    store.update_user(user_id, {"password_hash": hash_password(new), "failed_logins": 0, "locked_until": None})
    keep = store.session_by_hash(sha256(keep_refresh_token)) if keep_refresh_token else None
    store.revoke_sessions(user_id, except_id=str(keep["id"]) if keep and str(keep["user_id"]) == user_id else None)


def create_invite(store, created_by: str, note: Optional[str], days: int = INVITE_DAYS, now: Optional[datetime] = None) -> dict:
    now = now or _now()
    code = new_invite_code()
    row = store.insert_invite({"code_hash": sha256(code), "created_by": created_by, "note": (note or "").strip()[:80] or None,
                               "claim_legacy": False, "expires_at": _iso(now + timedelta(days=days))})
    return {"id": str(row["id"]), "code": code, "note": row.get("note"), "expires_at": row["expires_at"]}


def invite_status(invite: dict, now: Optional[datetime] = None) -> str:
    now = now or _now()
    if invite.get("used_at"):
        return "used"
    if invite.get("revoked_at"):
        return "revoked"
    return "expired" if (_when(invite.get("expires_at")) or now) < now else "active"


# --------------------------------------------------------------------------- dependências

def current_user_id(authorization: Optional[str] = Header(None)) -> str:
    """O usuário dono da requisição, lido do token de acesso (`Authorization: Bearer ...`)."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise fail(401, "Entre para continuar.", bearer=True)
    return read_access_token(token.strip())


def current_admin(user_id: str = Depends(current_user_id)) -> str:
    user = get_store().user_by_id(user_id)
    if not user or not user.get("is_admin"):
        raise fail(403, "Só o administrador pode fazer isso.")
    return user_id


# --------------------------------------------------------------------------- rotas

router = APIRouter(prefix="/auth", tags=["auth"])


class RegisterInput(BaseModel):
    name: str = Field(max_length=200)
    email: str = Field(max_length=254)
    password: str = Field(max_length=PASSWORD_MAX + 50)
    invite_code: str = Field(max_length=40)
    device: Optional[str] = Field(None, max_length=80)


class LoginInput(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=PASSWORD_MAX + 50)
    device: Optional[str] = Field(None, max_length=80)


class RefreshInput(BaseModel):
    refresh_token: str = Field(max_length=200)


class PasswordInput(BaseModel):
    current_password: str = Field(max_length=PASSWORD_MAX + 50)
    new_password: str = Field(max_length=PASSWORD_MAX + 50)
    refresh_token: Optional[str] = Field(None, max_length=200)


class InviteInput(BaseModel):
    note: Optional[str] = Field(None, max_length=80)
    days: int = Field(INVITE_DAYS, ge=1, le=30)


@router.post("/register", status_code=201)
def register_route(data: RegisterInput):
    return register(get_store(), name=data.name, email=data.email, password=data.password, invite_code=data.invite_code,
                    device=data.device)


@router.post("/login")
def login_route(data: LoginInput):
    return login(get_store(), email=data.email, password=data.password, device=data.device)


@router.post("/refresh")
def refresh_route(data: RefreshInput):
    return refresh_session(get_store(), data.refresh_token)


@router.post("/logout", status_code=204)
def logout_route(data: RefreshInput):
    logout(get_store(), data.refresh_token)


@router.get("/me")
def me_route(user_id: str = Depends(current_user_id)):
    user = get_store().user_by_id(user_id)
    if not user:
        raise fail(401, "Sessão inválida.", bearer=True)
    return public_user(user)


@router.post("/password", status_code=204)
def password_route(data: PasswordInput, user_id: str = Depends(current_user_id)):
    change_password(get_store(), user_id, data.current_password, data.new_password, data.refresh_token)


@router.post("/invites", status_code=201)
def create_invite_route(data: InviteInput, admin_id: str = Depends(current_admin)):
    return create_invite(get_store(), admin_id, data.note, data.days)


@router.get("/invites")
def list_invites_route(_: str = Depends(current_admin)):
    store = get_store()
    names = {str(user["id"]): user.get("name") or user.get("email") or "" for user in store.list_users()}
    return [{"id": str(row["id"]), "note": row.get("note"), "created_at": row["created_at"], "expires_at": row["expires_at"],
             "status": invite_status(row), "used_by": names.get(str(row.get("used_by"))) if row.get("used_by") else None}
            for row in store.list_invites() if not row.get("claim_legacy")]


@router.delete("/invites/{invite_id}", status_code=204)
def revoke_invite_route(invite_id: uuid.UUID, _: str = Depends(current_admin)):
    if not get_store().revoke_invite(str(invite_id)):
        raise fail(404, "Convite não encontrado, ou já usado.")


@router.get("/users")
def list_users_route(_: str = Depends(current_admin)):
    return [{**public_user(user), "created_at": user["created_at"], "last_login_at": user.get("last_login_at")}
            for user in get_store().list_users() if user.get("password_hash")]
