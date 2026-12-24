"""Cartões em visão de BI: fatura aberta, assinaturas, ciclo e a grade de contas mês a mês (`/v2/cards/overview`, `/v2/grid`)."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from statistics import mean, pstdev

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from app import flow as fl
from app import planner as pl
from app.bills import _card_view, _select, refresh
from app.database import supabase_client
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["cartoes"])

SUB_PREFIX = "sub:"
MIN_SUB_CENTS = 500  # abaixo de R$ 5 não vale tratar como assinatura


# --------------------------------------------------------------------------- assinaturas

def dismissed_subs(user_id: str) -> set[str]:
    rows = _select("bill_suggestion_dismissals", user_id, "key")
    return {row["key"][len(SUB_PREFIX):] for row in rows if str(row["key"]).startswith(SUB_PREFIX)}


def detect_subscriptions(card: dict, purchases: list[dict], today: date, dismissed=frozenset()) -> list[dict]:
    """Compras que se repetem todo mês no cartão, com valor parecido: streaming, música, nuvem, academia.

    Precisa de 2 meses ou mais, uma cobrança por mês e a última nos últimos 45 dias (senão já foi cancelada).
    """
    since = pl.add_months(pl.first_of(today), -5)
    groups: dict[str, list[dict]] = defaultdict(list)
    for tx in purchases:
        if (tx["nature"] != "credit_card_purchase" or tx["inst_total"] or not tx["date"] or tx["date"] < since
                or tx.get("cancelled_on")):
            continue
        key = pl.merchant_key(tx["description"])
        if key and key not in dismissed:
            groups[key].append(tx)
    fallback = pl.card_fallback_month(card, purchases, today)
    found = []
    for key, rows in groups.items():
        months = {pl.month_key(tx["date"]) for tx in rows}
        amounts = [tx["amount_cents"] for tx in rows]
        latest = max(rows, key=lambda tx: tx["date"])
        if (len(months) < 2 or len(rows) > len(months) * 1.34 or mean(amounts) < MIN_SUB_CENTS
                or (len(amounts) > 1 and pstdev(amounts) / mean(amounts) > 0.15)
                or (today - latest["date"]).days > 45):
            continue
        following = pl.clamp_day(pl.add_months(pl.first_of(latest["date"]), 1), latest["date"].day)
        if following < today - timedelta(days=3):
            following = pl.clamp_day(pl.add_months(pl.first_of(following), 1), latest["date"].day)
        probe = {"date": following, "bill_month": None, "inst_total": None}
        found.append({
            "key": key, "name": pl.display_name(latest["description"]), "amount_cents": latest["amount_cents"],
            "last_date": latest["date"], "next_date": following,
            "next_bill_month": pl.bill_month_of(probe, card, fallback),
            "seen_months": {pl.bill_month_of(tx, card, fallback) for tx in rows},
        })
    found.sort(key=lambda sub: (-sub["amount_cents"], sub["name"]))
    return found


def subs_in(subs: list[dict], month: str) -> int:
    """O que as assinaturas ainda vão lançar na fatura de `month` (as já lançadas estão em posted)."""
    return sum(sub["amount_cents"] for sub in subs if month >= sub["next_bill_month"] and month not in sub["seen_months"])


def month_figures(entry: dict, subs: list[dict]) -> dict:
    """Certo, estimado e assinaturas de uma fatura. A média de compras novas perde o que as assinaturas já cobrem."""
    extra = subs_in(subs, entry["month"])
    certain = entry["posted_cents"] + entry["installments_cents"] + extra
    return {"certain_cents": certain, "may_add_cents": max(entry["estimated_cents"] - extra, 0), "subs_cents": extra}


_MONTHS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]
_NAMES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro",
          "novembro", "dezembro"]


def _short(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]}"


def _sub_note(sub: dict, month: str, today: date) -> tuple[str, bool]:
    """(frase, certa nesta fatura?) para a lista de assinaturas."""
    if month >= sub["next_bill_month"] and month not in sub["seen_months"]:
        return f"Certa, cobra dia {_short(sub['next_date'])}", True
    if month in sub["seen_months"]:
        return f"Cobrada em {_short(sub['last_date'])}, próxima {_short(sub['next_date'])}", True
    return f"Próxima em {_short(sub['next_date'])}, fatura seguinte", False


# --------------------------------------------------------------------------- cartões

def card_overview(ctx: dict, dismissed=frozenset(), categories: dict | None = None) -> dict:
    today = ctx["today"]
    categories = categories or {}
    cards, all_subs, plans_cents = [], 0, 0
    months_total: dict[str, dict] = {}
    for card in ctx["cards"]:
        view = _card_view(card, ctx, months=6)
        purchases = pl.card_purchases(str(card["id"]), ctx["txs"])
        subs = detect_subscriptions(card, purchases, today, dismissed)
        entries = {e["month"]: e for e in view["months"]}
        focus = entries.get(view["focus_month"])
        if not focus:
            continue
        figures = month_figures(focus, subs)
        closes = pl.to_date(focus.get("closing_date"))
        opens = None
        if closes:
            before = pl.prev_closing(card, focus["month"])
            opens = before + timedelta(days=1) if before else None
        pct = None
        if closes and opens and closes > opens:
            pct = min(max((today - opens).days / (closes - opens).days, 0), 1)
        sub_keys = {sub["key"] for sub in subs}
        buys = []
        for item in view["purchases"]:
            if item["bill_month"] != focus["month"]:
                continue
            bought = pl.to_date(item["date"])
            sub = pl.merchant_key(item["description"]) in sub_keys
            note = ("Crédito da compra cancelada" if item["cancel_credit"]
                    else f"Parcela {item['installment_number']}/{item['installment_total']}" if item["installment_total"]
                    else "Assinatura, repete todo mês" if sub else categories.get(item["category_id"], "Sem categoria"))
            if item["cancelled"] and not item["cancel_credit"]:
                note += ", cancelada"
            buys.append({"date": item["date"], "name": pl.display_name(item["description"]), "note": note,
                         "amount_cents": item["amount_cents"], "day": bought.day if bought else None,
                         # O que o app precisa para abrir o lançamento, que pode ser de um mês que ele não carregou.
                         "id": item["id"].removeprefix("cancel:"), "description": item["description"],
                         "category_id": item["category_id"], "installment_number": item["installment_number"],
                         "installment_total": item["installment_total"], "bill_month": item["bill_month"],
                         "cancelled": item["cancelled"], "cancelled_on": item["cancelled_on"], "original_cents": item["original_cents"],
                         "credit": item["amount_cents"] < 0})
        future = []
        for month in sorted(m for m in entries if m > focus["month"])[:4]:
            fig = month_figures(entries[month], subs)
            if fig["certain_cents"] > 0:
                label = _NAMES[int(month[5:7]) - 1].capitalize()
                closing = entries[month].get("closing_date")
                future.append({"month": month, "label": label, "certain_cents": fig["certain_cents"],
                               "may_add_cents": fig["may_add_cents"],
                               "closing_date": closing})
        check = None
        previous = pl.month_key(pl.add_months(pl.parse_month(focus["month"]), -1))
        last = entries.get(previous)
        listed = next((row for row in card.get("calendar") or [] if pl.month_key(row["due"]) == previous), None)
        bank = listed["total_cents"] if listed and listed["total_cents"] > 0 else (last or {}).get("paid_cents")
        if last and bank:
            app = last["posted_cents"] + last["installments_cents"]
            check = {"month": previous, "label": _NAMES[int(previous[5:7]) - 1], "app_cents": app,
                     "bank_cents": int(bank), "difference_cents": int(bank) - app}
        for entry in view["months"][:4]:
            fig = month_figures(entry, subs)
            slot = months_total.setdefault(entry["month"], {"certain_cents": 0, "may_add_cents": 0})
            slot["certain_cents"] += fig["certain_cents"]
            slot["may_add_cents"] += fig["may_add_cents"]
        all_subs += sum(sub["amount_cents"] for sub in subs)
        plans_cents += sum(plan["remaining_cents"] for plan in view["plans"])
        cards.append({
            "id": view["id"], "name": view["name"], "due_date": focus.get("due_date"),
            "closing_date": focus.get("closing_date"), "opens_on": opens.isoformat() if opens else None,
            "closes_in_days": (closes - today).days if closes else None, "cycle_share": pct,
            "month": focus["month"], "posted_cents": focus["posted_cents"], "installments_cents": focus["installments_cents"],
            "subs_pending_cents": figures["subs_cents"], "certain_cents": figures["certain_cents"],
            "may_add_cents": figures["may_add_cents"], "dates_suspect": view["dates_suspect"],
            "purchases": buys[:40],
            "subscriptions": [{"key": sub["key"], "name": sub["name"], "amount_cents": sub["amount_cents"],
                               "note": _sub_note(sub, focus["month"], today)[0],
                               "certain": _sub_note(sub, focus["month"], today)[1]} for sub in subs],
            "future": future, "check": check,
        })
    cards.sort(key=lambda c: (c["due_date"] or "9999", c["name"]))
    return {
        "today": today.isoformat(), "cards": cards,
        "certain_cents": sum(c["certain_cents"] for c in cards), "may_add_cents": sum(c["may_add_cents"] for c in cards),
        "subs_month_cents": all_subs, "installments_total_cents": plans_cents,
        "months": [{"month": m, "label": _MONTHS[int(m[5:7]) - 1], **values}
                   for m, values in sorted(months_total.items()) if m >= min((c["month"] for c in cards), default="")][:3],
    }


class DismissSub(BaseModel):
    key: str = Field(min_length=1, max_length=100)


@router.get("/cards/overview")
def cards_overview(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    names = {str(row["id"]): row.get("name") or "" for row in _rows("categories", user_id)}
    return card_overview(ctx, dismissed_subs(user_id), names)


@router.post("/cards/subscriptions/dismiss", status_code=204)
def dismiss_subscription(data: DismissSub, user_id: str = Depends(_user_id)):
    """Esta compra não é assinatura: sai da lista e das previsões."""
    supabase_client.table("bill_suggestion_dismissals").upsert(
        {"user_id": user_id, "key": SUB_PREFIX + data.key.strip().lower()}, on_conflict="user_id,key").execute()


# --------------------------------------------------------------------------- grade mês a mês

def month_grid(ctx: dict, incomes: list[dict], names: dict[str, str], months: int, dismissed=frozenset()) -> dict:
    today = ctx["today"]
    keys = [pl.month_key(pl.add_months(pl.first_of(today), k)) for k in range(months)]
    rows: list[dict] = []

    def blank():
        return {k: {"cents": 0, "estimated": False} for k in keys}

    income_rows: dict[str, dict] = {}
    for key in keys:
        slots, _, _ = fl._month_slots(pl.parse_month(key), today, incomes, ctx["txs"], names)
        for slot in slots:
            row = income_rows.setdefault(slot["income"]["name"], {"name": slot["income"]["name"],
                                                                  "note": f"dia {slot['date'].day}", "kind": "income",
                                                                  "cells": blank()})
            row["cells"][key]["cents"] += int(slot["income"]["amount_cents"])
    rows += income_rows.values()

    bills = {bill["id"]: bill for bill in ctx["bills"]}
    bill_rows: dict[str, dict] = {}
    for occ in ctx["occurrences"]:
        bill = bills.get(occ["bill_id"])
        key = pl.month_key(occ["month"])
        if not bill or bill["kind"] in ("card", "tracker") or not bill["active"] or occ["status"] == "skipped" or key not in keys:
            continue
        variable = bill["kind"] == "variable" and occ["status"] != "paid"
        note = "pela média" if bill["kind"] == "variable" else (
            f"parcela {occ['installment_number']}/{bill['installment_count']} · dia {occ['due_date'].day}"
            if bill["kind"] == "installment" and occ.get("installment_number") and bill.get("installment_count")
            else f"dia {occ['due_date'].day}")
        row = bill_rows.setdefault(bill["id"], {"name": bill["name"], "note": note, "kind": "variable" if bill["kind"] == "variable" else "fixed",
                                                "day": occ["due_date"].day, "cells": blank()})
        cents = int(occ.get("paid_cents") or occ["expected_cents"]) if occ["status"] == "paid" else int(occ["expected_cents"])
        row["cells"][key] = {"cents": cents, "estimated": variable}
    rows += sorted(bill_rows.values(), key=lambda r: (r["kind"] == "variable", r["day"], r["name"]))

    may_add = blank()
    for card in ctx["cards"]:
        view = _card_view(card, ctx, months=months + 2)
        subs = detect_subscriptions(card, pl.card_purchases(str(card["id"]), ctx["txs"]), today, dismissed)
        row = {"name": view["name"], "note": "lançado, parcelas e assinaturas", "kind": "card", "cells": blank()}
        for entry in view["months"]:
            if entry["month"] in keys:
                fig = month_figures(entry, subs)
                row["cells"][entry["month"]] = {"cents": fig["certain_cents"], "estimated": False}
                may_add[entry["month"]]["cents"] += fig["may_add_cents"]
        rows.append(row)
    if any(cell["cents"] for cell in may_add.values()):
        rows.append({"name": "Cartões, pode entrar", "note": "pela média de compras", "kind": "card_estimate",
                     "cells": {k: {**v, "estimated": True} for k, v in may_add.items()}})

    spend = [r for r in rows if r["kind"] != "income"]
    totals = []
    for key in keys:
        income = sum(r["cells"][key]["cents"] for r in rows if r["kind"] == "income")
        certain = sum(r["cells"][key]["cents"] for r in spend if not r["cells"][key]["estimated"])
        estimated = sum(r["cells"][key]["cents"] for r in spend if r["cells"][key]["estimated"])
        totals.append({"month": key, "label": _MONTHS[int(key[5:7]) - 1], "income_cents": income, "certain_cents": certain,
                       "estimated_cents": estimated, "left_cents": income - certain - estimated})
    return {"months": [{"month": k, "label": _MONTHS[int(k[5:7]) - 1]} for k in keys],
            "rows": [{"name": r["name"], "note": r["note"], "kind": r["kind"],
                      "cells": [r["cells"][k] for k in keys]} for r in rows],
            "totals": totals}


@router.get("/grid")
def grid(months: int = Query(4, ge=2, le=6), user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    incomes = _select("expected_incomes", user_id, active=("eq", True))
    names = {str(row["id"]): row.get("name") or "" for row in _rows("categories", user_id)}
    return month_grid(ctx, incomes, names, months, dismissed_subs(user_id))
