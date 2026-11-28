"""Fluxo de caixa: ciclo a pagar, gasto por dia, entradas previstas e saldo previsto por mês."""

from datetime import date

from app import flow as fl
from app import planner as pl
from app import rules

TODAY = date(2026, 11, 28)


def view(id, name, due, expected, status="pending", kind="fixed", **extra):
    due_date = date.fromisoformat(due)
    base = {"id": id, "name": name, "kind": kind, "due_date": due, "month": due[:7],
            "days_until": (due_date - TODAY).days, "expected_cents": expected,
            "paid_cents": expected if status == "paid" else None, "paid_on": None, "status": status,
            "remaining_cents": 0 if status in ("paid", "skipped") else expected,
            "installment_number": None, "installment_count": None}
    return {**base, **extra}


def tx(id, description, amount, day, nature="expense", type="expense", **extra):
    base = {"id": id, "description": description, "amount_cents": amount, "date": date.fromisoformat(day),
            "type": type, "nature": nature, "category_id": None, "account_id": None, "card_id": None,
            "excluded": False, "provision": False, "bill_month": None, "inst_number": None, "inst_total": None}
    return {**base, **extra}


def income(id, name, amount, day, recurrence="monthly", month="2026-11-01", **extra):
    return {"id": id, "name": name, "amount_cents": amount, "day": day, "recurrence": recurrence,
            "month": month, "ends_on": None, "active": True, **extra}


# --------------------------------------------------------------------------- ciclo a pagar

def test_cycle_moves_to_next_month_when_the_current_one_is_paid():
    views = [view("a", "Luz", "2026-11-10", 8000, "paid"), view("b", "Aluguel", "2026-12-05", 100000),
             view("c", "Claro", "2026-12-10", 7999, kind="variable"), view("d", "Gás", "2027-01-05", 5000)]
    cycle = fl.payment_cycle(views, TODAY, window_days=5)

    assert cycle["month"] == "2026-12"
    assert [v["id"] for v in cycle["items"]] == ["b", "c"]
    assert cycle["total_cents"] == 107999 and cycle["count"] == 2
    assert (cycle["first_due"], cycle["last_due"]) == ("2026-12-05", "2026-12-10")


def test_cycle_keeps_the_current_month_and_overdue_until_they_are_paid():
    views = [view("old", "Escola", "2026-10-20", 30000), view("now", "Internet", "2026-11-30", 9000),
             view("next", "Aluguel", "2026-12-20", 100000)]
    cycle = fl.payment_cycle(views, TODAY, window_days=5)

    assert [v["id"] for v in cycle["items"]] == ["old", "now"]
    assert cycle["total_cents"] == 39000


def test_cycle_also_takes_next_months_bills_that_are_due_within_the_window():
    views = [view("now", "Internet", "2026-11-30", 9000), view("soon", "Aluguel", "2026-12-01", 100000),
             view("far", "Gás", "2026-12-20", 5000)]
    cycle = fl.payment_cycle(views, TODAY, window_days=5)

    assert [v["id"] for v in cycle["items"]] == ["now", "soon"]


def test_cycle_is_empty_when_nothing_is_open():
    cycle = fl.payment_cycle([view("a", "Luz", "2026-11-10", 8000, "paid")], TODAY, 5)

    assert cycle["count"] == 0 and cycle["total_cents"] == 0 and cycle["month"] is None and cycle["last_due"] is None


def test_due_soon_lists_overdue_and_upcoming_and_names_the_next_one():
    views = [view("late", "Escola", "2026-11-20", 30000, "overdue"), view("soon", "Internet", "2026-12-01", 9000),
             view("later", "Aluguel", "2026-12-08", 100000), view("paid", "Luz", "2026-11-29", 5000, "paid")]
    soon = fl.due_soon(views, days=5)

    assert [v["id"] for v in soon["items"]] == ["late", "soon"]
    assert soon["total_cents"] == 39000
    assert soon["next"]["id"] == "later"


# --------------------------------------------------------------------------- gasto por dia

def test_spend_is_cumulative_and_finds_the_day_the_month_overtook_the_previous_one():
    txs = [tx("o1", "Mercado", 10000, "2026-10-02"), tx("o2", "Padaria", 5000, "2026-10-20"),
           tx("n1", "Mercado", 6000, "2026-11-02"),
           tx("n2", "Loja", 30000, "2026-11-04", nature="credit_card_purchase", card_id="c1"),
           tx("n3", "Lanche", 1000, "2026-11-05")]
    result = fl.spend_compare(txs, date(2026, 11, 6), set())

    assert result["current"] == [0, 6000, 6000, 36000, 37000, 37000]
    assert result["previous"] == [0, 10000, 10000, 10000, 10000, 10000]
    assert result["crossing"] == {"day": 4, "spent_cents": 30000, "card_cents": 30000}
    assert result["current_cents"] == 37000 and result["previous_cents"] == 10000


def test_there_is_no_crossing_when_the_month_is_below_the_previous_one():
    txs = [tx("o1", "Mercado", 10000, "2026-10-02"), tx("n1", "Mercado", 6000, "2026-11-02")]

    assert fl.spend_compare(txs, date(2026, 11, 5), set())["crossing"] is None


def test_spend_leaves_out_bill_payments_and_non_consumption_categories():
    txs = [tx("1", "Pix enviado - Energisa", 17000, "2026-11-03"),
           tx("2", "Pagamento fatura", 90000, "2026-11-03", nature="card_bill_payment"),
           tx("3", "Mercado", 4000, "2026-11-03"),
           tx("4", "Reserva", 50000, "2026-11-03", category_id="inv"),
           tx("5", "Taxa do prédio", 24000, "2026-11-03", category_id="cond"),
           tx("6", "Pix para a obra", 200000, "2026-11-03", category_id="moradia"),
           tx("7", "Cinema", 3000, "2026-11-03", category_id="lazer")]
    bills = [{"id": "b1", "kind": "variable", "name": "Energia", "match_keywords": ["energisa"], "active": True,
              "category_id": None},
             {"id": "b2", "kind": "fixed", "name": "Condomínio", "match_keywords": [], "active": True, "category_id": "cond"}]
    categories = [{"id": "inv", "name": "Investimentos"}, {"id": "cond", "name": "Outros / Condomínio"},
                  {"id": "moradia", "name": "Moradia"}, {"id": "lazer", "name": "Lazer"}]
    skip = fl.bill_payment_ids([], bills, txs)
    skipped_categories = fl.daily_skip_categories(categories, bills)

    assert skip == {"1"}
    assert skipped_categories == {"inv", "cond", "moradia"}
    assert fl.spend_compare(txs, date(2026, 11, 3), skip, skipped_categories)["current_cents"] == 7000


def test_bills_paid_with_a_linked_transaction_are_skipped_by_id():
    occurrences = [{"transaction_id": "abc"}, {"transaction_id": None}]

    assert fl.bill_payment_ids(occurrences, [], []) == {"abc"}


# --------------------------------------------------------------------------- entradas

def test_monthly_income_repeats_every_month_and_once_only_in_its_month():
    salary = income("s", "Salário", 500000, 5)
    bonus = income("b", "13º", 200000, 20, recurrence="once", month="2026-12-01")

    assert fl.income_date(salary, date(2026, 11, 1)) == date(2026, 11, 5)
    assert fl.income_date(salary, date(2027, 2, 1)) == date(2027, 2, 5)
    assert fl.income_date(salary, date(2026, 10, 1)) is None
    assert fl.income_date(bonus, date(2026, 12, 1)) == date(2026, 12, 20)
    assert fl.income_date(bonus, date(2027, 1, 1)) is None
    assert fl.income_date({**salary, "ends_on": "2026-12-31"}, date(2027, 1, 1)) is None


def test_only_real_money_in_counts_as_an_entry():
    names = {"inv": "Investimentos", "sal": "Salário", "x": "Transferência Entre Contas"}

    assert fl.is_income_entry(tx("1", "Pix recebido", 1000, "2026-11-02", type="income", nature="transfer"), names)
    assert fl.is_income_entry(tx("2", "Salário", 1000, "2026-11-02", type="income", category_id="sal"), names)
    assert not fl.is_income_entry(tx("3", "Dinheiro reservado", 1000, "2026-11-02", type="income", category_id="inv"), names)
    assert not fl.is_income_entry(tx("4", "Meu Pix", 1000, "2026-11-02", type="income", category_id="x"), names)
    assert not fl.is_income_entry(tx("5", "Rendimentos", 10, "2026-11-02", type="income", nature="investment_transfer"), names)
    assert not fl.is_income_entry(tx("6", "Estorno", 10, "2026-11-02", type="income", nature="credit_card_refund"), names)
    assert not fl.is_income_entry(tx("7", "Saída", 1000, "2026-11-02"), names)


def test_expected_income_is_matched_by_amount_and_date_and_each_payment_counts_once():
    slots = [{"income": income("s", "Salário", 500000, 5), "date": date(2026, 11, 5)}]
    received = [tx("far", "Pix", 500000, "2026-11-20", type="income"),
                tx("near", "Salário", 502000, "2026-11-06", type="income"),
                tx("other", "Pix", 1000, "2026-11-05", type="income")]
    matched = fl.match_incomes(slots, received)

    assert matched[0]["id"] == "near"


def test_month_incomes_show_received_late_and_expected_entries():
    incomes = [income("s", "Salário", 500000, 5), income("f", "Freela", 80000, 29), income("a", "Aluguel", 120000, 10)]
    txs = [tx("pay", "Pix recebido - Empresa", 500000, "2026-11-05", type="income", nature="transfer")]
    rows, expected = fl.month_incomes(date(2026, 11, 1), TODAY, incomes, txs, {})
    by_name = {row["name"]: row for row in rows}

    assert by_name["Salário"]["status"] == "received" and by_name["Salário"]["cents"] == 500000
    assert by_name["Aluguel"]["status"] == "late"
    assert by_name["Freela"]["status"] == "expected"
    assert expected == 80000  # só o que ainda vai chegar: a atrasada não conta
    assert fl.expected_until(TODAY, date(2026, 12, 16), incomes, txs, {}) == 80000 + 500000 + 120000


def test_unmatched_money_in_shows_up_as_a_received_entry_named_by_its_category():
    txs = [tx("1", "Pix recebido 69.365 FULANO", 568500, "2026-11-03", type="income", nature="transfer", category_id="sal"),
           tx("2", "Pix recebido - Maria Souza", 3000, "2026-11-01", type="income", nature="transfer", category_id="out")]
    rows, expected = fl.month_incomes(date(2026, 11, 1), TODAY, [], txs, {"sal": "Salário", "out": "Outros"})

    assert [(row["name"], row["status"]) for row in rows] == [("Salário", "received"), ("Maria Souza", "received")]
    assert expected == 0


# --------------------------------------------------------------------------- saldo previsto

def test_flows_chain_the_balance_from_one_month_to_the_next():
    views = [view("a", "Luz", "2026-11-10", 8000, "paid"), view("o", "Escola", "2026-10-25", 30000, "overdue"),
             view("n", "Claro", "2026-11-29", 7000), view("d", "Aluguel", "2026-12-05", 100000),
             view("z", "Cartão", "2026-12-10", 0, kind="card"), view("j", "Aluguel", "2027-01-05", 100000)]
    incomes = [income("s", "Salário", 500000, 5, month="2026-12-01")]
    flows = fl.build_flows(TODAY, 20000, views, [], incomes, {})
    nov, dec, jan = flows

    assert (nov["month"], nov["current"], nov["start_cents"], nov["start_is_today"]) == ("2026-11", True, 20000, True)
    assert nov["paid_cents"] == 8000 and nov["remaining_cents"] == 37000  # a atrasada de outubro entra no mês atual
    assert nov["end_cents"] == 20000 - 37000 and nov["end_date"] == "2026-11-30"
    assert [row["name"] for row in nov["items"]] == ["Escola", "Luz", "Claro"]
    assert nov["items"][0]["carried"] is True

    assert dec["start_cents"] == nov["end_cents"] and dec["start_is_today"] is False
    assert dec["income_cents"] == 500000 and dec["remaining_cents"] == 100000
    assert dec["end_cents"] == nov["end_cents"] + 500000 - 100000
    assert [row["name"] for row in dec["items"]] == ["Aluguel", "Salário"]  # fatura zerada não aparece

    assert jan["start_cents"] == dec["end_cents"] and jan["income_cents"] == 500000


def test_next_month_starts_from_todays_balance_when_nothing_is_left_this_month():
    flows = fl.build_flows(TODAY, 533, [view("d", "Aluguel", "2026-12-05", 100000)], [], [], {})

    assert flows[1]["start_cents"] == 533 and flows[1]["start_is_today"] is True
    assert flows[1]["end_cents"] == 533 - 100000


# --------------------------------------------------------------------------- regras

def test_rule_text_cannot_inject_like_wildcards():
    assert rules.like_pattern("Dinheiro reservado") == "%Dinheiro reservado%"
    assert rules.like_pattern("100%_x") == "%100\\%\\_x%"
