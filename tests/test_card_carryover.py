"""Fatura de cartão ignorada: o valor segue devido e aparece somado na fatura seguinte."""

from datetime import date

from app import bills as bl
from app import planner as pl

TODAY = date(2026, 11, 29)
BILLS = [{"id": "mp", "name": "Mercado Pago", "kind": "card", "active": True, "credit_card_id": "card-1"}]


def occurrence(id, due, expected, status="pending", **extra):
    due_date = date.fromisoformat(due)
    return {"id": id, "bill_id": "mp", "due_date": due_date, "month": due_date.replace(day=1),
            "expected_cents": expected, "status": status, "paid_cents": None, **extra}


def context(rows):
    return {"today": TODAY, "bills": BILLS, "cards": [], "occurrences": rows, "txs": [],
            "carry": pl.card_carryover(rows, BILLS)}


def test_the_next_invoice_shows_the_skipped_amount_added_and_says_where_it_came_from():
    rows = [occurrence("nov", "2026-11-16", 48969, "skipped"), occurrence("dez", "2026-12-16", 4559)]
    ctx = context(rows)
    december = bl._view(rows[1], ctx)

    assert december["expected_cents"] == 53528
    assert december["remaining_cents"] == 53528
    assert december["included_cents"] == 48969 and december["included_from"] == ["2026-11"]
    assert december["status"] == "pending"


def test_the_skipped_invoice_itself_stays_out_of_the_totals():
    rows = [occurrence("nov", "2026-11-16", 48969, "skipped"), occurrence("dez", "2026-12-16", 4559)]
    november = bl._view(rows[0], context(rows))

    assert november["status"] == "skipped" and november["remaining_cents"] == 0
    assert november["included_cents"] == 0


def test_a_part_payment_comes_off_the_total_including_the_carried_amount():
    rows = [occurrence("nov", "2026-11-16", 48969, "skipped"), occurrence("dez", "2026-12-16", 4559, paid_cents=20000)]
    december = bl._view(rows[1], context(rows))

    assert december["partial"] is True
    assert december["remaining_cents"] == 53528 - 20000


def test_a_paid_invoice_has_nothing_left_even_though_it_carried_something():
    rows = [occurrence("nov", "2026-11-16", 48969, "skipped"),
            occurrence("dez", "2026-12-16", 4559, "paid", paid_cents=53528)]
    december = bl._view(rows[1], context(rows))

    assert december["remaining_cents"] == 0 and december["included_cents"] == 48969


def test_undoing_the_skip_takes_the_carried_amount_away():
    rows = [occurrence("nov", "2026-11-16", 48969, "pending"), occurrence("dez", "2026-12-16", 4559)]
    ctx = context(rows)
    november, december = bl._view(rows[0], ctx), bl._view(rows[1], ctx)

    assert december["expected_cents"] == 4559 and december["included_cents"] == 0
    assert november["status"] == "overdue" and november["remaining_cents"] == 48969


def test_a_context_without_carry_information_keeps_the_stored_amounts():
    rows = [occurrence("dez", "2026-12-16", 4559)]
    ctx = {"today": TODAY, "bills": BILLS, "cards": [], "occurrences": rows, "txs": []}

    assert bl._view(rows[0], ctx)["expected_cents"] == 4559
