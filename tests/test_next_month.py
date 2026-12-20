from datetime import date

from app import bills as bl
from app import planner as pl

TODAY = date(2026, 12, 20)


def occurrence(bill_id, due, cents, status="pending", number=None):
    due_date = date.fromisoformat(due)
    return {"id": f"o-{bill_id}", "bill_id": bill_id, "due_date": due_date, "month": due_date.replace(day=1),
            "expected_cents": cents, "status": status, "paid_cents": None, "installment_number": number}


def ctx(bills, occurrences):
    return {"today": TODAY, "bills": bills, "cards": [], "occurrences": occurrences, "txs": [], "carry": {}}


def test_next_month_separates_what_is_certain_from_what_is_an_average():
    bills = [{"id": "a", "name": "Aluguel", "kind": "fixed", "active": True},
             {"id": "b", "name": "Energia", "kind": "variable", "active": True},
             {"id": "c", "name": "Moto", "kind": "installment", "active": True, "installment_count": 10}]
    rows = [occurrence("a", "2027-01-05", 100000), occurrence("b", "2027-01-12", 18000),
            occurrence("c", "2027-01-20", 59200, number=4), occurrence("a", "2026-12-05", 100000)]
    plan = bl.next_month_plan(ctx(bills, rows), [])

    assert plan["month"] == "2027-01"
    assert plan["certain_cents"] == 100000 + 59200 and plan["estimated_cents"] == 18000
    assert plan["total_cents"] == 177200
    bills_group = next(group for group in plan["groups"] if group["id"] == "bills")
    assert [item["label"] for item in bills_group["items"]] == ["Aluguel", "Energia", "Moto"]  # por vencimento
    assert bills_group["items"][2]["note"] == "parcela 4/10"


def test_skipped_and_inactive_bills_stay_out_of_next_month():
    bills = [{"id": "a", "name": "Aluguel", "kind": "fixed", "active": True},
             {"id": "b", "name": "Antiga", "kind": "fixed", "active": False}]
    rows = [occurrence("a", "2027-01-05", 100000, status="skipped"), occurrence("b", "2027-01-05", 5000)]

    assert bl.next_month_plan(ctx(bills, rows), [])["total_cents"] == 0


def test_a_dismissed_suggestion_is_not_offered_again(monkeypatch):
    shown = [{"name": "Mercado", "keywords": ["mercado"], "kind": "variable"}]
    monkeypatch.setattr(bl.pl, "suggest_bills", lambda txs, covered, today: [s for s in shown if not any(
        s["keywords"][0] in pl.keywords_of(b) for b in covered)])
    monkeypatch.setattr(bl, "_select", lambda table, user, *a, **k: [{"key": "mercado"}])

    assert bl._suggest("u", ctx([], [])) == []
    monkeypatch.setattr(bl, "_select", lambda table, user, *a, **k: [])
    assert [s["key"] for s in bl._suggest("u", ctx([], []))] == ["mercado"]
