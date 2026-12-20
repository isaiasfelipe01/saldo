from datetime import date

from app import cash

TODAY = date(2026, 12, 20)


def occ(bill_id, due, cents, status="pending", number=None):
    due_date = date.fromisoformat(due)
    return {"id": f"o-{bill_id}-{due}", "bill_id": bill_id, "due_date": due_date, "month": due_date.replace(day=1),
            "expected_cents": cents, "status": status, "paid_cents": None, "installment_number": number}


def ctx(bills, occurrences, cards=None):
    return {"today": TODAY, "bills": bills, "cards": cards or [], "occurrences": occurrences, "txs": [], "carry": {}}


BILLS = [{"id": "a", "name": "Plano", "kind": "fixed", "active": True},
         {"id": "b", "name": "Energisa", "kind": "variable", "active": True},
         {"id": "c", "name": "Moto", "kind": "installment", "active": True, "installment_count": 10}]
SALARY = [{"date": date(2027, 1, 5), "name": "Salário", "amount_cents": 320000}]


def test_running_balance_follows_bills_and_salary_in_date_order():
    rows = [occ("a", "2026-12-25", 2990), occ("b", "2026-12-23", 18700), occ("c", "2026-12-31", 59200, number=4)]
    result = cash.cash_projection(ctx(BILLS, rows), 231840, SALARY, 30)

    labels = [e["label"] for e in result["events"]]
    assert labels == ["Energisa", "Plano", "Moto", "Salário"]
    assert [e["balance_after_cents"] for e in result["events"]] == [213140, 210150, 150950, 470950]
    assert result["lowest"] == {"date": "2026-12-31", "cents": 150950}
    assert result["end_balance_cents"] == 470950
    assert result["events"][0]["certain"] is False and result["events"][1]["certain"] is True


def test_free_money_until_salary_is_what_is_left_after_bills_before_it():
    rows = [occ("a", "2026-12-25", 2990), occ("c", "2026-12-31", 59200, number=4), occ("a", "2027-01-10", 2990)]
    free = cash.cash_projection(ctx(BILLS, rows), 231840, SALARY, 30)["free_until_income"]

    assert free["date"] == "2027-01-05" and free["days"] == 16
    assert free["committed_cents"] == 2990 + 59200 and free["free_cents"] == 231840 - 62190
    assert free["per_day_cents"] == free["free_cents"] // 16


def test_overdue_bills_leave_today_and_paid_or_skipped_stay_out():
    rows = [occ("a", "2026-12-10", 2990, status="overdue"), occ("b", "2026-12-24", 100, status="paid"),
            occ("c", "2026-12-27", 100, status="skipped")]
    events = cash.cash_projection(ctx(BILLS, rows), 10000, [], 30)["events"]

    assert [(e["label"], e["date"]) for e in events] == [("Plano", "2026-12-20")]


def test_no_salary_means_no_free_until_income():
    result = cash.cash_projection(ctx(BILLS, [occ("a", "2026-12-25", 2990)]), 10000, [], 30)

    assert result["free_until_income"] is None


def test_card_invoice_takes_only_the_certain_part_and_reports_what_may_still_come(monkeypatch):
    monkeypatch.setattr(cash, "_card_view", lambda card, c, months=4: {"name": "GOLD", "months": [
        {"month": "2027-01", "due_date": "2027-01-06", "status": None, "posted_cents": 31240,
         "installments_cents": 3180, "estimated_cents": 11380}]})
    result = cash.cash_projection(ctx([], [], cards=[{"id": "k"}]), 100000, [], 30)

    event = result["events"][0]
    assert event["amount_cents"] == -34420 and event["may_add_cents"] == 11380
    assert result["end_balance_cents"] == 100000 - 34420 and result["may_add_cents"] == 11380


def test_upcoming_incomes_come_from_the_expected_incomes_registered_in_settings(monkeypatch):
    registered = [{"id": "i1", "name": "Salário", "amount_cents": 320000, "recurrence": "monthly", "day": 5,
                   "month": "2026-12-01", "ends_on": None, "active": True}]
    monkeypatch.setattr(cash, "_select", lambda table, user, *a, **k: registered)
    monkeypatch.setattr(cash, "_rows", lambda table, user: [])

    found = cash.upcoming_incomes("u", ctx([], []), 30)

    assert [(i["date"], i["name"], i["amount_cents"]) for i in found] == [(date(2027, 1, 5), "Salário", 320000)]
