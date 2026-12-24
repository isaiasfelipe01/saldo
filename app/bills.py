"""API de planejamento: contas do mês, faturas, parcelas, previsão e lembretes (`/v2`)."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from statistics import mean
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import planner as pl
from app import card_bills
from app.database import supabase_client
from app.mobile import _rows, _user_id

router = APIRouter(prefix="/v2", tags=["planejamento"])

STALE_AFTER = 45  # segundos entre atualizações automáticas (detecção de pagamentos etc.)
HORIZON_BEHIND, HORIZON_AHEAD = 1, 13  # meses gerados antes e depois do mês atual
TX_COLUMNS = ("id,description,amount_cents,transaction_date,transaction_type,transaction_nature,category_id,"
              "financial_account_id,credit_card_id,excluded_from_income_expense,is_provision,"
              "ccm:raw_payload->creditCardMetadata,raw_description:raw_payload->>descriptionRaw,"
              "raw_category:raw_payload->>category")
CANCEL_COLUMNS = ",cancelled_on,cancelled_mode"

_refreshed: dict[str, float] = {}
_tx_cache: dict[str, tuple[float, list[dict]]] = {}


def invalidate(user_id: str, force_refresh: bool = True) -> None:
    """Chamado após mudanças nos dados de base (sincronização, categoria, datas do cartão):
    força reler lançamentos e refazer a detecção de pagamentos na próxima leitura."""
    _tx_cache.pop(user_id, None)
    if force_refresh:
        _refreshed.pop(user_id, None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- leitura

def _select(table: str, user_id: str, columns: str = "*", **filters) -> list[dict]:
    rows, offset = [], 0
    while True:
        query = supabase_client.table(table).select(columns).eq("user_id", user_id)
        for key, (op, value) in filters.items():
            query = getattr(query, op)(key, value)
        page = query.range(offset, offset + 999).execute().data or []
        rows.extend(page)
        if len(page) < 1000:
            return rows
        offset += 1000


def _transactions(user_id: str, today: date) -> list[dict]:
    cached = _tx_cache.get(user_id)
    if cached and time.time() - cached[0] < STALE_AFTER:
        return cached[1]
    since = pl.add_months(pl.first_of(today), -6).isoformat()
    try:
        rows = _select("transactions", user_id, TX_COLUMNS + CANCEL_COLUMNS, transaction_date=("gte", since))
    except Exception as error:
        if "cancelled_" not in str(error):
            raise
        rows = _select("transactions", user_id, TX_COLUMNS, transaction_date=("gte", since))  # banco ainda sem o campo
    txs = [pl.prep_tx(row) for row in rows]
    _tx_cache[user_id] = (time.time(), txs)
    return txs


def _horizon(today: date) -> list[date]:
    return [pl.add_months(pl.first_of(today), k) for k in range(-HORIZON_BEHIND, HORIZON_AHEAD)]


# --------------------------------------------------------------------------- atualização

def _estimate(bill: dict, history: list[dict]) -> int:
    """Conta variável: média do que foi pago nos últimos meses; sem histórico, a estimativa cadastrada."""
    paid = [row["paid_cents"] for row in sorted(history, key=lambda r: r["due_date"], reverse=True)
            if row.get("paid_cents")][:3]
    return int(mean(paid)) if paid else int(bill.get("amount_cents") or 0)


def card_hint(card: dict) -> tuple[str, int] | None:
    """Fatura que o próprio cartão informa: vencimento (mês) e valor em aberto."""
    due = pl.to_date(((card.get("raw_payload") or {}).get("creditData") or {}).get("balanceDueDate"))
    cents = int(card.get("current_bill_cents") or 0)
    # Vencimento que já passou: o banco está falando de uma fatura antiga, não da aberta.
    return (pl.month_key(due), cents) if due and cents > 0 and due >= pl.today_br() else None


def _hint(card: dict, purchases: list[dict]) -> tuple[str, int] | None:
    """O valor informado pelo cartão, menos quando há compra cancelada: ele pode ainda contar a compra."""
    return None if any(tx.get("cancelled_on") for tx in purchases) else card_hint(card)


def _spread_cancellations(user_id: str, cards: list[dict], txs: list[dict], today: date) -> None:
    """Parcela que o banco listou depois da marcação e o estorno que chegou ganham a mesma marca da compra."""
    for card in cards:
        purchases = pl.card_purchases(str(card["id"]), txs)
        by_id = {tx["id"]: tx for tx in purchases}
        for group, effect in pl.cancelled_groups(card, purchases, today):
            source = next(tx for tx in group if tx.get("cancelled_on"))
            missing = [row_id for row_id in [tx["id"] for tx in group] + effect["refund_ids"]
                       if not by_id[row_id].get("cancelled_on")]
            if not missing:
                continue
            mark = {"cancelled_on": source["cancelled_on"], "cancelled_mode": source.get("cancelled_mode")}
            (supabase_client.table("transactions").update({**mark, "cancelled_on": mark["cancelled_on"].isoformat()})
             .eq("user_id", user_id).in_("id", missing).execute())
            for row_id in missing:
                by_id[row_id].update(mark)


def _ensure_card_bills(user_id: str, bills: list[dict], cards: list[dict]) -> list[dict]:
    have = {str(bill["credit_card_id"]) for bill in bills if bill["kind"] == "card"}
    fresh = [{"user_id": user_id, "name": card.get("name") or "Cartão", "kind": "card",
              "credit_card_id": str(card["id"]), "due_day": card.get("due_day"),
              "starts_on": pl.first_of(pl.today_br()).isoformat()}
             for card in cards if str(card["id"]) not in have]
    if fresh:
        supabase_client.table("bills").insert(fresh).execute()
        bills = _select("bills", user_id)
    return bills


def _ensure_occurrences(user_id: str, bills: list[dict], occurrences: list[dict], today: date) -> bool:
    by_bill: dict[str, list[dict]] = {}
    for row in occurrences:
        by_bill.setdefault(row["bill_id"], []).append(row)
    fresh = []
    for bill in bills:
        if bill["kind"] not in ("fixed", "variable") or not bill["active"] or not bill.get("due_day"):
            continue
        history = by_bill.get(bill["id"], [])
        have = {row["due_date"] for row in history}
        starts = pl.first_of(pl.to_date(bill["starts_on"]))
        ends = pl.first_of(pl.to_date(bill["ends_on"])) if bill.get("ends_on") else None
        for month in _horizon(today):
            if month < starts or (ends and month > ends):
                continue
            due = pl.clamp_day(month, bill["due_day"])
            if due.isoformat() in have:
                continue
            amount = _estimate(bill, history) if bill["kind"] == "variable" else int(bill.get("amount_cents") or 0)
            fresh.append({"user_id": user_id, "bill_id": bill["id"], "due_date": due.isoformat(),
                          "month": month.isoformat(), "expected_cents": amount})
    for offset in range(0, len(fresh), 100):
        (supabase_client.table("bill_occurrences")
         .upsert(fresh[offset:offset + 100], on_conflict="bill_id,due_date", ignore_duplicates=True).execute())
    return bool(fresh)


def closed_invoice_patch(row: dict, certain: int, due: date, closed: bool) -> dict:
    """O que gravar numa fatura fechada: o valor é a soma das compras entre um fechamento e o outro.

    Compras que chegam depois do fechamento e datas do cartão corrigidas mudam a soma, então ela é refeita
    enquanto a fatura está fechada, mesmo depois de paga: o valor pago não muda, e a diferença aparece em
    "conferir com o banco". Se um pagamento detectado automaticamente cobre bem menos que a soma (pagou antes
    de uma compra), a fatura volta a ficar em aberto só com o que falta. Pagamento confirmado à mão nunca reabre.
    """
    patch: dict = {}
    if closed and not row.get("locked"):
        patch["locked"] = True
    elif not closed and row.get("locked") and row["status"] == "pending":
        patch["locked"] = False  # datas do cartão corrigidas: a fatura ainda não fechou
    status, auto = row["status"], row.get("paid_via") == "auto"
    if certain > 0 and (status == "pending" or not row["expected_cents"] or status == "paid"):
        if row["expected_cents"] != certain:
            patch["expected_cents"] = certain
        if status == "pending" and row["due_date"] != due.isoformat():
            patch["due_date"] = due.isoformat()
        paid = int(row.get("paid_cents") or 0)
        if status == "paid" and auto and paid and paid < certain * 0.9 and certain - paid > 2000:
            patch["status"] = "pending"
    return patch


def _sync_card_occurrences(user_id: str, bills: list[dict], cards: list[dict], occurrences: list[dict],
                           txs: list[dict], today: date) -> bool:
    card_bill = {str(bill["credit_card_id"]): bill for bill in bills if bill["kind"] == "card"}
    existing = {(row["bill_id"], row["month"][:7]): row for row in occurrences}
    changed = False
    for card in cards:
        bill = card_bill.get(str(card["id"]))
        if not bill or not (card.get("calendar") or card.get("due_day")):
            continue
        purchases = pl.invoice_purchases(card, txs, today)
        plans = pl.installment_plans(card, purchases, today)
        for entry in pl.card_months(card, purchases, plans, today, count=4, hint=_hint(card, purchases)):
            certain = entry["posted_cents"] + entry["installments_cents"]
            month = pl.parse_month(entry["month"])
            due = pl.due_date_of(card, entry["month"])
            row = existing.get((bill["id"], entry["month"]))
            closed = pl.is_closed(card, entry["month"], today)
            if row is None:
                if certain <= 0 or due < today - timedelta(days=20):
                    continue
                supabase_client.table("bill_occurrences").upsert({
                    "user_id": user_id, "bill_id": bill["id"], "due_date": due.isoformat(),
                    "month": month.isoformat(), "expected_cents": certain, "locked": closed,
                }, on_conflict="bill_id,due_date", ignore_duplicates=True).execute()
                changed = True
            elif closed or row.get("locked"):
                patch = closed_invoice_patch(row, certain, due, closed)
                if patch:
                    patch["updated_at"] = _now()
                    (supabase_client.table("bill_occurrences").update(patch)
                     .eq("id", row["id"]).eq("user_id", user_id).execute())
                    changed = True
            elif row["status"] == "pending" and (row["expected_cents"] != certain
                                                 or row["due_date"] != due.isoformat()):
                (supabase_client.table("bill_occurrences")
                 .update({"expected_cents": certain, "due_date": due.isoformat(), "updated_at": _now()})
                 .eq("id", row["id"]).eq("user_id", user_id).execute())
                changed = True
    return changed


def _detect_payments(user_id: str, bills: list[dict], cards: list[dict], occurrences: list[dict],
                     txs: list[dict], today: date) -> bool:
    bills_by_id = {bill["id"]: bill for bill in bills}
    cards_by_id = {str(card["id"]): card for card in cards}
    used = {row["transaction_id"] for row in occurrences if row.get("transaction_id")}
    carry = pl.card_carryover(occurrences, bills)
    recent = [{**row, "due_date": pl.to_date(row["due_date"]),
               "expected_cents": row["expected_cents"] + carry.get(str(row["id"]), {}).get("cents", 0)}
              for row in occurrences
              if row["status"] == "pending" and pl.to_date(row["due_date"]) >= today - timedelta(days=60)]
    found = pl.match_payments(recent, bills_by_id, txs, used)
    found += pl.match_card_payments(recent, bills_by_id, cards_by_id, txs, used)
    for match in found:
        payload = {"paid_cents": match["paid_cents"], "paid_on": match["paid_on"].isoformat(),
                   "transaction_id": match["transaction_id"], "paid_via": "auto", "updated_at": _now(),
                   "status": "paid" if match.get("settled", True) else "pending"}
        (supabase_client.table("bill_occurrences").update(payload)
         .eq("id", match["occurrence_id"]).eq("user_id", user_id).execute())
    return bool(found)


def refresh(user_id: str, force: bool = False) -> dict:
    """Mantém o planejamento em dia e devolve tudo que as telas precisam, já lido do banco."""
    today = pl.today_br()
    stale = force or time.time() - _refreshed.get(user_id, 0) > STALE_AFTER
    bills = _select("bills", user_id)
    cards = _rows("credit_cards", user_id)
    calendars = card_bills.load_calendars(user_id)
    for card in cards:
        card["calendar"] = calendars.get(str(card["id"]), [])
    start = _horizon(today)[0].isoformat()
    txs = _transactions(user_id, today)
    occurrences = _select("bill_occurrences", user_id, month=("gte", start))
    if stale:
        bills = _ensure_card_bills(user_id, bills, cards)
        _spread_cancellations(user_id, cards, txs, today)
        changed = _ensure_occurrences(user_id, bills, occurrences, today)
        changed |= _sync_card_occurrences(user_id, bills, cards, occurrences, txs, today)
        occurrences = _select("bill_occurrences", user_id, month=("gte", start)) if changed else occurrences
        if _detect_payments(user_id, bills, cards, occurrences, txs, today):
            occurrences = _select("bill_occurrences", user_id, month=("gte", start))
        _refreshed[user_id] = time.time()
    for row in occurrences:
        row["due_date"] = pl.to_date(row["due_date"])
        row["month"] = pl.to_date(row["month"])
    return {"today": today, "bills": bills, "cards": cards, "occurrences": occurrences, "txs": txs,
            "carry": pl.card_carryover(occurrences, bills)}


# --------------------------------------------------------------------------- visões

def _definition(bill: dict) -> dict:
    return {"id": bill["id"], "name": bill["name"], "kind": bill["kind"], "amount_cents": bill.get("amount_cents"),
            "due_day": bill.get("due_day"), "category_id": bill.get("category_id"),
            "keywords": bill.get("match_keywords") or [], "installment_count": bill.get("installment_count"),
            "ends_on": bill.get("ends_on"), "credit_card_id": bill.get("credit_card_id")}


def dates_suspect(card: dict) -> bool:
    """Datas ausentes ou iguais (fechamento = vencimento) costumam ser valores padrão, não os reais."""
    return not pl.dates_trusted(card)


def _view(row: dict, ctx: dict) -> dict:
    bill = next(bill for bill in ctx["bills"] if bill["id"] == row["bill_id"])
    status = pl.status_of(row, ctx["today"])
    card = next((c for c in ctx["cards"] if str(c["id"]) == str(bill.get("credit_card_id"))), None)
    needs_dates = bool(card) and dates_suspect(card)
    if needs_dates and status == "overdue":
        status = "pending"  # sem as datas reais do cartão, não dá para dizer que atrasou
    paid = row.get("paid_cents") or 0
    # Fatura de cartão ignorada em mês anterior: o que ficou sem pagar vem somado nesta fatura.
    carry = ctx.get("carry", {}).get(str(row["id"]), {})
    carried = carry.get("cents", 0)
    expected = row["expected_cents"] + carried
    return {
        "id": row["id"], "bill_id": bill["id"], "name": bill["name"], "kind": bill["kind"],
        "due_date": row["due_date"].isoformat(), "month": pl.month_key(row["month"]),
        "days_until": (row["due_date"] - ctx["today"]).days, "expected_cents": expected,
        "included_cents": carried, "included_from": carry.get("months", []),
        "paid_cents": row.get("paid_cents"), "paid_on": row.get("paid_on"), "paid_via": row.get("paid_via"),
        "status": status, "partial": status != "paid" and paid > 0,
        "remaining_cents": 0 if status in ("paid", "skipped") else max(expected - paid, 0),
        "installment_number": row.get("installment_number"), "installment_count": bill.get("installment_count"),
        "category_id": bill.get("category_id"), "credit_card_id": bill.get("credit_card_id"),
        "needs_dates": needs_dates, "locked": bool(row.get("locked")), "definition": _definition(bill),
    }


_ORDER = {"overdue": 0, "pending": 1, "paid": 2, "skipped": 3}


def _views(ctx: dict, month: Optional[str] = None) -> list[dict]:
    bills = {bill["id"]: bill for bill in ctx["bills"]}
    rows = [row for row in ctx["occurrences"]
            if row["bill_id"] in bills and bills[row["bill_id"]]["kind"] != "tracker"
            and bills[row["bill_id"]]["active"] and (month is None or pl.month_key(row["month"]) == month)]
    views = [_view(row, ctx) for row in rows]
    views.sort(key=lambda v: (_ORDER[v["status"]], v["due_date"], v["name"]))
    return views


def _totals(views: list[dict]) -> dict:
    live = [v for v in views if v["status"] != "skipped"]
    return {
        "expected_cents": sum(v["expected_cents"] for v in live),
        "paid_cents": sum((v["paid_cents"] or v["expected_cents"]) if v["status"] == "paid" else (v["paid_cents"] or 0)
                          for v in live),
        "remaining_cents": sum(v["remaining_cents"] for v in live),
        "overdue_count": sum(1 for v in live if v["status"] == "overdue"),
        "overdue_cents": sum(v["remaining_cents"] for v in live if v["status"] == "overdue"),
        "pending_count": sum(1 for v in live if v["status"] == "pending"),
        "paid_count": sum(1 for v in live if v["status"] == "paid"),
    }


def _card_view(card: dict, ctx: dict, months: int = 13) -> dict:
    today, card_id = ctx["today"], str(card["id"])
    purchases = pl.invoice_purchases(card, ctx["txs"], today)
    plans = pl.installment_plans(card, purchases, today)
    bill = next((b for b in ctx["bills"] if b.get("credit_card_id") == card_id and b["kind"] == "card"), None)
    occurrences = {pl.month_key(r["month"]): r for r in ctx["occurrences"] if bill and r["bill_id"] == bill["id"]}
    entries = pl.card_months(card, purchases, plans, today, count=months, hint=_hint(card, purchases))
    fallback = pl.card_fallback_month(card, purchases, today)
    for entry in entries:
        row = occurrences.get(entry["month"])
        entry["status"] = pl.status_of(row, today) if row else None
        entry["occurrence_id"] = row["id"] if row else None
        entry["paid_cents"] = row.get("paid_cents") if row else None
        if row and row.get("locked"):
            total = row["expected_cents"]
            entry.update(posted_cents=total, installments_cents=0, estimated_cents=0, total_cents=total,
                         open=False, locked=True)
        due = pl.due_date_of(card, entry["month"])
        entry["due_date"] = due.isoformat() if due else None
    first_month = pl.month_key(pl.add_months(pl.first_of(today), -1))
    # Fatura em destaque: a próxima que ainda não foi paga. Meses passados sem registro já ficaram para trás.
    open_entries = [e for e in entries if e["month"] >= first_month and e["status"] not in ("paid", "skipped")
                    and (e["status"] is not None or (e["due_date"] or "") >= today.isoformat())]
    focus = (open_entries or [e for e in entries if e["month"] == pl.month_key(today)])[0]
    bill_rows = sorted(((tx, pl.bill_month_of(tx, card, fallback)) for tx in purchases),
                       key=lambda pair: pair[0]["date"] or today, reverse=True)
    bill_rows = [(tx, month) for tx, month in bill_rows if month >= first_month and not tx.get("hidden")]
    limit = int(card.get("limit_total_cents") or 0)
    available = card.get("limit_available_cents")
    return {
        "id": card_id, "name": card.get("name") or "Cartão", "institution_name": card.get("institution_name"),
        "limit_total_cents": limit, "limit_available_cents": available,
        "limit_used_cents": max(limit - int(available), 0) if available is not None else int(card.get("current_bill_cents") or 0),
        "closing_day": card.get("closing_day"), "due_day": card.get("due_day"),
        "dates_suspect": dates_suspect(card),
        "focus_month": focus["month"], "months": entries,
        "purchases": [{"id": tx["id"], "description": tx["description"], "amount_cents": pl.bill_value(tx),
                       "date": tx["date"].isoformat() if tx["date"] else None, "category_id": tx["category_id"],
                       "installment_number": tx["inst_number"],
                       "installment_total": None if tx.get("cancel_credit") else tx["inst_total"],
                       "bill_month": month, "cancelled": bool(tx.get("cancelled_on")), "original_cents": tx["amount_cents"],
                       "cancelled_on": tx["cancelled_on"].isoformat() if tx.get("cancelled_on") else None,
                       "cancel_credit": bool(tx.get("cancel_credit"))}
                      for tx, month in bill_rows[:250]],
        "plans": [{k: v for k, v in plan.items() if k not in ("months", "seen", "amounts")} for plan in plans],
    }


def _manual_plans(ctx: dict) -> list[dict]:
    today_key = pl.month_key(ctx["today"])
    plans = []
    for bill in ctx["bills"]:
        if bill["kind"] != "installment" or not bill["active"]:
            continue
        rows = sorted((r for r in ctx["occurrences"] if r["bill_id"] == bill["id"]), key=lambda r: r["due_date"])
        left = [r for r in rows if r["status"] != "paid" and r["status"] != "skipped"]
        if not left:
            continue
        plans.append({
            "source": "manual", "bill_id": bill["id"], "card_id": None, "name": bill["name"],
            "installment_cents": int(bill.get("amount_cents") or 0), "total": bill.get("installment_count") or len(rows),
            "number": left[0].get("installment_number") or 1, "remaining": len(left),
            "remaining_cents": sum(r["expected_cents"] for r in left),
            "next_month": pl.month_key(left[0]["month"]), "final_month": pl.month_key(left[-1]["month"]),
            "next_due_date": left[0]["due_date"].isoformat(),
        })
    return plans


def _forecast(ctx: dict, months: int) -> list[dict]:
    today = ctx["today"]
    keys = [pl.month_key(pl.add_months(pl.first_of(today), k)) for k in range(months)]
    out = {key: {"month": key, "cards_cents": 0, "bills_cents": 0, "installments_cents": 0,
                 "estimated_cents": 0, "paid_cents": 0, "items": []} for key in keys}
    for card in ctx["cards"]:
        view = _card_view(card, ctx, months=months + 1)
        for entry in view["months"]:
            if entry["month"] in out and entry["total_cents"] > 0:
                slot = out[entry["month"]]
                certain = entry["posted_cents"] + entry["installments_cents"]
                slot["cards_cents"] += certain
                slot["estimated_cents"] += entry["estimated_cents"]
                if entry["status"] == "paid":
                    slot["paid_cents"] += entry["paid_cents"] or certain
                slot["items"].append({"label": view["name"], "kind": "card", "amount_cents": certain,
                                      "estimated_cents": entry["estimated_cents"], "paid": entry["status"] == "paid"})
    bills = {bill["id"]: bill for bill in ctx["bills"]}
    for row in ctx["occurrences"]:
        bill = bills.get(row["bill_id"])
        key = pl.month_key(row["month"])
        if not bill or bill["kind"] in ("card", "tracker") or not bill["active"] or key not in out or row["status"] == "skipped":
            continue
        slot = out[key]
        bucket = "installments_cents" if bill["kind"] == "installment" else "bills_cents"
        slot[bucket] += row["expected_cents"]
        if row["status"] == "paid":
            slot["paid_cents"] += row.get("paid_cents") or row["expected_cents"]
        slot["items"].append({"label": bill["name"], "kind": bill["kind"], "amount_cents": row["expected_cents"],
                              "estimated_cents": 0, "paid": row["status"] == "paid"})
    result = []
    for key in keys:
        slot = out[key]
        slot["committed_cents"] = slot["cards_cents"] + slot["bills_cents"] + slot["installments_cents"]
        slot["total_cents"] = slot["committed_cents"] + slot["estimated_cents"]
        slot["items"].sort(key=lambda item: -(item["amount_cents"] + item["estimated_cents"]))
        result.append(slot)
    return result


def _dismissed(user_id: str) -> list[dict]:
    """Sugestões que a pessoa recusou, no formato de conta para entrarem na lista de "já coberto"."""
    rows = _select("bill_suggestion_dismissals", user_id, "key")
    return [{"name": row["key"], "match_keywords": [row["key"]]} for row in rows]


def _suggest(user_id: str, ctx: dict) -> list[dict]:
    covered = [b for b in ctx["bills"] if b["kind"] != "card"] + _dismissed(user_id)
    found = pl.suggest_bills(ctx["txs"], covered, ctx["today"])
    for item in found:
        item["key"] = item["keywords"][0]
    return found


def next_month_plan(ctx: dict, categories: list[dict]) -> dict:
    """Tudo que deve sair no mês que vem: contas, faturas dos cartões e gastos habituais acompanhados.

    "certo" é o que já está lançado ou cadastrado; "estimado" é média (cartão ainda aberto, gasto habitual).
    """
    today = ctx["today"]
    month = pl.month_key(pl.add_months(pl.first_of(today), 1))
    items: list[dict] = []
    for card in ctx["cards"]:
        view = _card_view(card, ctx, months=3)
        entry = next((e for e in view["months"] if e["month"] == month), None)
        if not entry:
            continue
        certain, estimated = entry["posted_cents"] + entry["installments_cents"], entry["estimated_cents"]
        if certain + estimated <= 0:
            continue
        closes = entry.get("closing_date")
        note = (f"fecha em {closes[8:10]}/{closes[5:7]}" if closes else "datas do cartão a confirmar")
        if estimated:
            note += " · resto pela média"
        items.append({"kind": "card", "label": view["name"], "certain_cents": certain, "estimated_cents": estimated,
                      "due_date": entry.get("due_date"), "note": note, "installments_cents": entry["installments_cents"]})
    bills = {bill["id"]: bill for bill in ctx["bills"]}
    for row in ctx["occurrences"]:
        bill = bills.get(row["bill_id"])
        if (not bill or bill["kind"] in ("card", "tracker") or not bill["active"] or row["status"] == "skipped"
                or pl.month_key(row["month"]) != month):
            continue
        note = {"variable": "estimado pela média", "installment": "parcela"}.get(bill["kind"], "conta fixa")
        if bill["kind"] == "installment" and row.get("installment_number") and bill.get("installment_count"):
            note = f"parcela {row['installment_number']}/{bill['installment_count']}"
        variable = bill["kind"] == "variable"
        items.append({"kind": bill["kind"], "label": bill["name"],
                      "certain_cents": 0 if variable else row["expected_cents"],
                      "estimated_cents": row["expected_cents"] if variable else 0,
                      "due_date": row["due_date"].isoformat(), "note": note, "installments_cents": 0})
    for view in _tracker_views(ctx, categories):
        if view["average_cents"] > 0:
            items.append({"kind": "tracker", "label": view["name"], "certain_cents": 0, "estimated_cents": view["average_cents"],
                          "due_date": None, "note": "gasto habitual · média dos 3 meses", "installments_cents": 0})
    items.sort(key=lambda item: (item["due_date"] is None, item["due_date"] or "", item["label"]))
    certain = sum(item["certain_cents"] for item in items)
    estimated = sum(item["estimated_cents"] for item in items)
    groups = {"bills": ("fixed", "variable", "installment"), "cards": ("card",), "usual": ("tracker",)}
    return {"month": month, "certain_cents": certain, "estimated_cents": estimated, "total_cents": certain + estimated,
            "groups": [{"id": gid, "total_cents": sum(i["certain_cents"] + i["estimated_cents"] for i in items if i["kind"] in kinds),
                        "items": [i for i in items if i["kind"] in kinds]} for gid, kinds in groups.items()]}


def _tracker_views(ctx: dict, categories: list[dict]) -> list[dict]:
    views = []
    for bill in ctx["bills"]:
        if bill["kind"] != "tracker" or not bill["active"]:
            continue
        series = pl.tracker_series(bill, ctx["txs"], categories, ctx["today"])
        views.append({"bill_id": bill["id"], "name": bill["name"], "category_id": bill.get("category_id"),
                      "target_cents": bill.get("amount_cents"), "definition": _definition(bill), **series})
    return views


# --------------------------------------------------------------------------- rotas de leitura

@router.get("/home")
def home(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    today = ctx["today"]
    categories = _rows("categories", user_id)
    month = pl.month_key(today)
    views = _views(ctx)
    this_month = [v for v in views if v["month"] == month]
    attention = [v for v in views if v["status"] == "overdue" or (v["status"] == "pending" and v["days_until"] <= 7)]
    forecast = _forecast(ctx, 4)
    balance = sum(int(account.get("balance_cents") or 0) for account in _rows("financial_accounts", user_id)
                  if str(account.get("type", "")).upper() == "BANK")
    return {
        "today": today.isoformat(), "month": month,
        # Saldo das contas hoje e o que ainda sai até o fim do mês (atrasadas incluídas).
        "balance_cents": balance,
        "to_pay_cents": sum(v["remaining_cents"] for v in views
                            if v["status"] in ("overdue", "pending") and v["month"] <= month),
        "summary": _totals(this_month),
        "overdue": _totals([v for v in views if v["status"] == "overdue"]),
        "attention": attention,
        "forecast": [{k: m[k] for k in ("month", "total_cents", "committed_cents", "estimated_cents")} for m in forecast],
        "cards": [_card_view(card, ctx, months=3) for card in ctx["cards"]],
        "trackers": _tracker_views(ctx, categories),
        "suggestions": len(_suggest(user_id, ctx)),
    }


@router.get("/bills")
def list_bills(month: str = Query(..., pattern=r"^\d{4}-(0[1-9]|1[0-2])$"), user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    views = _views(ctx, month)
    return {"month": month, "totals": _totals(views), "items": views}


@router.get("/cards")
def list_cards(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    return {"today": ctx["today"].isoformat(), "cards": [_card_view(card, ctx) for card in ctx["cards"]]}


@router.get("/installments")
def installments(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    current = pl.month_key(ctx["today"])
    plans, by_month = [], {}
    for card in ctx["cards"]:
        purchases = pl.invoice_purchases(card, ctx["txs"], ctx["today"])
        for plan in pl.installment_plans(card, purchases, ctx["today"]):
            for number, month in plan["months"].items():
                if month >= current:
                    by_month[month] = by_month.get(month, 0) + plan["amounts"].get(number, plan["installment_cents"])
            plans.append({**{k: v for k, v in plan.items() if k not in ("months", "seen", "amounts")},
                          "card_name": card.get("name")})
    manual = _manual_plans(ctx)
    for plan in manual:
        for row in ctx["occurrences"]:
            if row["bill_id"] == plan["bill_id"] and row["status"] == "pending":
                key = pl.month_key(row["month"])
                by_month[key] = by_month.get(key, 0) + row["expected_cents"]
    plans = sorted(plans + manual, key=lambda plan: (plan["final_month"], -plan["installment_cents"]))
    return {"plans": plans, "remaining_cents": sum(plan["remaining_cents"] for plan in plans),
            "months": [{"month": month, "total_cents": by_month[month]} for month in sorted(by_month)]}


@router.get("/forecast")
def forecast(months: int = Query(12, ge=1, le=24), user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    return {"months": _forecast(ctx, months)}


@router.get("/trackers")
def trackers(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    return {"trackers": _tracker_views(ctx, _rows("categories", user_id))}


@router.get("/suggestions")
def suggestions(user_id: str = Depends(_user_id)):
    return {"suggestions": _suggest(user_id, refresh(user_id))}


class DismissInput(BaseModel):
    key: str = Field(min_length=1, max_length=120)


@router.post("/suggestions/dismiss", status_code=204)
def dismiss_suggestion(data: DismissInput, user_id: str = Depends(_user_id)):
    """Não sugerir mais esse gasto."""
    supabase_client.table("bill_suggestion_dismissals").upsert(
        {"user_id": user_id, "key": data.key.strip().lower()}, on_conflict="user_id,key").execute()


@router.get("/next-month")
def next_month(user_id: str = Depends(_user_id)):
    ctx = refresh(user_id)
    return {**next_month_plan(ctx, _rows("categories", user_id)), "suggestions": _suggest(user_id, ctx)}


@router.get("/reminders")
def reminders(days: int = Query(2, ge=0, le=30), user_id: str = Depends(_user_id)):
    """Contas atrasadas ou que vencem em até `days` dias (2 por padrão), já descontadas as que o banco mostra pagas."""
    ctx = refresh(user_id, force=True)
    items = [v for v in _views(ctx) if v["status"] in ("overdue", "pending") and v["days_until"] <= days
             and v["days_until"] >= -60 and v["remaining_cents"] > 0]
    return {"today": ctx["today"].isoformat(), "items": [
        {k: v[k] for k in ("id", "name", "due_date", "days_until", "remaining_cents", "status", "kind")}
        for v in items]}


# --------------------------------------------------------------------------- escrita

class BillInput(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: str
    amount_cents: Optional[int] = Field(default=None, ge=0)
    due_day: Optional[int] = Field(default=None, ge=1, le=31)
    category_id: Optional[UUID] = None
    keywords: list[str] = Field(default_factory=list)
    installment_count: Optional[int] = Field(default=None, ge=2, le=120)
    installment_current: int = Field(default=1, ge=1)
    first_due_date: Optional[date] = None
    ends_on: Optional[date] = None


def _clean_keywords(words: list[str]) -> list[str]:
    seen = []
    for word in words:
        word = " ".join(str(word).split())
        if word and word.casefold() not in {w.casefold() for w in seen}:
            seen.append(word)
    return seen[:8]


def _check_category(user_id: str, category_id) -> Optional[str]:
    if not category_id:
        return None
    found = (supabase_client.table("categories").select("id").eq("id", str(category_id))
             .eq("user_id", user_id).execute().data or [])
    if not found:
        raise HTTPException(status_code=404, detail="Categoria não encontrada.")
    return str(category_id)


def _installment_rows(user_id: str, bill_id: str, data: BillInput) -> list[dict]:
    if not data.installment_count or not data.first_due_date or not data.amount_cents:
        raise HTTPException(status_code=422, detail="Informe valor da parcela, quantidade e o vencimento da próxima parcela.")
    if data.installment_current > data.installment_count:
        raise HTTPException(status_code=422, detail="A parcela atual não pode passar do total.")
    first = data.first_due_date
    rows = []
    for index, number in enumerate(range(data.installment_current, data.installment_count + 1)):
        month = pl.add_months(pl.first_of(first), index)
        due = pl.clamp_day(month, first.day)
        rows.append({"user_id": user_id, "bill_id": bill_id, "due_date": due.isoformat(), "month": month.isoformat(),
                     "expected_cents": data.amount_cents, "installment_number": number})
    return rows


@router.post("/bills", status_code=201)
def create_bill(data: BillInput, user_id: str = Depends(_user_id)):
    if data.kind not in ("fixed", "variable", "installment", "tracker"):
        raise HTTPException(status_code=422, detail="Tipo de conta inválido.")
    name = " ".join(data.name.split())
    keywords = _clean_keywords(data.keywords)
    category_id = _check_category(user_id, data.category_id)
    if data.kind in ("fixed", "variable") and not data.due_day:
        raise HTTPException(status_code=422, detail="Informe o dia do vencimento.")
    if data.kind == "fixed" and not data.amount_cents:
        raise HTTPException(status_code=422, detail="Informe o valor da conta.")
    if data.kind == "tracker" and not (category_id or keywords):
        raise HTTPException(status_code=422, detail="Escolha uma categoria ou uma palavra para acompanhar.")
    today = pl.today_br()
    starts = pl.first_of(data.first_due_date) if data.kind == "installment" and data.first_due_date else pl.first_of(today)
    row = {"user_id": user_id, "name": name, "kind": data.kind, "amount_cents": data.amount_cents,
           "due_day": data.first_due_date.day if data.kind == "installment" and data.first_due_date else data.due_day,
           "category_id": category_id, "match_keywords": keywords, "starts_on": starts.isoformat(),
           "ends_on": data.ends_on.isoformat() if data.ends_on else None,
           "installment_count": data.installment_count if data.kind == "installment" else None}
    created = supabase_client.table("bills").insert(row).execute().data[0]
    if data.kind == "installment":
        try:
            rows = _installment_rows(user_id, created["id"], data)
            supabase_client.table("bill_occurrences").insert(rows).execute()
        except Exception:
            supabase_client.table("bills").delete().eq("id", created["id"]).eq("user_id", user_id).execute()
            raise
    invalidate(user_id)
    return _definition(created)


class BillEdit(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    kind: Optional[str] = None
    amount_cents: Optional[int] = Field(default=None, ge=0)
    due_day: Optional[int] = Field(default=None, ge=1, le=31)
    category_id: Optional[UUID] = None
    keywords: Optional[list[str]] = None
    ends_on: Optional[date] = None
    active: Optional[bool] = None


def _own_bill(user_id: str, bill_id: UUID) -> dict:
    rows = (supabase_client.table("bills").select("*").eq("id", str(bill_id)).eq("user_id", user_id).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Conta não encontrada.")
    return rows[0]


@router.put("/bills/{bill_id}")
def edit_bill(bill_id: UUID, data: BillEdit, user_id: str = Depends(_user_id)):
    bill = _own_bill(user_id, bill_id)
    changes = data.model_dump(exclude_unset=True)
    if bill["kind"] == "card":
        raise HTTPException(status_code=422, detail="A fatura do cartão segue o cartão; ajuste as datas na aba Cartões.")
    update: dict = {}
    if "name" in changes:
        update["name"] = " ".join(changes["name"].split())
    for key in ("amount_cents", "due_day", "active"):
        if key in changes and changes[key] is not None:
            update[key] = changes[key]
    if changes.get("kind") and changes["kind"] != bill["kind"]:
        # Parcelada tem as parcelas já gravadas e gasto acompanhado não tem vencimento: não dá para virar outra coisa.
        if {changes["kind"], bill["kind"]} != {"fixed", "variable"}:
            raise HTTPException(status_code=422, detail="Só dá para trocar o tipo entre fixa e variável.")
        if changes["kind"] == "fixed" and not (update.get("amount_cents") or bill.get("amount_cents")):
            raise HTTPException(status_code=422, detail="Informe o valor da conta.")
        update["kind"] = changes["kind"]
    if "keywords" in changes:
        update["match_keywords"] = _clean_keywords(changes["keywords"] or [])
    if "category_id" in changes:
        update["category_id"] = _check_category(user_id, changes["category_id"])
    if "ends_on" in changes:
        update["ends_on"] = changes["ends_on"].isoformat() if changes["ends_on"] else None
    if not update:
        raise HTTPException(status_code=422, detail="Nenhuma alteração enviada.")
    update["updated_at"] = _now()
    saved = supabase_client.table("bills").update(update).eq("id", str(bill_id)).eq("user_id", user_id).execute().data[0]
    # Contas ainda em aberto, deste mês em diante, seguem o novo valor e o novo dia.
    if bill["kind"] in ("fixed", "variable", "installment") and ("amount_cents" in update or "due_day" in update):
        month = pl.first_of(pl.today_br()).isoformat()
        pending = (supabase_client.table("bill_occurrences").select("id,month")
                   .eq("bill_id", str(bill_id)).eq("user_id", user_id).eq("status", "pending")
                   .gte("month", month).execute().data or [])
        for row in pending:
            patch = {"updated_at": _now()}
            if "amount_cents" in update:
                patch["expected_cents"] = update["amount_cents"]
            if "due_day" in update and bill["kind"] in ("fixed", "variable"):
                patch["due_date"] = pl.clamp_day(pl.to_date(row["month"]), update["due_day"]).isoformat()
            (supabase_client.table("bill_occurrences").update(patch)
             .eq("id", row["id"]).eq("user_id", user_id).execute())
    invalidate(user_id)
    return _definition(saved)


@router.delete("/bills/{bill_id}")
def delete_bill(bill_id: UUID, user_id: str = Depends(_user_id)):
    bill = _own_bill(user_id, bill_id)
    if bill["kind"] == "card":
        raise HTTPException(status_code=422, detail="A fatura do cartão não pode ser excluída.")
    supabase_client.table("bills").delete().eq("id", str(bill_id)).eq("user_id", user_id).execute()
    invalidate(user_id)
    return {"deleted": str(bill_id)}


class PayInput(BaseModel):
    paid_cents: Optional[int] = Field(default=None, ge=0)
    paid_on: Optional[date] = None


def _own_occurrence(user_id: str, occurrence_id: UUID) -> dict:
    rows = (supabase_client.table("bill_occurrences").select("*").eq("id", str(occurrence_id))
            .eq("user_id", user_id).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Conta do mês não encontrada.")
    return rows[0]


def _update_occurrence(user_id: str, occurrence_id: UUID, patch: dict) -> dict:
    _own_occurrence(user_id, occurrence_id)
    patch["updated_at"] = _now()
    (supabase_client.table("bill_occurrences").update(patch)
     .eq("id", str(occurrence_id)).eq("user_id", user_id).execute())
    ctx = refresh(user_id)
    return _view(next(row for row in ctx["occurrences"] if row["id"] == str(occurrence_id)), ctx)


@router.post("/occurrences/{occurrence_id}/pay")
def mark_paid(occurrence_id: UUID, data: PayInput, user_id: str = Depends(_user_id)):
    row = _own_occurrence(user_id, occurrence_id)
    carried = refresh(user_id)["carry"].get(str(occurrence_id), {}).get("cents", 0)
    paid = data.paid_cents if data.paid_cents is not None else row["expected_cents"] + carried
    return _update_occurrence(user_id, occurrence_id, {
        "status": "paid", "paid_cents": paid, "paid_on": (data.paid_on or pl.today_br()).isoformat(),
        "paid_via": "manual"})


@router.post("/occurrences/{occurrence_id}/unpay")
def mark_unpaid(occurrence_id: UUID, user_id: str = Depends(_user_id)):
    return _update_occurrence(user_id, occurrence_id, {
        "status": "pending", "paid_cents": None, "paid_on": None, "paid_via": None})  # transaction_id fica: o mesmo lançamento não paga de novo


@router.post("/occurrences/{occurrence_id}/skip")
def skip(occurrence_id: UUID, user_id: str = Depends(_user_id)):
    return _update_occurrence(user_id, occurrence_id, {"status": "skipped"})


class AmountInput(BaseModel):
    expected_cents: int = Field(ge=0)


@router.put("/occurrences/{occurrence_id}")
def set_amount(occurrence_id: UUID, data: AmountInput, user_id: str = Depends(_user_id)):
    carried = refresh(user_id)["carry"].get(str(occurrence_id), {}).get("cents", 0)
    return _update_occurrence(user_id, occurrence_id, {"expected_cents": max(data.expected_cents - carried, 0)})
