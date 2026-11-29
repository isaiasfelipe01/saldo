"""Regras do planejamento: detecção de pagamento, faturas, parcelas e sugestões."""

from datetime import date

from app import planner as pl


def tx(id, description, amount, day, nature="expense", type="expense", **extra):
    base = {"id": id, "description": description, "amount_cents": amount, "date": date.fromisoformat(day),
            "type": type, "nature": nature, "category_id": None, "account_id": None, "card_id": None,
            "excluded": False, "provision": False, "bill_month": None, "inst_number": None, "inst_total": None}
    return {**base, **extra}


def occurrence(id, bill_id, due, expected, status="pending"):
    return {"id": id, "bill_id": bill_id, "due_date": date.fromisoformat(due), "expected_cents": expected,
            "status": status, "transaction_id": None}


def test_dates_clamp_to_the_last_day_of_the_month():
    assert pl.clamp_day(date(2027, 2, 1), 31) == date(2027, 2, 28)
    assert pl.add_months(date(2026, 11, 20), 3) == date(2027, 2, 1)
    assert pl.add_months(date(2026, 1, 5), -2) == date(2025, 11, 1)


def test_merchant_key_drops_the_operation_type():
    assert pl.merchant_key("Pix enviado  - Claro") == "claro"
    assert pl.merchant_key("Pagamento efetuado - CONDOMINIO PARK COWBOY") == "condominio"
    assert pl.merchant_key("Compra no débito - Glacai                 Joao Pessoa   Bra") == "glacai"
    assert pl.merchant_key("PAGTO ELETRON  COBRANCA - ENERGISAPARAIBA DISTE ENESA - DOCTO: 1") == "energisaparaiba"


def test_fixed_bill_is_paid_by_the_nearest_matching_transaction():
    bills = {"claro": {"id": "claro", "kind": "fixed", "name": "Claro", "match_keywords": ["claro"]}}
    occurrences = [occurrence("o1", "claro", "2026-10-10", 7990)]
    txs = [tx("a", "Pix enviado  - Claro", 7990, "2026-10-06"),
           tx("b", "Pix enviado  - Claro", 2990, "2026-10-15"),  # outro serviço, valor diferente
           tx("c", "Pix enviado  - Uber", 7990, "2026-10-10")]
    found = pl.match_payments(occurrences, bills, txs, set())

    assert [(m["occurrence_id"], m["transaction_id"], m["paid_cents"]) for m in found] == [("o1", "a", 7990)]


def test_variable_bill_accepts_any_reasonable_amount_and_each_payment_counts_once():
    bills = {"luz": {"id": "luz", "kind": "variable", "name": "Energia", "match_keywords": ["energisa"]}}
    occurrences = [occurrence("sep", "luz", "2026-09-10", 8000), occurrence("oct", "luz", "2026-10-10", 8000)]
    txs = [tx("1", "Pix enviado  - Energisa Pb", 13243, "2026-09-12"),
           tx("2", "Pix enviado  - Energisa Pb", 2523, "2026-10-17")]
    found = {m["occurrence_id"]: m["transaction_id"] for m in pl.match_payments(occurrences, bills, txs, set())}

    assert found == {"sep": "1", "oct": "2"}


def test_a_transaction_already_used_does_not_pay_another_bill():
    bills = {"luz": {"id": "luz", "kind": "variable", "name": "Energia", "match_keywords": ["energisa"]}}
    occurrences = [occurrence("nov", "luz", "2026-11-10", 8000)]
    txs = [tx("1", "Pix enviado  - Energisa Pb", 8000, "2026-11-09")]

    assert pl.match_payments(occurrences, bills, txs, {"1"}) == []


def test_manually_handled_bills_are_left_alone():
    bills = {"b": {"id": "b", "kind": "fixed", "name": "Claro", "match_keywords": ["claro"]}}
    skipped = occurrence("o", "b", "2026-10-10", 7990, status="skipped")

    assert pl.match_payments([skipped], bills, [tx("a", "Claro", 7990, "2026-10-10")], set()) == []


def test_status_is_overdue_only_after_the_due_date():
    row = occurrence("o", "b", "2026-11-04", 100)

    assert pl.status_of(row, date(2026, 11, 4)) == "pending"
    assert pl.status_of(row, date(2026, 11, 5)) == "overdue"
    assert pl.status_of({**row, "status": "paid"}, date(2026, 12, 1)) == "paid"


CARD = {"id": "card", "financial_account_id": "card-account", "closing_day": 11, "due_day": 16}


def test_card_bill_is_paid_by_a_payment_on_the_card_account():
    bills = {"b": {"id": "b", "kind": "card", "credit_card_id": "card"}}
    occurrences = [occurrence("oct", "b", "2026-10-16", 100000)]
    payments = [tx("p", "Pagamento recebido", 99000, "2026-10-15", nature="card_bill_payment", type="income",
                   account_id="card-account")]
    found = pl.match_card_payments(occurrences, bills, {"card": CARD}, payments, set())

    assert found[0]["settled"] and found[0]["paid_cents"] == 99000


def test_partial_card_payment_is_recorded_but_not_settled():
    bills = {"b": {"id": "b", "kind": "card", "credit_card_id": "card"}}
    occurrences = [occurrence("oct", "b", "2026-10-16", 100000)]
    payments = [tx("p", "Pagamento recebido", 40000, "2026-10-15", nature="card_bill_payment", type="income",
                   account_id="card-account")]
    found = pl.match_card_payments(occurrences, bills, {"card": CARD}, payments, set())

    assert found[0]["paid_cents"] == 40000 and not found[0]["settled"]


def test_card_payments_from_other_cards_are_ignored():
    bills = {"b": {"id": "b", "kind": "card", "credit_card_id": "card"}}
    occurrences = [occurrence("oct", "b", "2026-10-16", 100000)]
    other = [tx("p", "Pagamento recebido", 100000, "2026-10-15", nature="card_bill_payment", account_id="outra")]

    assert pl.match_card_payments(occurrences, bills, {"card": CARD}, other, set()) == []


def purchase(id, amount, day, bill=None, number=None, total=None, description="LOJA"):
    return tx(id, description, amount, day, nature="credit_card_purchase", card_id="card",
              bill_month=bill, inst_number=number, inst_total=total)


def test_purchase_without_bill_month_follows_closing_and_due_days():
    before = purchase("a", 100, "2026-10-10")
    after = purchase("b", 100, "2026-10-12")

    assert pl.bill_month_of(before, CARD, "2026-10") == "2026-10"  # fecha dia 11, vence dia 16
    assert pl.bill_month_of(after, CARD, "2026-10") == "2026-11"


def test_bank_label_is_the_closing_month_and_the_bill_is_due_after_it():
    neo = {"id": "neo", "closing_day": 29, "due_day": 10}  # fecha dia 29, vence dia 10 do mês seguinte
    row = purchase("a", 100, "2026-10-05", bill="2026-10")

    assert pl.bill_month_of(row, neo, "2026-10") == "2026-11"
    assert pl.bill_month_of(purchase("b", 100, "2026-10-30"), neo, "2026-10") == "2026-12"
    assert pl.closing_date(neo, "2026-11") == date(2026, 10, 29)
    assert pl.bill_month_of(row, CARD, "2026-10") == "2026-10"  # fecha dia 11, vence dia 16: mesmo mês


def test_installment_plan_projects_the_months_still_to_come():
    today = date(2026, 11, 4)
    rows = [purchase("1", 4559, "2026-10-18", bill="2026-11", number=1, total=10, description="MERCADOLIVRE*MERC"),
            purchase("2", 4559, "2026-10-18", bill="2026-12", number=2, total=10, description="MERCADOLIVRE*MERC")]
    plan = pl.installment_plans(CARD, rows, today)[0]

    assert plan["total"] == 10 and plan["remaining"] == 10
    assert plan["remaining_cents"] == 45590
    assert plan["next_month"] == "2026-11" and plan["final_month"] == "2027-08"
    assert plan["months"][5] == "2027-03"


def test_finished_installment_plan_is_dropped():
    rows = [purchase("1", 1000, "2026-01-18", bill="2026-02", number=3, total=3)]

    assert pl.installment_plans(CARD, rows, date(2026, 11, 4)) == []


def test_future_installments_are_not_counted_twice_in_the_forecast():
    today = date(2026, 11, 4)
    rows = [purchase("1", 4559, "2026-10-18", bill="2026-11", number=1, total=3, description="X"),
            purchase("2", 4559, "2026-10-18", bill="2026-12", number=2, total=3, description="X")]
    plans = pl.installment_plans(CARD, rows, today)
    months = {m["month"]: m for m in pl.card_months(CARD, rows, plans, today, count=4)}

    assert months["2026-12"]["posted_cents"] == 4559 and months["2026-12"]["installments_cents"] == 0
    assert months["2027-01"]["posted_cents"] == 0 and months["2027-01"]["installments_cents"] == 4559


def test_estimate_fills_open_months_with_the_usual_cash_spending():
    today = date(2026, 11, 4)
    rows = [purchase("a", 30000, "2026-08-20", bill="2026-09"),
            purchase("b", 50000, "2026-09-20", bill="2026-10"),
            purchase("c", 10000, "2026-10-20", bill="2026-11")]
    months = {m["month"]: m for m in pl.card_months(CARD, rows, [], today, count=4)}

    assert months["2026-11"]["estimated_cents"] == 30000  # média 40000 menos os 10000 já lançados
    assert months["2026-10"]["estimated_cents"] == 0  # fatura já fechada
    assert months["2026-12"]["estimated_cents"] == 40000


CATEGORIES = [{"id": "m", "name": "Mercado", "type": "expense"}, {"id": "m1", "name": "Mercado / Feira", "type": "expense"},
              {"id": "x", "name": "Lazer", "type": "expense"}]


def test_tracker_sums_category_family_and_keywords_and_ignores_transfers():
    today = date(2026, 11, 15)
    bill = {"category_id": "m", "match_keywords": ["atacarejo"]}
    rows = [tx("1", "Compra", 10000, "2026-11-02", category_id="m"),
            tx("2", "Compra", 5000, "2026-11-03", category_id="m1"),
            tx("3", "Mega Atacarejo", 7000, "2026-11-04"),
            tx("4", "Cinema", 9000, "2026-11-05", category_id="x"),
            tx("5", "Compra", 8000, "2026-10-05", category_id="m"),
            tx("6", "Pix para mim", 99000, "2026-11-06", category_id="m", nature="internal_transfer", excluded=True)]
    series = pl.tracker_series(bill, rows, CATEGORIES, today)

    assert series["spent_cents"] == 22000
    assert series["months"][-2]["spent_cents"] == 8000
    assert series["projected_cents"] == int(22000 / 15 * 30)


def test_suggestions_find_monthly_repeats_and_skip_registered_bills():
    today = date(2026, 11, 4)
    rows = []
    for index, month in enumerate(("2026-07", "2026-08", "2026-09", "2026-10")):
        rows.append(tx(f"c{index}", "Pix enviado  - Claro", 7990, f"{month}-10"))
        rows.append(tx(f"e{index}", "Pix enviado  - Energisa Pb", 5000 + index * 4000, f"{month}-12"))
        rows += [tx(f"u{index}{n}", "Pix enviado  - Uber Do Brasil", 1500, f"{month}-{n + 1:02d}") for n in range(4)]
    suggestions = {s["name"]: s for s in pl.suggest_bills(rows, [], today)}

    assert suggestions["Claro"]["kind"] == "fixed" and suggestions["Claro"]["due_day"] == 10
    assert suggestions["Energisa Pb"]["kind"] == "variable"
    assert suggestions["Uber Brasil"]["kind"] == "tracker"
    registered = [{"name": "Claro", "match_keywords": ["claro"]}]
    assert "Claro" not in {s["name"] for s in pl.suggest_bills(rows, registered, today)}


def test_bill_reported_by_the_card_is_a_floor_for_what_is_posted():
    today = date(2026, 11, 4)
    neo = {"id": "card", "closing_day": 29, "due_day": 10, "limit_total_cents": 25000}
    months = {m["month"]: m for m in pl.card_months(neo, [], [], today, count=3, hint=("2026-11", 24195))}

    assert months["2026-11"]["posted_cents"] == 24195 and months["2026-11"]["total_cents"] == 24195


def test_estimate_never_exceeds_the_card_limit():
    today = date(2026, 11, 4)
    small = {**CARD, "limit_total_cents": 90000}
    rows = [purchase("a", 150000, "2026-09-20", bill="2026-10")]
    months = {m["month"]: m for m in pl.card_months(small, rows, [], today, count=4)}

    assert months["2026-12"]["estimated_cents"] == 90000


def test_suggestions_ignore_receipts_and_operation_words():
    today = date(2026, 11, 4)
    rows = []
    for index, month in enumerate(("2026-07", "2026-08", "2026-09", "2026-10")):
        rows.append(tx(f"r{index}", "Recebto Pagto Antecipado", 24800, f"{month}-01"))
        rows.append(tx(f"p{index}", "Pagamento Glacai", 4500, f"{month}-05"))
    names = {s["name"] for s in pl.suggest_bills(rows, [], today)}

    assert names == {"Glacai"}


def raw_row(id, description, amount, day, nature, type="income", card="card", category="Shopping"):
    return {"id": id, "description": description, "amount_cents": amount, "transaction_date": day,
            "transaction_type": type, "transaction_nature": nature, "credit_card_id": card, "raw_category": category}


def test_card_payments_mislabelled_as_refunds_are_payments():
    for description in ("PAGTO ANTECIPADO PIX", "PAGAMENTO ON LINE", "PAGTO. POR DEB EM C/C"):
        assert pl.prep_tx(raw_row("a", description, 100, "2026-11-05", "credit_card_refund"))["nature"] == "card_bill_payment"
    assert pl.prep_tx(raw_row("b", "Pagamento recebido", 100, "2026-11-05", "unknown", category="Credit card payment"))["nature"] == "card_bill_payment"


def test_real_refunds_stay_refunds():
    assert pl.prep_tx(raw_row("c", "ESTORNO COMPRA LOJA", 100, "2026-11-05", "credit_card_refund"))["nature"] == "credit_card_refund"
    assert pl.prep_tx(raw_row("d", "PAGAMENTO ON LINE", 100, "2026-11-05", "credit_card_purchase", type="expense"))["nature"] == "credit_card_purchase"


def test_payment_does_not_reduce_the_bill():
    today = date(2026, 11, 6)
    neo = {"id": "card", "closing_day": 29, "due_day": 10, "limit_total_cents": 25000}
    rows = [purchase("a", 24195, "2026-10-03")]
    payment = pl.prep_tx(raw_row("p", "PAGTO ANTECIPADO PIX", 24195, "2026-11-05", "credit_card_refund"))
    purchases = pl.card_purchases("card", rows + [{**payment, "card_id": "card"}])
    months = {m["month"]: m for m in pl.card_months(neo, purchases, [], today, count=3)}

    assert months["2026-11"]["posted_cents"] == 24195


def test_duplicate_payment_lines_count_once():
    bills = {"b": {"id": "b", "kind": "card", "credit_card_id": "card"}}
    occurrences = [occurrence("o", "b", "2026-11-10", 24195)]
    a = tx("1", "Pagamento recebido", 24195, "2026-11-05", nature="card_bill_payment", type="income", card_id="card")
    b = tx("2", "PAGTO ANTECIPADO PIX", 24195, "2026-11-05", nature="card_bill_payment", type="income", card_id="card")
    found = pl.match_card_payments(occurrences, bills, {"card": {"id": "card"}}, [a, b], set())

    assert found[0]["paid_cents"] == 24195 and found[0]["settled"]


def test_trusted_dates_decide_the_bill_over_the_bank_label():
    gold = {"id": "card", "closing_day": 4, "due_day": 10}
    # O banco rotula 29/10 e 30/10 com meses diferentes, mas as duas compras caem na fatura que vence em 10/11.
    a = purchase("a", 33992, "2026-10-29", bill="2026-10")
    b = purchase("b", 2850, "2026-10-30", bill="2026-11")

    assert pl.bill_month_of(a, gold, "2026-10") == pl.bill_month_of(b, gold, "2026-10") == "2026-11"


def test_label_still_rules_installments_and_untrusted_dates():
    gold = {"id": "card", "closing_day": 4, "due_day": 10}
    parcel = purchase("p", 4559, "2026-10-18", bill="2026-12", number=2, total=10)
    same_day = {"id": "card", "closing_day": 1, "due_day": 1}

    assert pl.bill_month_of(parcel, gold, "2026-10") == "2026-12"
    assert pl.bill_month_of(purchase("q", 100, "2026-10-29", bill="2026-11"), same_day, "2026-10") == "2026-11"


def test_bill_closes_a_day_after_the_closing_date():
    gold = {"id": "card", "closing_day": 4, "due_day": 10}

    assert not pl.is_closed(gold, "2026-11", date(2026, 11, 5))
    assert pl.is_closed(gold, "2026-11", date(2026, 11, 6))
    assert not pl.is_closed({"id": "card", "closing_day": 1, "due_day": 1}, "2026-11", date(2027, 1, 1))


def test_installment_items_list_what_lands_each_month():
    today = date(2026, 11, 4)
    rows = [purchase("1", 4559, "2026-10-18", bill="2026-11", number=1, total=3, description="LOJA X"),
            purchase("2", 4559, "2026-10-18", bill="2026-12", number=2, total=3, description="LOJA X")]
    plans = pl.installment_plans(CARD, rows, today)
    months = {m["month"]: m for m in pl.card_months(CARD, rows, plans, today, count=4)}

    assert [(i["number"], i["projected"]) for i in months["2026-12"]["items"]] == [(2, False)]
    assert [(i["number"], i["projected"]) for i in months["2027-01"]["items"]] == [(3, True)]


def test_one_purchase_with_two_descriptions_is_one_plan():
    today = date(2026, 11, 6)
    first = purchase("1", 4564, "2026-10-18", bill="2026-11", number=1, total=10, description="MERCADOLIVRE*MERCADOLIVRE")
    rest = [purchase(f"r{n}", 4559, "2026-10-18", bill=f"2026-{11 + n - 1}" if n < 3 else f"2027-0{n - 2}", number=n, total=10,
                     description="MERCADOLIVRE*MERC") for n in (2, 3, 4)]
    for row in [first, *rest]:
        row["purchase_date"] = date(2026, 10, 18)
    plans = pl.installment_plans(CARD, [first, *rest], today)

    assert len(plans) == 1 and plans[0]["total"] == 10 and plans[0]["seen"] == [1, 2, 3, 4]
    months = {m["month"]: m for m in pl.card_months(CARD, [first, *rest], plans, today, count=4)}
    # novembro tem só a parcela 1 (R$ 45,64): nada projetado por cima
    assert months["2026-11"]["posted_cents"] == 4564 and months["2026-11"]["installments_cents"] == 0
    assert [(i["number"], i["amount_cents"]) for i in months["2026-11"]["items"]] == [(1, 4564)]


def test_different_purchases_on_the_same_day_stay_apart():
    today = date(2026, 11, 6)
    a = purchase("a", 4000, "2026-10-18", bill="2026-11", number=1, total=10, description="PADARIA CENTRAL")
    b = purchase("b", 4000, "2026-10-18", bill="2026-11", number=1, total=10, description="FARMACIA POPULAR")
    a["purchase_date"] = b["purchase_date"] = date(2026, 10, 18)

    assert len(pl.installment_plans(CARD, [a, b], today)) == 2


# --------------------------------------------------------------------------- fatura de cartão ignorada

def _occ(id, bill_id, due, expected, status="pending"):
    due_date = date.fromisoformat(due)
    return {"id": id, "bill_id": bill_id, "due_date": due_date, "month": due_date.replace(day=1),
            "expected_cents": expected, "status": status}


CARD_BILLS = [{"id": "card", "kind": "card"}, {"id": "rent", "kind": "fixed"}]


def test_a_skipped_card_invoice_is_carried_into_the_next_invoice_of_the_same_card():
    rows = [_occ("nov", "card", "2026-11-16", 48969, "skipped"), _occ("dez", "card", "2026-12-16", 4559),
            _occ("jan", "card", "2027-01-16", 4559)]
    carried = pl.card_carryover(rows, CARD_BILLS)

    assert carried == {"dez": {"cents": 48969, "months": ["2026-11"]}}


def test_skipped_invoices_in_a_row_are_summed_and_a_paid_next_invoice_still_receives_them():
    rows = [_occ("out", "card", "2026-10-16", 10000, "skipped"), _occ("nov", "card", "2026-11-16", 48969, "skipped"),
            _occ("dez", "card", "2026-12-16", 4559, "paid")]
    carried = pl.card_carryover(rows, CARD_BILLS)

    assert carried == {"dez": {"cents": 58969, "months": ["2026-10", "2026-11"]}}


def test_only_card_invoices_are_carried_and_each_card_has_its_own_balance():
    rows = [_occ("a-nov", "rent", "2026-11-05", 100000, "skipped"), _occ("a-dez", "rent", "2026-12-05", 100000),
            _occ("c-nov", "card", "2026-11-16", 5000, "skipped"), _occ("c-dez", "card", "2026-12-16", 800),
            _occ("d-dez", "other", "2026-12-16", 900)]
    bills = CARD_BILLS + [{"id": "other", "kind": "card"}]
    carried = pl.card_carryover(rows, bills)

    assert carried == {"c-dez": {"cents": 5000, "months": ["2026-11"]}}


def test_a_skipped_invoice_with_no_later_invoice_or_no_amount_carries_nothing():
    assert pl.card_carryover([_occ("nov", "card", "2026-11-16", 48969, "skipped")], CARD_BILLS) == {}
    rows = [_occ("nov", "card", "2026-11-16", 0, "skipped"), _occ("dez", "card", "2026-12-16", 4559)]
    assert pl.card_carryover(rows, CARD_BILLS) == {}
    # dados que ainda vêm do banco como texto também valem
    rows = [{**_occ("nov", "card", "2026-11-16", 700, "skipped"), "due_date": "2026-11-16", "month": "2026-11-01"},
            {**_occ("dez", "card", "2026-12-16", 4559), "due_date": "2026-12-16", "month": "2026-12-01"}]
    assert pl.card_carryover(rows, CARD_BILLS) == {"dez": {"cents": 700, "months": ["2026-11"]}}
