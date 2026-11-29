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

def test_cycle_is_empty_when_the_current_month_is_paid_and_the_next_one_is_far():
    views = [view("a", "Luz", "2026-11-10", 8000, "paid"), view("b", "Aluguel", "2026-12-05", 100000),
             view("c", "Claro", "2026-12-10", 7999, kind="variable"), view("d", "Gás", "2027-01-05", 5000)]
    cycle = fl.payment_cycle(views, TODAY, window_days=5)

    assert cycle["items"] == [] and cycle["count"] == 0 and cycle["total_cents"] == 0
    assert cycle["month"] is None and cycle["first_due"] is None


def test_cycle_becomes_the_next_month_on_the_first_day():
    views = [view("a", "Luz", "2026-11-10", 8000, "paid"), view("b", "Aluguel", "2026-12-05", 100000),
             view("c", "Claro", "2026-12-10", 7999, kind="variable")]
    for item in views:
        item["days_until"] = (date.fromisoformat(item["due_date"]) - date(2026, 12, 1)).days
    cycle = fl.payment_cycle(views, date(2026, 12, 1), window_days=5)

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


# --------------------------------------------------------------------------- custo de vida

def test_living_cost_expects_the_biggest_of_what_was_spent_and_the_three_month_average():
    ids = {"mercado", "aluguel"}
    txs = [tx("a1", "Mercado", 100000, "2026-08-10", category_id="mercado"),
           tx("s1", "Mercado", 200000, "2026-09-10", category_id="mercado"),
           tx("o1", "Aluguel", 300000, "2026-10-05", category_id="aluguel"),
           tx("o2", "Cinema", 99999, "2026-10-05", category_id="lazer"),          # fora do custo de vida
           tx("n1", "Mercado", 150000, "2026-11-03", category_id="mercado")]
    forecast = fl.living_cost_forecast(txs, TODAY, ids)

    assert forecast["baseline_cents"] == 200000          # (100000 + 200000 + 300000) / 3
    assert forecast["actual_cents"] == 150000
    assert forecast["expected_cents"] == 200000 and forecast["remaining_cents"] == 50000
    assert forecast["months_used"] == 3

    over = fl.living_cost_forecast(txs + [tx("n2", "Mercado", 90000, "2026-11-20", category_id="mercado")], TODAY, ids)
    assert over["expected_cents"] == 240000 and over["remaining_cents"] == 0   # já passou da média: nada a prever


def test_living_cost_average_ignores_months_without_any_transaction_and_refunds_reduce_it():
    ids = {"mercado"}
    txs = [tx("o1", "Mercado", 90000, "2026-10-05", category_id="mercado"),
           tx("o2", "Estorno", 10000, "2026-10-06", nature="credit_card_refund", type="income", category_id="mercado")]
    forecast = fl.living_cost_forecast(txs, TODAY, ids)

    assert forecast["baseline_cents"] == 80000 and forecast["months_used"] == 1


def test_living_cost_history_lists_the_last_six_months_oldest_first():
    ids = {"mercado"}
    txs = [tx("a", "Mercado", 100000, "2026-06-10", category_id="mercado"),
           tx("b", "Mercado", 200000, "2026-09-10", category_id="mercado"),
           tx("c", "Cinema", 5000, "2026-09-11", category_id="lazer"),
           tx("d", "Mercado", 300000, "2026-11-03", category_id="mercado"),
           tx("e", "Mercado", 999, "2026-05-31", category_id="mercado")]          # fora da janela de 6 meses
    history = fl.living_cost_history(txs, TODAY, ids)

    assert [h["month"] for h in history] == ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"]
    assert [h["cents"] for h in history] == [100000, 0, 0, 200000, 0, 300000]


def test_categories_flagged_as_living_cost_and_outside_spending():
    categories = [{"id": "m", "name": "Moradia", "type": "expense", "living_cost": True},
                  {"id": "l", "name": "Lazer", "type": "expense", "living_cost": False},
                  {"id": "s", "name": "Salário", "type": "income", "living_cost": True},
                  {"id": "i", "name": "Investimentos", "type": "expense", "living_cost": False},
                  {"id": "p", "name": "Pagamento Cartão", "type": "expense"}]

    assert fl.living_cost_ids(categories) == {"m"}
    assert fl.outside_spending_ids(categories) == {"i", "p"}


# --------------------------------------------------------------------------- saldo previsto

def test_flows_forecast_with_living_cost_and_keep_bills_as_reminders():
    views = [view("a", "Luz", "2026-11-10", 8000, "paid"), view("o", "Escola", "2026-10-25", 30000, "overdue"),
             view("n", "Claro", "2026-11-29", 7000), view("d", "Aluguel", "2026-12-05", 100000),
             view("z", "Cartão", "2026-12-10", 0, kind="card")]
    incomes = [income("s", "Salário", 500000, 5, month="2026-12-01")]
    living = {"mercado"}
    txs = [tx("a1", "Mercado", 60000, "2026-10-10", category_id="mercado"),
           tx("n1", "Mercado", 20000, "2026-11-03", category_id="mercado"),
           tx("n2", "Cinema", 5000, "2026-11-04", category_id="lazer"),
           tx("n3", "Pagamento fatura", 90000, "2026-11-05", nature="card_bill_payment"),
           tx("n4", "Pix da luz", 8000, "2026-11-10", category_id="mercado"),
           tx("n5", "Aplicação", 40000, "2026-11-06", category_id="invest")]
    nov, dec, jan = fl.build_flows(TODAY, 20000, views, txs, incomes, {"mercado": "Mercado"}, living=living,
                                   outside={"invest"}, skip={"n4"})

    # custo de vida: gastou 28.000 (20.000 + 8.000 do Pix da luz); média de 3 meses = só outubro (60.000)
    assert nov["living_actual_cents"] == 28000 and nov["living_expected_cents"] == 60000
    assert nov["living_remaining_cents"] == 32000
    assert nov["end_cents"] == 20000 - 32000          # as contas em aberto NÃO são subtraídas
    assert nov["remaining_cents"] == 37000 and nov["paid_cents"] == 8000   # só informativo
    kinds = {row["id"]: row for row in nov["items"]}
    assert kinds["n1"]["type"] == "gasto" and kinds["n1"]["living"] is True and kinds["n1"]["category"] == "Mercado"
    assert kinds["n2"]["living"] is False and kinds["n2"]["category"] is None
    assert "n3" not in kinds and "n5" not in kinds and "n4" not in kinds    # fatura, aplicação e pagamento de conta
    assert [r["name"] for r in nov["items"] if r["type"] != "gasto"] == ["Escola", "Luz", "Claro"]

    assert dec["start_cents"] == nov["end_cents"] and dec["start_is_today"] is False
    assert dec["income_cents"] == 500000 and dec["living_remaining_cents"] == 60000
    assert dec["end_cents"] == nov["end_cents"] + 500000 - 60000
    assert [r["name"] for r in dec["items"]] == ["Aluguel", "Salário"]      # sem gastos nem fatura zerada
    assert jan["start_cents"] == dec["end_cents"]


def test_installments_of_one_card_purchase_become_a_single_spending_row():
    bought = date(2026, 11, 11)
    parcels = [tx(f"p{n}", "CP PARC SHOPPING INTER", cents, "2026-11-11", nature="credit_card_purchase", card_id="c1",
                  category_id="outros", inst_number=n, inst_total=4, purchase_date=bought)
               for n, cents in ((1, 11242), (2, 11242), (3, 11242), (4, 11241))]
    other = tx("x", "CP PARC SHOPPING INTER", 5000, "2026-11-20", nature="credit_card_purchase", card_id="c1",
               inst_number=1, inst_total=10, purchase_date=date(2026, 11, 20))
    rows = fl.spend_rows(parcels + [other], date(2026, 11, 1), {"outros": "Outros"}, set(), set(), set())
    by_id = {row["id"]: row for row in rows}

    assert len(rows) == 2
    assert by_id["p1"]["cents"] == 44967
    assert by_id["p1"]["installments"] == {"total": 4, "numbers": [1, 2, 3, 4], "each_cents": 11242}
    assert by_id["x"]["installments"] == {"total": 10, "numbers": [1], "each_cents": 5000}   # uma parcela de várias


def test_next_month_starts_from_todays_balance_when_nothing_else_is_expected():
    flows = fl.build_flows(TODAY, 533, [view("d", "Aluguel", "2026-12-05", 100000)], [], [], {})

    assert flows[0]["end_cents"] == 533 and flows[1]["start_cents"] == 533 and flows[1]["start_is_today"] is True
    assert flows[1]["end_cents"] == 533          # sem histórico de custo de vida nem entradas, nada a subtrair


# --------------------------------------------------------------------------- regras

def test_rule_text_cannot_inject_like_wildcards():
    assert rules.like_pattern("Dinheiro reservado") == "%Dinheiro reservado%"
    assert rules.like_pattern("100%_x") == "%100\\%\\_x%"
