"""Projeção de caixa: do saldo de hoje, o que entra e o que sai dia a dia (`/v2/cash`, `/v2/income`)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import planner as pl
from app.bills import _card_view, _select, refresh
from app.database import supabase_client
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["caixa"])


# --------------------------------------------------------------------------- cálculo

def _occurrences_in(day: date, ends: date, bill_day: int) -> list[date]:
    """Datas em que algo que cai todo mês no `bill_day` acontece entre `day` e `ends`."""
    found, month = [], pl.first_of(day)
    while month <= ends:
        due = pl.clamp_day(month, bill_day)
        if day <= due <= ends:
            found.append(due)
        month = pl.add_months(month, 1)
    return found


def cash_projection(ctx: dict, balance_cents: int, incomes: list[dict], days: int) -> dict:
    """Saldo projetado por evento.

    Contas e parcelas saem pelo valor cadastrado; contas variáveis, pela média (marcadas "estimado").
    Fatura de cartão sai só pelo que já é certo (lançado + parcelas); o que ainda pode entrar fica à parte,
    em `may_add_cents`, e nunca é descontado do saldo.
    """
    today = ctx["today"]
    ends = today + timedelta(days=days)
    events: list[dict] = []

    bills = {bill["id"]: bill for bill in ctx["bills"]}
    for row in ctx["occurrences"]:
        bill = bills.get(row["bill_id"])
        if (not bill or bill["kind"] in ("card", "tracker") or not bill["active"]
                or row["status"] in ("paid", "skipped")):
            continue
        remaining = int(row["expected_cents"]) - int(row.get("paid_cents") or 0)
        if remaining <= 0 or row["due_date"] > ends:
            continue
        when = max(row["due_date"], today)  # atrasada: conta como saindo hoje
        variable = bill["kind"] == "variable"
        note = "estimado pela média" if variable else (
            f"parcela {row['installment_number']}/{bill['installment_count']}"
            if bill["kind"] == "installment" and row.get("installment_number") and bill.get("installment_count")
            else "conta fixa")
        events.append({"date": when, "label": bill["name"], "kind": bill["kind"], "amount_cents": -remaining,
                       "certain": not variable, "note": note, "may_add_cents": 0})

    for card in ctx["cards"]:
        view = _card_view(card, ctx, months=4)
        for entry in view["months"]:
            if entry["status"] in ("paid", "skipped") or not entry.get("due_date"):
                continue
            due = pl.to_date(entry["due_date"])
            certain = entry["posted_cents"] + entry["installments_cents"]
            if not due or certain <= 0 or due > ends or (due < today and entry["status"] is None):
                continue
            events.append({"date": max(due, today), "label": f"Fatura {view['name']}", "kind": "card",
                           "amount_cents": -certain, "certain": True, "note": "lançado e parcelas",
                           "may_add_cents": entry["estimated_cents"]})

    for income in incomes:
        if not income.get("active", True) or not income.get("day"):
            continue
        for when in _occurrences_in(today, ends, int(income["day"])):
            events.append({"date": when, "label": income["name"], "kind": "income",
                           "amount_cents": int(income["amount_cents"]), "certain": True, "note": "entrada",
                           "may_add_cents": 0})

    # No mesmo dia a entrada vem antes das saídas; depois, o maior valor primeiro.
    events.sort(key=lambda e: (e["date"], e["amount_cents"] < 0, e["amount_cents"]))
    running, lowest = balance_cents, {"date": today, "cents": balance_cents}
    for event in events:
        running += event["amount_cents"]
        event["balance_after_cents"] = running
        if running < lowest["cents"]:
            lowest = {"date": event["date"], "cents": running}

    result = {"today": today.isoformat(), "days": days, "balance_cents": balance_cents,
              "end_balance_cents": running,
              "lowest": {"date": lowest["date"].isoformat(), "cents": lowest["cents"]},
              "free_until_income": None, "may_add_cents": sum(e["may_add_cents"] for e in events),
              "events": [{**e, "date": e["date"].isoformat()} for e in events]}

    upcoming = next((e for e in events if e["kind"] == "income"), None)
    if upcoming:
        before = [e for e in events if e["date"] < upcoming["date"] and e["amount_cents"] < 0]
        committed = -sum(e["amount_cents"] for e in before)
        left = max((upcoming["date"] - today).days, 1)
        free = balance_cents - committed
        result["free_until_income"] = {"date": upcoming["date"].isoformat(), "label": upcoming["label"],
                                       "days": left, "committed_cents": committed, "free_cents": free,
                                       "per_day_cents": max(free, 0) // left}
    return result


# --------------------------------------------------------------------------- entradas

class IncomeInput(BaseModel):
    name: str = Field("Salário", min_length=1, max_length=60)
    amount_cents: int = Field(..., gt=0)
    day: int = Field(..., ge=1, le=31)


def _incomes(user_id: str) -> list[dict]:
    return _select("income_sources", user_id)


def _balance(user_id: str) -> int:
    return sum(int(account.get("balance_cents") or 0) for account in _rows("financial_accounts", user_id)
               if str(account.get("type", "")).upper() == "BANK")


@router.get("/income")
def get_income(user_id: str = Depends(_user_id)):
    return [{k: row[k] for k in ("id", "name", "amount_cents", "day", "active")} for row in _incomes(user_id)]


@router.put("/income")
def put_income(data: IncomeInput, user_id: str = Depends(_user_id)):
    """Define a entrada principal (o salário): valor e dia do mês. Uma por nome."""
    name = data.name.strip()
    supabase_client.table("income_sources").upsert(
        {"user_id": user_id, "name": name, "amount_cents": data.amount_cents, "day": data.day, "active": True},
        on_conflict="user_id,name").execute()
    return get_income(user_id)


@router.delete("/income/{income_id}", status_code=204)
def delete_income(income_id: str, user_id: str = Depends(_user_id)):
    found = supabase_client.table("income_sources").select("id").eq("id", income_id).eq("user_id", user_id).execute().data
    if not found:
        raise HTTPException(404, "Entrada não encontrada.")
    supabase_client.table("income_sources").delete().eq("id", income_id).eq("user_id", user_id).execute()


@router.get("/cash")
def cash(days: int = Query(30, ge=7, le=120), user_id: str = Depends(_user_id)):
    ctx, incomes = refresh(user_id), _incomes(user_id)
    return {**cash_projection(ctx, _balance(user_id), incomes, days), "has_income": bool(incomes)}
