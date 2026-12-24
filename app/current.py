"""API for the current Supabase finance schema, shared by web and native clients."""

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from app.auth import LEGACY_USER_ID, router as auth_router
from app.bills import invalidate, router as bills_router
from app.cardsbi import router as cardsbi_router
from app.cash import router as cash_router
from app.cards import enrich
from app.config import settings
from app.connect import check_item_owner, registered_owner, router as connect_router
from app.current_sync import sync_all
from app.dashboard import router as dashboard_router
from app.invest import router as invest_router
from app.purchases import router as purchases_router
from app.database import supabase_client
from app.mobile import _rows, _user_id, overview, router as mobile_router
from app.pluggy import PluggyError
from app.pluggy_accounts import client_for, router as pluggy_account_router

app = FastAPI(title="MeuFinanças API", version="2.0.0")
app.include_router(auth_router)
app.include_router(connect_router)
app.include_router(pluggy_account_router)
app.include_router(mobile_router)
app.include_router(bills_router)
app.include_router(cash_router)
app.include_router(cardsbi_router)
app.include_router(invest_router)
app.include_router(purchases_router)
app.include_router(dashboard_router)


@app.get("/health")
def health():
    if not settings.supabase_service_role_key:
        raise HTTPException(status_code=503, detail="Configure SUPABASE_SERVICE_ROLE_KEY no servidor.")
    return {"status": "ok", "schema": "current"}


@app.get("/categories")
def categories(user_id: str = Depends(_user_id)):
    return sorted(_rows("categories", user_id), key=lambda row: row.get("name") or "")


class CategoryInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    type: str
    icon: str = "•"


SEPARATOR = " / "


def _clean_name(name: str) -> str:
    """Normalise spacing around the "Categoria / Subcategoria" separator."""
    parts = [" ".join(part.split()) for part in name.split("/")]
    if any(not part for part in parts):
        raise HTTPException(status_code=422, detail="Informe o nome da categoria.")
    return SEPARATOR.join(parts)


def _main_name(name: str) -> str:
    return name.split(SEPARATOR, 1)[0]


def _ensure_unique(categories: list[dict], names: set[str], ignore_ids: set[str]) -> None:
    taken = {(row.get("name") or "").casefold() for row in categories if str(row["id"]) not in ignore_ids}
    clash = next((name for name in names if name.casefold() in taken), None)
    if clash:
        raise HTTPException(status_code=409, detail=f"Já existe uma categoria chamada “{clash}”.")


def plan_category_rename(categories: list[dict], category_id: str, new_name: str) -> list[tuple[str, str]]:
    """Return (id, name) updates. Renaming a main category carries its subcategories along;
    renaming a subcategory to "Outra / Nome" moves it under another main category."""
    target = next((row for row in categories if str(row["id"]) == category_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    old_name = target.get("name") or ""
    new_name = _clean_name(new_name)
    if len(new_name) > 100:
        raise HTTPException(status_code=422, detail="Use um nome de até 100 caracteres.")
    same_type = [row for row in categories if row.get("type") == target.get("type")]
    children = [] if SEPARATOR in old_name else [
        row for row in same_type if (row.get("name") or "").startswith(old_name + SEPARATOR)]
    if children and SEPARATOR in new_name:
        raise HTTPException(status_code=422,
                            detail="Uma categoria com subcategorias não pode virar subcategoria.")
    if new_name.count(SEPARATOR) > 1:
        raise HTTPException(status_code=422, detail="Use apenas um nível: Categoria / Subcategoria.")
    if SEPARATOR in new_name:
        parent = _main_name(new_name)
        if not any(_main_name(row.get("name") or "").casefold() == parent.casefold()
                   for row in same_type if str(row["id"]) != category_id):
            raise HTTPException(status_code=422, detail=f"Categoria principal “{parent}” não encontrada.")
    updates = [(category_id, new_name)]
    updates += [(str(row["id"]), new_name + row["name"][len(old_name):]) for row in children]
    _ensure_unique(categories, {name for _, name in updates}, {row_id for row_id, _ in updates})
    return [(row_id, name) for row_id, name in updates
            if name != next(row["name"] for row in categories if str(row["id"]) == row_id)]


def plan_category_delete(categories: list[dict], category_id: str) -> list[str]:
    """Ids removed when deleting a category: the category itself plus, for a main one, its subcategories."""
    target = next((row for row in categories if str(row["id"]) == category_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    name = target.get("name") or ""
    children = [] if SEPARATOR in name else [
        str(row["id"]) for row in categories
        if row.get("type") == target.get("type") and (row.get("name") or "").startswith(name + SEPARATOR)]
    return [category_id, *children]


@app.post("/categories", status_code=201)
def create_category(data: CategoryInput, user_id: str = Depends(_user_id)):
    if data.type not in ("income", "expense"):
        raise HTTPException(status_code=422, detail="Tipo de categoria inválido.")
    name = _clean_name(data.name)
    existing = _rows("categories", user_id)
    _ensure_unique(existing, {name}, set())
    # Uma subcategoria nasce com a mesma marca de custo de vida da principal.
    parent = next((row for row in existing if row.get("type") == data.type and SEPARATOR in name
                   and (row.get("name") or "").casefold() == _main_name(name).casefold()), None)
    result = supabase_client.table("categories").insert({
        "user_id": user_id, "name": name, "type": data.type, "icon": data.icon,
        "living_cost": bool(parent and parent.get("living_cost")),
    }).execute()
    return result.data[0]


class CategoryRename(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@app.put("/categories/{category_id}")
def update_category(category_id: UUID, data: CategoryRename, user_id: str = Depends(_user_id)):
    categories = _rows("categories", user_id)
    updates = plan_category_rename(categories, str(category_id), data.name)
    for row_id, name in updates:
        (supabase_client.table("categories").update({"name": name})
         .eq("id", row_id).eq("user_id", user_id).execute())
    return sorted(_rows("categories", user_id), key=lambda row: row.get("name") or "")


@app.delete("/categories/{category_id}")
def delete_category(category_id: UUID, user_id: str = Depends(_user_id)):
    ids = plan_category_delete(_rows("categories", user_id), str(category_id))
    released = (supabase_client.table("transactions")
                .update({"category_id": None, "updated_at": datetime.now(timezone.utc).isoformat()})
                .eq("user_id", user_id).in_("category_id", ids).execute().data or [])
    supabase_client.table("categories").delete().eq("user_id", user_id).in_("id", ids).execute()
    invalidate(user_id)
    return {"deleted": ids, "transactions_uncategorised": len(released)}


@app.get("/transactions")
def transactions(month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
                 user_id: str = Depends(_user_id)):
    from app.mobile import _month_transactions
    rows = sorted(_month_transactions(user_id, month),
                  key=lambda row: (row.get("transaction_date") or "", row["id"]), reverse=True)
    return [enrich(row) for row in rows]


class TransactionEdit(BaseModel):
    description: Optional[str] = Field(default=None, max_length=255)
    category_id: Optional[UUID] = None
    excluded_from_income_expense: Optional[bool] = None


def _is_missing_column(error: Exception, column: str) -> bool:
    return column in str(error) and ("42703" in str(error) or "PGRST204" in str(error) or "column" in str(error).lower())


@app.put("/transactions/{transaction_id}")
def update_transaction(transaction_id: UUID, data: TransactionEdit, user_id: str = Depends(_user_id)):
    payload = data.model_dump(exclude_unset=True)
    if "category_id" in payload:
        category_id = payload["category_id"]
        if category_id is not None:
            category = (supabase_client.table("categories").select("id")
                        .eq("id", str(category_id)).eq("user_id", user_id).execute().data or [])
            if not category:
                raise HTTPException(status_code=404, detail="Categoria não encontrada.")
        payload["category_id"] = str(category_id) if category_id else None
        payload["user_edited_category"] = True
    if "description" in payload:
        payload["description"] = (payload["description"] or "").strip()
        if not payload["description"]:
            raise HTTPException(status_code=422, detail="Informe uma descrição.")
        payload["user_edited_description"] = True
    if "excluded_from_income_expense" in payload:
        excluded = payload["excluded_from_income_expense"]
        if excluded is None:
            raise HTTPException(status_code=422, detail="Informe se o lançamento fica fora do resultado.")
        # Fora do resultado também sai das análises por categoria, como na classificação automática.
        payload["excluded_from_category_analytics"] = excluded
        # A escolha do usuário vence a classificação automática nas próximas sincronizações.
        payload["user_edited_exclusion"] = True
    if not payload:
        raise HTTPException(status_code=422, detail="Nenhuma alteração enviada.")
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    query = lambda body: (supabase_client.table("transactions").update(body)
                          .eq("id", str(transaction_id)).eq("user_id", user_id).execute().data or [])
    try:
        result = query(payload)
    except Exception as error:
        # Banco ainda sem a coluna de controle: aplica o ajuste mesmo assim.
        if "user_edited_exclusion" not in payload or not _is_missing_column(error, "user_edited_exclusion"):
            raise
        result = query({key: value for key, value in payload.items() if key != "user_edited_exclusion"})
    if not result:
        raise HTTPException(status_code=404, detail="Lançamento não encontrado.")
    invalidate(user_id)
    return enrich(result[0])


@app.get("/financial-accounts")
def financial_accounts(user_id: str = Depends(_user_id)):
    return _rows("financial_accounts", user_id)


@app.get("/investments")
def investments(user_id: str = Depends(_user_id)):
    return _rows("investments", user_id)


@app.get("/credit-cards")
def credit_cards(user_id: str = Depends(_user_id)):
    return _rows("credit_cards", user_id)


class CardDates(BaseModel):
    closing_day: int = Field(ge=1, le=31)
    due_day: int = Field(ge=1, le=31)


@app.put("/credit-cards/{card_id}")
def update_card_dates(card_id: UUID, data: CardDates, user_id: str = Depends(_user_id)):
    result = (supabase_client.table("credit_cards").update(data.model_dump())
              .eq("id", str(card_id)).eq("user_id", user_id).execute().data or [])
    if not result:
        raise HTTPException(status_code=404, detail="Cartão não encontrado.")
    invalidate(user_id, force_refresh=True)
    return result[0]


@app.get("/summary")
def summary(month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
            user_id: str = Depends(_user_id)):
    return {"month": month, **overview(month=month, user_id=user_id)["summary"]}


@app.get("/pluggy/connections")
def connections(user_id: str = Depends(_user_id)):
    return _rows("pluggy_connections", user_id)


@app.delete("/pluggy/connections/{item_id}", status_code=204)
def remove_connection(item_id: UUID, user_id: str = Depends(_user_id)):
    """Tira o banco do app. O banco de dados apaga em cascata o que veio dele; na Pluggy a conexão continua."""
    removed = (supabase_client.table("pluggy_connections").delete()
               .eq("user_id", user_id).eq("item_id", str(item_id)).execute().data or [])
    if not removed:
        raise HTTPException(status_code=404, detail="Conexão financeira não encontrada.")
    invalidate(user_id)


class ItemInput(BaseModel):
    item_id: UUID
    institution_name: Optional[str] = None


@app.post("/pluggy/items")
def register_item(data: ItemInput, user_id: str = Depends(_user_id)):
    try:
        client = client_for(user_id)
        item_id = str(data.item_id)
        item = client.get_item(item_id)
        # `client_for` só deixa quem não é o dono chegar aqui com as próprias chaves.
        check_item_owner(item, user_id, registered_owner(item_id), own_account=user_id != LEGACY_USER_ID)
        connector = item.get("connector") or {}
        connection_payload = {
            "user_id": user_id, "item_id": str(data.item_id),
            "institution_name": data.institution_name or connector.get("name") or "Instituição",
            "connector_id": connector.get("id"),
            "connector_image_url": connector.get("imageUrl"),
            "status": item.get("status") or "UNKNOWN", "sync_status": "pending",
            "raw_payload": item,
        }
        existing = (supabase_client.table("pluggy_connections").select("id")
                    .eq("user_id", user_id).eq("item_id", str(data.item_id)).execute().data or [])
        if existing:
            (supabase_client.table("pluggy_connections").update(connection_payload)
             .eq("id", existing[0]["id"]).eq("user_id", user_id).execute())
        else:
            supabase_client.table("pluggy_connections").insert(connection_payload).execute()
        result = sync_all(user_id, client, only_item_id=item_id)
        invalidate(user_id)
        return result
    except PluggyError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/pluggy/sync")
@app.post("/mobile/sync")
def sync(user_id: str = Depends(_user_id)):
    try:
        # Quem ainda não conectou nenhum banco não precisa de chaves: não há nada para buscar.
        client = client_for(user_id) if _rows("pluggy_connections", user_id) else None
        result = sync_all(user_id, client)
        invalidate(user_id)
        return result
    except PluggyError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.get("/pluggy/sync/{sync_id}")
def sync_status(sync_id: UUID, user_id: str = Depends(_user_id)):
    rows = (supabase_client.table("pluggy_sync_runs").select("*")
            .eq("id", str(sync_id)).eq("user_id", user_id).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Sincronização não encontrada.")
    return rows[0]
