"""Projeção de caixa: do saldo de hoje, o que entra e o que sai dia a dia (`/v2/cash`)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, Query

from app import flow as fl
from app import planner as pl
from app.bills import _card_view, _select, refresh
from app.cardsbi import detect_subscriptions, dismissed_subs, month_figures
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["caixa"])


# --------------------------------------------------------------------------- cálculo

def cash_projection(ctx: dict, balance_cents: int, incomes: list[dict], days: int, dismissed=frozenset()) -> dict:
    """Saldo projetado por evento. `incomes`: entradas por chegar, cada uma com `date`, `name` e `amount_cents`.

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
        subs = detect_subscriptions(card, pl.card_purchases(str(card["id"]), ctx["txs"]), today, dismissed)
        for entry in view["months"]:
            if entry["status"] in ("paid", "skipped") or not entry.get("due_date"):
                continue
            due = pl.to_date(entry["due_date"])
            figures = month_figures(entry, subs)
            certain = figures["certain_cents"]
            if not due or certain <= 0 or due > ends or (due < today and entry["status"] is None):
                continue
            events.append({"date": max(due, today), "label": f"Fatura {view['name']}", "kind": "card",
                           "amount_cents": -certain, "certain": True, "note": "lançado, parcelas e assinaturas",
                           "may_add_cents": figures["may_add_cents"]})

    for income in incomes:
        if today <= income["date"] <= ends:
            events.append({"date": income["date"], "label": income["name"], "kind": "income",
                           "amount_cents": int(income["amount_cents"]), "certain": True, "note": "entrada prevista",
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


# --------------------------------------------------------------------------- rota

def _balance(user_id: str) -> int:
    return sum(int(account.get("balance_cents") or 0) for account in _rows("financial_accounts", user_id)
               if str(account.get("type", "")).upper() == "BANK")


def upcoming_incomes(user_id: str, ctx: dict, days: int) -> list[dict]:
    """Entradas previstas (Ajustes) que ainda não chegaram, entre hoje e o fim da janela."""
    incomes = _select("expected_incomes", user_id, active=("eq", True))
    if not incomes:
        return []
    names = {str(row["id"]): row.get("name") or "" for row in _rows("categories", user_id)}
    today, ends = ctx["today"], ctx["today"] + timedelta(days=days)
    found, month = [], pl.first_of(today)
    while month <= ends:
        slots, matched, _ = fl._month_slots(month, today, incomes, ctx["txs"], names)
        found += [{"date": slot["date"], "name": slot["income"]["name"], "amount_cents": slot["income"]["amount_cents"]}
                  for index, slot in enumerate(slots) if index not in matched and today <= slot["date"] <= ends]
        month = pl.add_months(month, 1)
    return found


@router.get("/cash")
def cash(days: int = Query(30, ge=7, le=120), user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    incomes = upcoming_incomes(user_id, ctx, days)
    return {**cash_projection(ctx, _balance(user_id), incomes, days, dismissed_subs(user_id)),
            "has_income": bool(incomes)}
