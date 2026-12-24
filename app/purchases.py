"""Compra no cartão cancelada (`/v2/purchases/{id}/cancellation`): marca a compra inteira a partir de qualquer parcela.

O banco nem sempre avisa: a Pluggy manda no máximo um estorno solto, sem dizer de que compra ele é, e as parcelas
continuam na lista. A marca fica nas linhas da compra (`cancelled_on`, `cancelled_mode`); o efeito nas faturas é
recalculado a cada leitura por `planner.invoice_purchases` e desaparece se a marca for tirada.
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app import planner as pl
from app.bills import _now, invalidate, refresh
from app.database import supabase_client
from app.mobile import _user_id

router = APIRouter(prefix="/v2", tags=["cartoes"])


class CancellationInput(BaseModel):
    """`settled`: as parcelas que faltam param de vir. `credit`: volta tudo de uma vez e elas continuam vindo."""
    mode: Literal["settled", "credit"] = pl.CANCEL_SETTLED
    on: Optional[date] = None


def _find(user_id: str, transaction_id: UUID) -> tuple[dict, list[dict], list[dict], date]:
    """(cartão, parcelas da compra, tudo do cartão, hoje) a partir de uma parcela."""
    ctx = refresh(user_id)
    tx = next((row for row in ctx["txs"] if row["id"] == str(transaction_id)), None)
    card = next((row for row in ctx["cards"] if tx and str(row["id"]) == tx["card_id"]), None)
    if not tx or not card:
        raise HTTPException(status_code=404, detail="Compra não encontrada entre as dos últimos meses.")
    if tx["nature"] != "credit_card_purchase":
        raise HTTPException(status_code=422, detail="Só compras no cartão podem ser marcadas como canceladas.")
    purchases = pl.card_purchases(str(card["id"]), ctx["txs"])
    return card, pl.same_purchase(tx, sorted(purchases, key=lambda row: not row.get("cancelled_on"))), purchases, ctx["today"]


def _view(card: dict, group: list[dict], purchases: list[dict], today: date) -> dict:
    """A compra e o que cada opção faz com as faturas, para a pessoa conferir antes de confirmar."""
    marked = next((tx for tx in group if tx.get("cancelled_on")), None)
    on = marked["cancelled_on"] if marked else today
    effects = {mode: pl.cancellation(card, group, purchases, today, on, mode) for mode in (pl.CANCEL_SETTLED, pl.CANCEL_CREDIT)}
    base = effects[pl.CANCEL_SETTLED]
    return {
        "name": pl.display_name(group[0]["description"]), "card_name": card.get("name") or "Cartão",
        "installments": group[0]["inst_total"], "total_cents": base["total_cents"],
        "billed_count": base["billed_count"], "billed_cents": base["billed_cents"],
        "left_count": base["count"] - base["billed_count"], "left_cents": base["total_cents"] - base["billed_cents"],
        "month": base["month"], "refund_cents": base["refund_cents"],
        "cancelled_on": marked["cancelled_on"].isoformat() if marked else None,
        "mode": (marked.get("cancelled_mode") or pl.CANCEL_SETTLED) if marked else None,
        "ids": [tx["id"] for tx in group] + base["refund_ids"],
    }


def _write(user_id: str, ids: list[str], body: dict) -> None:
    try:
        (supabase_client.table("transactions").update({**body, "updated_at": _now()})
         .eq("user_id", user_id).in_("id", ids).execute())
    except Exception as error:
        if "cancelled_" not in str(error):
            raise
        raise HTTPException(status_code=503, detail="Falta criar o campo de compra cancelada no banco de dados "
                                                    "(supabase_cancelled_purchase.sql).") from error
    invalidate(user_id)


@router.get("/purchases/{transaction_id}/cancellation")
def preview_cancellation(transaction_id: UUID, user_id: str = Depends(_user_id)):
    return _view(*_find(user_id, transaction_id))


@router.put("/purchases/{transaction_id}/cancellation")
def cancel_purchase(transaction_id: UUID, data: CancellationInput, user_id: str = Depends(_user_id)):
    """Marca todas as parcelas da compra (e o estorno, se o banco já mandou)."""
    card, group, purchases, today = _find(user_id, transaction_id)
    before = _view(card, group, purchases, today)
    on = data.on or pl.to_date(before["cancelled_on"]) or today
    if on > today:
        raise HTTPException(status_code=422, detail="A data do cancelamento não pode ser no futuro.")
    _write(user_id, before["ids"], {"cancelled_on": on.isoformat(), "cancelled_mode": data.mode})
    return _view(*_find(user_id, transaction_id))


@router.delete("/purchases/{transaction_id}/cancellation")
def undo_cancellation(transaction_id: UUID, user_id: str = Depends(_user_id)):
    view = _view(*_find(user_id, transaction_id))
    _write(user_id, view["ids"], {"cancelled_on": None, "cancelled_mode": None})
    return _view(*_find(user_id, transaction_id))
