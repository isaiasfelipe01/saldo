from datetime import date

from app import planner as pl

# GOLD: o banco informou fatura que vence 10/11 (fecha 3/11) e outra que vence 7/12 (fecha 30/11).
GOLD = {"id": "g", "closing_day": 4, "due_day": 10, "calendar": [
    {"due": date(2026, 11, 10), "closing": date(2026, 11, 3), "total_cents": 44789, "credit_cents": 0},
    {"due": date(2026, 12, 7), "closing": date(2026, 11, 30), "total_cents": 35887, "credit_cents": 886}]}
# Mercado Pago: o vencimento mudou, então não existe fatura de novembro: a de dezembro cobre de 11/10 a 2/12.
MP = {"id": "m", "calendar": [
    {"due": date(2026, 10, 16), "closing": date(2026, 10, 11), "total_cents": 89318, "credit_cents": 0},
    {"due": date(2026, 12, 7), "closing": date(2026, 12, 2), "total_cents": 48969, "credit_cents": 0}]}


def tx(day, **extra):
    return {"date": day, "bill_month": None, "inst_total": None, **extra}


def test_purchase_goes_to_the_invoice_whose_cycle_contains_its_date():
    assert pl.bill_month_of(tx(date(2026, 11, 16)), GOLD, "2026-12") == "2026-12"
    assert pl.bill_month_of(tx(date(2026, 12, 1)), GOLD, "2026-12") == "2027-01"  # depois do fechamento de 30/11
    assert pl.bill_month_of(tx(date(2026, 11, 3)), GOLD, "2026-12") == "2026-11"


def test_installment_follows_its_own_invoice_label_not_the_purchase_date():
    second = tx(date(2026, 11, 11), bill_month="2027-01", inst_total=4)

    assert pl.bill_month_of(second, GOLD, "2026-12") == "2027-01"


def test_closing_and_due_of_months_after_the_last_known_invoice_follow_the_bank_pattern():
    assert pl.due_date_of(GOLD, "2027-01") == date(2027, 1, 7)
    assert pl.closing_date(GOLD, "2027-01") == date(2026, 12, 31)  # 7 dias antes do vencimento, como nas últimas


def test_changed_due_date_leaves_a_month_without_invoice_and_a_longer_cycle():
    assert pl._skipped(MP) == {"2026-11"}
    assert pl.prev_closing(MP, "2026-12") == date(2026, 10, 11)
    assert pl.bill_month_of(tx(date(2026, 11, 15)), MP, "2026-12") == "2026-12"
    assert pl.bill_month_of(tx(date(2026, 12, 3)), MP, "2026-12") == "2027-01"


def test_card_without_bank_invoices_keeps_using_the_registered_days():
    plain = {"closing_day": 29, "due_day": 10}

    assert pl.due_shift(plain) == 1
    assert pl.closing_date(plain, "2027-01") == date(2026, 12, 29)
