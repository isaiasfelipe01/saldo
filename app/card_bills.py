"""Faturas que o banco informa (Pluggy `/bills`): vencimento e fechamento reais de cada fatura.

Os dias de fechamento e vencimento mudam (o banco antecipa, o cliente troca a data), então uma fatura se
assina pelas datas que o banco deu, não por um "dia fixo" do cartão.
"""

from __future__ import annotations

from datetime import date, datetime

from app.database import supabase_client


def _day(value) -> date | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date() if value else None
    except ValueError:
        return None


def _cents(value) -> int:
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return 0


def bill_rows(user_id: str, card_id: str, bills: list[dict]) -> list[dict]:
    rows = []
    for bill in bills:
        due = _day(bill.get("dueDate"))
        if not due or not bill.get("id"):
            continue
        closing = _day(bill.get("billClosingDate"))
        credit = sum(float(p.get("amount") or 0) for p in bill.get("payments") or [] if p.get("valueType") == "OTHER_PAYMENT")
        rows.append({"user_id": user_id, "credit_card_id": card_id, "pluggy_bill_id": str(bill["id"]),
                     "due_date": due.isoformat(),
                     "closing_date": closing.isoformat() if closing else None,
                     "total_cents": _cents(bill.get("totalAmount")), "credit_cents": _cents(credit)})
    return rows


def sync_card_bills(client, user_id: str) -> int:
    """Baixa as faturas de cada cartão e grava (uma falha num cartão não impede os outros)."""
    cards = (supabase_client.table("credit_cards").select("id,pluggy_account_id").eq("user_id", user_id).execute().data or [])
    saved = 0
    for card in cards:
        if not card.get("pluggy_account_id"):
            continue
        try:
            page = client._request("GET", "/bills", params={"accountId": card["pluggy_account_id"], "pageSize": 50})
            rows = bill_rows(user_id, str(card["id"]), page.get("results") or [])
            if rows:
                supabase_client.table("card_bills").upsert(rows, on_conflict="user_id,pluggy_bill_id").execute()
                saved += len(rows)
                latest = max((r for r in rows if r["closing_date"]), key=lambda r: r["due_date"], default=None)
                if latest:  # o banco manda os dias de verdade: a tela de datas do cartão passa a mostrá-los
                    supabase_client.table("credit_cards").update({
                        "due_day": int(latest["due_date"][8:10]), "closing_day": int(latest["closing_date"][8:10])
                    }).eq("id", card["id"]).eq("user_id", user_id).execute()
        except Exception:
            continue
    return saved


def load_calendars(user_id: str) -> dict[str, list[dict]]:
    """{id do cartão: faturas conhecidas, da mais antiga à mais nova}, só as com fechamento informado."""
    rows = (supabase_client.table("card_bills").select("*").eq("user_id", user_id)
            .order("due_date").limit(1000).execute().data or [])
    out: dict[str, list[dict]] = {}
    for row in rows:
        if not row.get("closing_date"):
            continue
        out.setdefault(str(row["credit_card_id"]), []).append({
            "due": date.fromisoformat(row["due_date"]), "closing": date.fromisoformat(row["closing_date"]),
            "total_cents": int(row.get("total_cents") or 0), "credit_cents": int(row.get("credit_cents") or 0)})
    return out
