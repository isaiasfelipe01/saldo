"""Compra parcelada cancelada: a marca em uma parcela vale para todas e a compra termina custando zero."""

import copy
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import bills, planner as pl, purchases
from app.cardsbi import card_overview

TODAY = date(2026, 12, 24)
CARD = {"id": "gold", "name": "ROXO", "financial_account_id": "acc", "due_day": 7, "closing_day": 30, "limit_total_cents": 500000,
        "limit_available_cents": 120000, "current_bill_cents": 380000,
        "calendar": [{"due": date(2026, 11, 10), "closing": date(2026, 11, 3), "total_cents": 40000, "credit_cents": 0},
                     {"due": date(2026, 12, 7), "closing": date(2026, 11, 30), "total_cents": 30000, "credit_cents": 0}]}


def uid(n):
    return f"00000000-0000-0000-0000-{n:012d}"


def row(n, text, cents, day, number=None, total=None, label=None, kind="expense", bought="2026-11-11", **extra):
    ccm = {"installmentNumber": number, "totalInstallments": total, "billForecastDate": label, "purchaseDate": bought} if number else {}
    return {"id": uid(n), "user_id": "me", "description": text, "amount_cents": cents, "transaction_date": day, "transaction_type": kind,
            "transaction_nature": "credit_card_purchase" if kind == "expense" else "credit_card_refund", "credit_card_id": "gold",
            "category_id": None, "is_provision": False, "excluded_from_income_expense": False, "ccm": ccm, **extra}


# Quatro parcelas de R$ 112,42 (a última um centavo menor); a primeira já foi paga na fatura de dezembro.
# O banco escreve a primeira de outro jeito e dá a todas a data da compra.
ROWS = [
    row(1, "cp parc loja modelo", 12050, "2026-11-11", 1, 4, "2026-12"),
    row(2, "CP PARC LOJA MODELO", 12050, "2026-11-11", 2, 4, "2027-01"),
    row(3, "CP PARC LOJA MODELO", 12050, "2026-11-11", 3, 4, "2027-02"),
    row(4, "CP PARC LOJA MODELO", 12049, "2026-11-11", 4, 4, "2027-03"),
    row(5, "Padaria", 20000, "2026-12-10"),
    row(6, "CP PARC OUTRA LOJA", 12050, "2026-11-11", 2, 4, "2027-01"),
]


def rows(mark=None, mode=None, *more):
    out = copy.deepcopy(ROWS[:5]) + list(more)
    for item in out:
        if mark and item["id"] == uid(mark):
            item.update(cancelled_on="2026-12-24", cancelled_mode=mode)
    return out


def invoices(source):
    txs = [pl.prep_tx(item) for item in source]
    buys = pl.invoice_purchases(CARD, txs, TODAY)
    plans = pl.installment_plans(CARD, buys, TODAY)
    months = pl.card_months(CARD, buys, plans, TODAY, count=6)
    return {m["month"]: m["posted_cents"] + m["installments_cents"] for m in months}


def test_without_a_mark_nothing_changes():
    assert invoices(rows()) == {"2026-11": 0, "2026-12": 12050, "2027-01": 32050, "2027-02": 12050, "2027-03": 12049, "2027-04": 0}


@pytest.mark.parametrize("marked", [1, 2, 4])
def test_marking_any_parcel_cancels_the_whole_purchase(marked):
    # As que faltam saem e a que já foi cobrada volta como crédito na fatura aberta.
    assert invoices(rows(marked, "settled")) == {"2026-11": 0, "2026-12": 12050, "2027-01": 20000 - 12050, "2027-02": 0,
                                                 "2027-03": 0, "2027-04": 0}


def test_full_credit_goes_to_the_open_invoice_and_the_rest_to_the_next_ones():
    # 312,42 da fatura de janeiro menos 449,67: zera janeiro, e os 137,25 que sobram cobrem fevereiro e parte de março.
    after = invoices(rows(2, "credit"))
    assert after == {"2026-11": 0, "2026-12": 12050, "2027-01": 0, "2027-02": 0, "2027-03": 7950, "2027-04": 0}


def test_both_ways_cost_the_same_in_the_end():
    plain, settled, credit = (sum(invoices(rows(*args)).values()) for args in ((), (2, "settled"), (2, "credit")))
    assert settled == credit == plain - 48199


def test_the_refund_sent_by_the_bank_is_not_counted_twice():
    refund = row(9, "LOJA MODELO ESTORNO", 48199, "2026-12-26", kind="income")
    assert invoices(rows(2, "settled", refund)) == invoices(rows(2, "settled"))
    assert invoices(rows(2, "credit", refund)) == invoices(rows(2, "credit"))


def test_unrelated_refund_still_counts():
    refund = row(9, "Padaria", 5000, "2026-12-20", kind="income")
    assert invoices(rows(2, "settled", refund))["2027-01"] == 20000 - 12050 - 5000


def test_a_different_purchase_with_the_same_value_is_left_alone():
    txs = [pl.prep_tx(item) for item in ROWS]
    assert [tx["id"] for tx in pl.same_purchase(txs[1], txs)] == [uid(1), uid(2), uid(3), uid(4)]


def test_cancelled_purchase_is_not_spending():
    marked = pl.prep_tx({**ROWS[1], "cancelled_on": "2026-12-24", "cancelled_mode": "settled"})
    assert pl.spend_value(marked) == 0 and pl.spend_value(pl.prep_tx(ROWS[1])) == 12050


def test_parcel_with_its_own_date_follows_the_date_when_the_bank_skips_an_invoice():
    # Sem fatura em novembro: a parcela 1, de 18/10, caiu na de dezembro, e a 2, de 06/12, cai na de janeiro.
    card = {"id": "gold", "calendar": [{"due": date(2026, 10, 16), "closing": date(2026, 10, 11), "total_cents": 1, "credit_cents": 0},
                                       {"due": date(2026, 12, 7), "closing": date(2026, 12, 2), "total_cents": 1, "credit_cents": 0}]}
    parcels = [row(1, "LOJA*LOJAS", 3215, "2026-10-18", 1, 10, "2026-11", bought="2026-10-18T15:00:00.000Z"),
               row(2, "LOJA*LOJ", 3210, "2026-12-06", 2, 10, "2026-12", bought="2026-10-18T15:00:00.000Z"),
               row(3, "LOJA*LOJ", 3210, "2027-01-06", 3, 10, "2027-01", bought="2026-10-18T15:00:00.000Z")]
    txs = [pl.prep_tx(item) for item in parcels]
    assert [pl.bill_month_of(tx, card, "2026-12") for tx in txs] == ["2026-12", "2027-01", "2027-02"]
    effect = pl.cancellation(card, pl.same_purchase(txs[2], txs), txs, TODAY, TODAY, "settled")
    assert (effect["billed_count"], effect["billed_cents"], effect["total_cents"]) == (1, 3215, 3215 + 9 * 3210)


# --------------------------------------------------------------------------- rotas

class Table:
    def __init__(self, store):
        self.store, self.body, self.tests = store, None, []

    def update(self, body):
        self.body = body
        return self

    def eq(self, key, value):
        self.tests.append(lambda item: str(item.get(key)) == str(value))
        return self

    def in_(self, key, values):
        self.tests.append(lambda item: str(item.get(key)) in values)
        return self

    def execute(self):
        if self.store["error"]:
            raise RuntimeError(self.store["error"])
        for item in self.store["rows"]:
            if all(test(item) for test in self.tests):
                item.update(self.body)


@pytest.fixture
def store(monkeypatch):
    data = {"rows": copy.deepcopy(ROWS) + [{**row(8, "Pix", 100, "2026-12-01"), "credit_card_id": None, "transaction_nature": "transfer"}],
            "error": None}

    def refresh(user_id, force=False):
        txs = [pl.prep_tx(item) for item in data["rows"]]
        return {"today": TODAY, "cards": [copy.deepcopy(CARD)], "txs": txs, "bills": [], "occurrences": [], "carry": {}}

    db = type("Db", (), {"table": lambda self, name: Table(data)})()
    monkeypatch.setattr(purchases, "refresh", refresh)
    monkeypatch.setattr(purchases, "supabase_client", db)
    monkeypatch.setattr(bills, "supabase_client", db)
    data["refresh"] = refresh
    return data


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(purchases.router)
    app.dependency_overrides[purchases._user_id] = lambda: "me"
    return TestClient(app)


def test_preview_then_cancel_then_undo(client, store):
    path = f"/v2/purchases/{uid(3)}/cancellation"
    seen = client.get(path).json()
    assert (seen["installments"], seen["total_cents"], seen["billed_count"], seen["billed_cents"], seen["left_count"],
            seen["left_cents"], seen["month"], seen["cancelled_on"]) == (4, 48199, 1, 12050, 3, 36149, "2027-01", None)
    assert not any(item.get("cancelled_on") for item in store["rows"])  # olhar não grava nada

    done = client.put(path, json={"mode": "settled"}).json()
    assert done["cancelled_on"] == "2026-12-24" and done["mode"] == "settled"
    assert [item["id"] for item in store["rows"] if item.get("cancelled_on")] == [uid(1), uid(2), uid(3), uid(4)]

    assert client.delete(path).json()["cancelled_on"] is None
    assert not any(item.get("cancelled_on") for item in store["rows"])


def test_refuses_what_is_not_a_card_purchase_and_future_dates(client):
    assert client.put(f"/v2/purchases/{uid(8)}/cancellation", json={}).status_code == 404
    assert client.put(f"/v2/purchases/{uid(99)}/cancellation", json={}).status_code == 404
    assert client.put(f"/v2/purchases/{uid(2)}/cancellation", json={"on": "2026-12-25"}).status_code == 422
    assert client.put(f"/v2/purchases/{uid(2)}/cancellation", json={"mode": "outro"}).status_code == 422


def test_says_when_the_database_has_no_column_yet(client, store):
    store["error"] = "42703: column cancelled_on does not exist"
    answer = client.put(f"/v2/purchases/{uid(2)}/cancellation", json={})
    assert answer.status_code == 503 and "supabase_cancelled_purchase.sql" in answer.json()["detail"]


def test_new_parcels_and_the_late_refund_receive_the_mark(store):
    store["rows"].append(row(9, "LOJA MODELO ESTORNO", 48199, "2026-12-24", kind="income"))
    store["rows"][0].update(cancelled_on="2026-12-24", cancelled_mode="settled")
    ctx = store["refresh"]("me")
    bills._spread_cancellations("me", ctx["cards"], ctx["txs"], TODAY)
    assert {item["id"] for item in store["rows"] if item.get("cancelled_on")} == {uid(n) for n in (1, 2, 3, 4, 9)}


def test_cards_screen_shows_the_cancelled_parcel_and_the_credit(store):
    store["rows"][1].update(cancelled_on="2026-12-24", cancelled_mode="settled")
    card = card_overview(store["refresh"]("me"))["cards"][0]
    seen = {buy["note"]: (buy["amount_cents"], buy["original_cents"], buy["cancelled"], buy["credit"]) for buy in card["purchases"]}
    assert seen["Parcela 2/4, cancelada"] == (0, 12050, True, False)
    assert seen["Crédito da compra cancelada"] == (-12050, 12050, True, True)
    assert seen["Parcela 2/4"] == (12050, 12050, False, False)  # a outra loja continua
    assert card["certain_cents"] == 20000  # 200,00 da padaria + 112,42 da outra loja − 112,42 de crédito
    assert all(buy["id"] in {item["id"] for item in store["rows"]} for buy in card["purchases"])
