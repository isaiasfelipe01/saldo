from datetime import date

from app import cardsbi

TODAY = date(2026, 12, 20)
CARD = {"id": "k", "name": "GOLD", "closing_day": 29, "due_day": 6, "limit_total_cents": 500000}


def tx(desc, cents, day, inst=None):
    return {"id": f"{desc}{day}", "description": desc, "amount_cents": cents, "date": day, "type": "expense",
            "nature": "credit_card_purchase", "category_id": None, "card_id": "k", "provision": False, "bill_month": None,
            "inst_number": 1 if inst else None, "inst_total": inst, "purchase_date": None, "excluded": False}


def streaming(*days):
    return [tx("NETFLIX.COM", 3000, d) for d in days]


def test_monthly_charge_with_same_value_is_a_subscription_and_next_charge_is_a_month_later():
    subs = cardsbi.detect_subscriptions(CARD, streaming(date(2026, 10, 2), date(2026, 11, 2), date(2026, 12, 2)), TODAY)

    assert len(subs) == 1 and subs[0]["amount_cents"] == 3000
    assert subs[0]["next_date"] == date(2027, 1, 2)


def test_one_off_purchases_installments_and_cancelled_services_are_not_subscriptions():
    once = [tx("MERCADO", 8630, date(2026, 12, 19))]
    parceled = [tx("NOTEBOOK", 9600, date(2026, 11, 12), inst=10), tx("NOTEBOOK", 9600, date(2026, 12, 12), inst=10)]
    cancelled = streaming(date(2026, 7, 2), date(2026, 8, 2))
    varying = [tx("RESTAURANTE", 5800, date(2026, 11, 8)), tx("RESTAURANTE", 9100, date(2026, 12, 8))]

    assert cardsbi.detect_subscriptions(CARD, once + parceled + cancelled + varying, TODAY) == []


def test_dismissed_subscription_is_left_out():
    rows = streaming(date(2026, 11, 2), date(2026, 12, 2))
    key = cardsbi.detect_subscriptions(CARD, rows, TODAY)[0]["key"]

    assert cardsbi.detect_subscriptions(CARD, rows, TODAY, {key}) == []


def test_subscription_still_to_charge_this_cycle_counts_as_certain_and_comes_off_the_estimate():
    subs = [{"key": "musica", "name": "Música", "amount_cents": 2190, "last_date": date(2026, 11, 22),
             "next_date": date(2026, 12, 22), "next_bill_month": "2027-01", "seen_months": {"2026-12"}}]
    entry = {"month": "2027-01", "posted_cents": 31240, "installments_cents": 0, "estimated_cents": 11380}

    figures = cardsbi.month_figures(entry, subs)

    assert figures == {"certain_cents": 31240 + 2190, "may_add_cents": 11380 - 2190, "subs_cents": 2190}
    later = cardsbi.month_figures({**entry, "month": "2027-02"}, subs)
    assert later["certain_cents"] == 31240 + 2190


def test_subscription_already_posted_in_the_month_is_not_counted_twice():
    subs = [{"key": "tv", "name": "TV", "amount_cents": 3000, "last_date": date(2026, 12, 2),
             "next_date": date(2027, 1, 2), "next_bill_month": "2027-01", "seen_months": {"2027-01"}}]
    entry = {"month": "2027-01", "posted_cents": 3000, "installments_cents": 0, "estimated_cents": 0}

    assert cardsbi.month_figures(entry, subs)["certain_cents"] == 3000
