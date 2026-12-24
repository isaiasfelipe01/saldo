"""Telas de início, fluxo de caixa e entradas previstas (`/v2/dashboard`, `/v2/flow`, `/v2/incomes`)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import flow as fl
from app import planner as pl
from app import rules
from app.bills import _definition, _now, _select, _views, invalidate, refresh
from app.database import supabase_client
from app.invest import active_positions
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["fluxo de caixa"])


def _category_names(user_id: str) -> dict[str, str]:
    return {str(row["id"]): row.get("name") or "" for row in _rows("categories", user_id)}


def _income_definition(row: dict) -> dict:
    return {"id": row["id"], "name": row["name"], "amount_cents": row["amount_cents"], "recurrence": row["recurrence"],
            "day": row["day"], "month": pl.month_key(pl.to_date(row["month"])), "ends_on": row.get("ends_on"),
            "active": row.get("active", True)}


def _incomes(user_id: str) -> list[dict]:
    return _select("expected_incomes", user_id, active=("eq", True))


def _last_sync(connections: list[dict]) -> Optional[str]:
    moments = []
    for row in connections:
        value = row.get("last_successful_sync_at") or (row.get("last_sync_at") if row.get("sync_status") == "success" else None)
        if value:
            try:
                moments.append(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
            except ValueError:
                continue
    return max(moments).isoformat() if moments else None


def _card_summary(card: dict) -> dict:
    limit = int(card.get("limit_total_cents") or 0)
    available = card.get("limit_available_cents")
    used = max(limit - int(available), 0) if available is not None else int(card.get("current_bill_cents") or 0)
    return {"id": str(card["id"]), "name": card.get("name") or "Cartão", "institution_name": card.get("institution_name"),
            "limit_total_cents": limit, "limit_available_cents": available, "limit_used_cents": used,
            "closing_day": card.get("closing_day"), "due_day": card.get("due_day"),
            "dates_suspect": not pl.dates_trusted(card)}


# --------------------------------------------------------------------------- leitura

@router.get("/dashboard")
def dashboard(days: int = Query(5, ge=1, le=30), user_id: str = Depends(_user_id)):
    """Tudo da tela Início e da lista "A pagar": saldo, previsão, vencimentos próximos, cartões e gasto por dia."""
    ctx = refresh(user_id)
    today = ctx["today"]
    views = _views(ctx)
    accounts = _rows("financial_accounts", user_id)
    balance = sum(int(a.get("balance_cents") or 0) for a in accounts if str(a.get("type", "")).upper() == "BANK")
    positions = active_positions(accounts, _rows("investments", user_id))
    invested = sum(p["balance_cents"] for p in positions)
    categories = _rows("categories", user_id)
    names = {str(row["id"]): row.get("name") or "" for row in categories}
    incomes = _incomes(user_id)

    cycle = fl.payment_cycle(views, today, days)
    # A previsão olha o fim do mês: entradas que ainda chegam e o custo de vida que ainda falta gastar.
    month_end = pl.add_months(pl.first_of(today), 1) - timedelta(days=1)
    living_ids = fl.living_cost_ids(categories)
    living = {**fl.living_cost_forecast(ctx["txs"], today, living_ids),
              "history": fl.living_cost_history(ctx["txs"], today, living_ids)}
    expected_in = fl.expected_until(today, month_end, incomes, ctx["txs"], names)
    month = pl.month_key(today)
    paid = [v for v in views if v["month"] == month and v["status"] in ("paid", "skipped")]
    paid.sort(key=lambda v: (v["status"] == "skipped", -(v["paid_cents"] or v["expected_cents"])))
    cards = [_card_summary(card) for card in ctx["cards"]]
    skip = fl.bill_payment_ids(ctx["occurrences"], ctx["bills"], ctx["txs"])
    limit = sum(c["limit_total_cents"] for c in cards)
    used = sum(c["limit_used_cents"] for c in cards)

    return {
        "today": today.isoformat(), "month": month,
        "balance_cents": balance, "invested_cents": invested,
        "last_sync_at": _last_sync(_rows("pluggy_connections", user_id)),
        "to_pay": {"count": cycle["count"], "cents": cycle["total_cents"], "month": cycle["month"],
                   "first_due": cycle["first_due"], "last_due": cycle["last_due"]},
        "open": cycle["items"],
        # Tudo que a pessoa cadastrou, inclusive o que não tem cobrança neste mês. A fatura do cartão vem sozinha.
        "registered": [_definition(bill) for bill in ctx["bills"] if bill["kind"] != "card" and bill["active"]],
        "paid": {"month": month, "items": paid,
                 "total_cents": sum((v["paid_cents"] or v["expected_cents"]) for v in paid if v["status"] == "paid")},
        "forecast": {"date": month_end.isoformat(), "incomes_cents": expected_in,
                     "cents": balance + expected_in - living["remaining_cents"]},
        "living_cost": living,
        "investments": [{"id": p["id"], "name": p["name"], "institution_name": p["institution_name"], "subtype": p["subtype"],
                         "balance_cents": p["balance_cents"]} for p in positions],
        "due_soon": fl.due_soon(views, days),
        "cards": cards, "cards_used_cents": used, "cards_limit_cents": limit,
        "spend": fl.spend_compare(ctx["txs"], today, skip, fl.daily_skip_categories(categories, ctx["bills"])),
    }


@router.get("/flow")
def cash_flow(user_id: str = Depends(_user_id)):
    """Saldo previsto e movimentos do mês atual e dos dois seguintes."""
    ctx = refresh(user_id)
    accounts = _rows("financial_accounts", user_id)
    balance = sum(int(a.get("balance_cents") or 0) for a in accounts if str(a.get("type", "")).upper() == "BANK")
    categories = _rows("categories", user_id)
    names = {str(row["id"]): row.get("name") or "" for row in categories}
    months = fl.build_flows(
        ctx["today"], balance, _views(ctx), ctx["txs"], _incomes(user_id), names,
        living=fl.living_cost_ids(categories), outside=fl.outside_spending_ids(categories),
        skip=fl.bill_payment_ids(ctx["occurrences"], ctx["bills"], ctx["txs"]))
    return {"today": ctx["today"].isoformat(), "balance_cents": balance, "months": months}


@router.get("/incomes")
def list_incomes(user_id: str = Depends(_user_id)):
    return {"incomes": [_income_definition(row) for row in _incomes(user_id)]}


# --------------------------------------------------------------------------- entradas previstas

class IncomeInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    amount_cents: int = Field(gt=0)
    recurrence: str = "monthly"
    day: int = Field(ge=1, le=31)
    month: Optional[str] = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    ends_on: Optional[date] = None


class IncomeEdit(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    amount_cents: Optional[int] = Field(default=None, gt=0)
    day: Optional[int] = Field(default=None, ge=1, le=31)
    ends_on: Optional[date] = None
    active: Optional[bool] = None


def _first_month(day: int, today: date) -> date:
    """A próxima vez que cai o `day`: neste mês se ainda não passou, senão no seguinte."""
    this_month = pl.first_of(today)
    return this_month if day >= today.day else pl.add_months(this_month, 1)


def _own_income(user_id: str, income_id: UUID) -> dict:
    rows = (supabase_client.table("expected_incomes").select("*").eq("id", str(income_id))
            .eq("user_id", user_id).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Entrada prevista não encontrada.")
    return rows[0]


@router.post("/incomes", status_code=201)
def create_income(data: IncomeInput, user_id: str = Depends(_user_id)):
    if data.recurrence not in ("once", "monthly"):
        raise HTTPException(status_code=422, detail="Tipo de entrada inválido.")
    month = pl.parse_month(data.month) if data.month else _first_month(data.day, pl.today_br())
    row = {"user_id": user_id, "name": " ".join(data.name.split()), "amount_cents": data.amount_cents,
           "recurrence": data.recurrence, "day": data.day, "month": month.isoformat(),
           "ends_on": data.ends_on.isoformat() if data.ends_on else None}
    created = supabase_client.table("expected_incomes").insert(row).execute().data[0]
    return _income_definition(created)


@router.put("/incomes/{income_id}")
def edit_income(income_id: UUID, data: IncomeEdit, user_id: str = Depends(_user_id)):
    _own_income(user_id, income_id)
    changes = data.model_dump(exclude_unset=True)
    update = {key: value for key, value in changes.items() if key in ("amount_cents", "day", "active") and value is not None}
    if changes.get("name"):
        update["name"] = " ".join(changes["name"].split())
    if "ends_on" in changes:
        update["ends_on"] = changes["ends_on"].isoformat() if changes["ends_on"] else None
    if not update:
        raise HTTPException(status_code=422, detail="Nenhuma alteração enviada.")
    update["updated_at"] = _now()
    saved = (supabase_client.table("expected_incomes").update(update)
             .eq("id", str(income_id)).eq("user_id", user_id).execute().data[0])
    return _income_definition(saved)


@router.delete("/incomes/{income_id}")
def delete_income(income_id: UUID, user_id: str = Depends(_user_id)):
    _own_income(user_id, income_id)
    supabase_client.table("expected_incomes").delete().eq("id", str(income_id)).eq("user_id", user_id).execute()
    return {"deleted": str(income_id)}


# --------------------------------------------------------------------------- regras automáticas

class RuleInput(BaseModel):
    match_text: str = Field(min_length=2, max_length=80)
    category_id: UUID


def _rule_definition(row: dict) -> dict:
    return {"id": row["id"], "match_text": row["match_text"], "category_id": str(row["category_id"])}


@router.get("/rules")
def list_rules(user_id: str = Depends(_user_id)):
    rows = supabase_client.table("category_rules").select("*").eq("user_id", user_id).order("created_at").execute().data or []
    return {"rules": [_rule_definition(row) for row in rows]}


@router.post("/rules", status_code=201)
def create_rule(data: RuleInput, user_id: str = Depends(_user_id)):
    text = " ".join(data.match_text.split())
    if len(text) < 2:
        raise HTTPException(status_code=422, detail="Informe um trecho da descrição com pelo menos 2 letras.")
    category = (supabase_client.table("categories").select("id,type").eq("id", str(data.category_id))
                .eq("user_id", user_id).execute().data or [])
    if not category:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    existing = supabase_client.table("category_rules").select("match_text").eq("user_id", user_id).execute().data or []
    if any(pl.fold(row["match_text"]) == pl.fold(text) for row in existing):
        raise HTTPException(status_code=409, detail="Já existe uma regra para esse texto.")
    created = supabase_client.table("category_rules").insert(
        {"user_id": user_id, "match_text": text, "category_id": str(data.category_id)}).execute().data[0]
    applied = rules.apply_rule(user_id, created, category[0]["type"])
    invalidate(user_id)
    return {**_rule_definition(created), "applied": applied}


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: UUID, user_id: str = Depends(_user_id)):
    found = (supabase_client.table("category_rules").select("id").eq("id", str(rule_id))
             .eq("user_id", user_id).execute().data or [])
    if not found:
        raise HTTPException(status_code=404, detail="Regra não encontrada.")
    supabase_client.table("category_rules").delete().eq("id", str(rule_id)).eq("user_id", user_id).execute()
    return {"deleted": str(rule_id)}


# --------------------------------------------------------------------------- custo de vida por categoria

class LivingCostInput(BaseModel):
    living_cost: bool


@router.put("/categories/{category_id}/living-cost")
def set_living_cost(category_id: UUID, data: LivingCostInput, user_id: str = Depends(_user_id)):
    """Liga ou desliga "custo de vida" numa categoria; numa principal, as subcategorias acompanham."""
    categories = _rows("categories", user_id)
    target = next((row for row in categories if str(row["id"]) == str(category_id)), None)
    if not target:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    if target.get("type") != "expense":
        raise HTTPException(status_code=422, detail="Só categorias de despesa entram no custo de vida.")
    name = target.get("name") or ""
    ids = [str(target["id"])]
    if pl.SEPARATOR not in name:
        ids += [str(row["id"]) for row in categories
                if row.get("type") == "expense" and (row.get("name") or "").startswith(name + pl.SEPARATOR)]
    (supabase_client.table("categories").update({"living_cost": data.living_cost, "updated_at": _now()})
     .eq("user_id", user_id).in_("id", ids).execute())
    return sorted(_rows("categories", user_id), key=lambda row: row.get("name") or "")


# --------------------------------------------------------------------------- limite de gasto por categoria

class CategoryLimitInput(BaseModel):
    """Limite por mês, em centavos; nulo tira o limite."""
    monthly_limit_cents: Optional[int] = Field(gt=0, le=100_000_000_000)


@router.put("/categories/{category_id}/limit")
def set_category_limit(category_id: UUID, data: CategoryLimitInput, user_id: str = Depends(_user_id)):
    """Define ou tira o limite mensal de uma categoria. O da principal já vale para a soma das subcategorias dela,
    então, ao contrário do custo de vida, elas não são alteradas."""
    categories = _rows("categories", user_id)
    target = next((row for row in categories if str(row["id"]) == str(category_id)), None)
    if not target:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    if target.get("type") != "expense":
        raise HTTPException(status_code=422, detail="Só categorias de despesa podem ter limite.")
    if data.monthly_limit_cents is not None and str(target["id"]) in fl.outside_spending_ids(categories):
        raise HTTPException(status_code=422, detail="Esta categoria não conta como gasto, então não pode ter limite.")
    try:
        (supabase_client.table("categories").update({"monthly_limit_cents": data.monthly_limit_cents, "updated_at": _now()})
         .eq("user_id", user_id).eq("id", str(target["id"])).execute())
    except Exception as error:
        if "monthly_limit_cents" not in str(error):
            raise
        raise HTTPException(status_code=503, detail="Falta criar o campo do limite no banco de dados "
                                                    "(supabase_category_limit.sql).") from error
    return sorted(_rows("categories", user_id), key=lambda row: row.get("name") or "")
