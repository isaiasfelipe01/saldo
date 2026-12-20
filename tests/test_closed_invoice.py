from datetime import date

from app import bills

DUE = date(2026, 12, 10)


def row(status="pending", expected=35887, paid=None, via=None, locked=True):
    return {"status": status, "expected_cents": expected, "paid_cents": paid, "paid_via": via,
            "locked": locked, "due_date": "2026-12-10"}


def test_closed_invoice_is_recomputed_from_purchases_until_it_is_paid():
    patch = bills.closed_invoice_patch(row(expected=7559, locked=True), 51463, DUE, True)

    assert patch == {"expected_cents": 51463}


def test_purchase_after_an_early_payment_reopens_only_what_is_missing():
    paid = row(status="paid", expected=35887, paid=35887, via="auto")

    patch = bills.closed_invoice_patch(paid, 72387, DUE, True)

    assert patch == {"expected_cents": 72387, "status": "pending"}


def test_small_difference_keeps_the_invoice_paid():
    paid = row(status="paid", expected=35887, paid=35500, via="auto")

    assert bills.closed_invoice_patch(paid, 35887, DUE, True) == {}


def test_payment_confirmed_by_hand_keeps_its_status_but_the_sum_is_updated():
    manual = row(status="paid", expected=10000, paid=10000, via="manual")

    assert bills.closed_invoice_patch(manual, 50000, DUE, True) == {"expected_cents": 50000}


def test_card_dates_fixed_so_invoice_is_open_again_unlocks_it():
    assert bills.closed_invoice_patch(row(expected=100), 100, DUE, False) == {"locked": False}


def test_empty_sum_never_wipes_the_saved_value():
    assert bills.closed_invoice_patch(row(expected=5000), 0, DUE, True) == {}
