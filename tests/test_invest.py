from datetime import date

from app.invest import active_positions, build, flow_kind


def _reserve(name, amount, pct=1.149992):
    return {"name": name, "identification": name, "availableAmounts": [
        {"amount": amount, "remuneration": {"indexer": "CDI", "postFixedIndexerPercentage": pct}}]}


ACCOUNTS = [
    {"id": 1, "type": "BANK", "name": "Mercado Pago", "institution_name": "MeuPluggy", "balance_cents": 10000,
     "raw_payload": {"bankData": {"reservedBalances": [_reserve("APARTAMENTO", 3092.5), _reserve("Emergências", 0)]}}},
    {"id": 2, "type": "CREDIT", "balance_cents": 3000},
    # conta de investimento antiga, nunca mais atualizada: não pode contar
    {"id": 3, "type": "INVESTMENT", "name": "CDB velho", "balance_cents": 5019},
]
INVESTMENTS = [
    {"id": 8, "name": "CDB ativo", "balance_cents": 5000, "status": "ACTIVE", "raw_payload": {"rate": 100, "rateType": "CDI"}},
    {"id": 9, "name": "CDB resgatado", "balance_cents": 0, "status": "TOTAL_WITHDRAWAL",
     "raw_payload": {"rate": 100, "rateType": "CDI", "purchaseDate": "2026-01-02T03:00:00Z"}},
]


def test_caixinha_counts_and_stale_investment_accounts_do_not():
    positions = active_positions(ACCOUNTS, INVESTMENTS)
    assert [(p["name"], p["balance_cents"]) for p in positions] == [("Apartamento", 309250), ("CDB ativo", 5000)]
    assert positions[0]["rate_label"] == "115% CDI"
    assert positions[0]["institution_name"] == "Mercado Pago"


def test_build_splits_earnings_applications_and_patrimony():
    txs = [
        {"id": "a", "description": "Rendimentos", "amount_cents": 14, "transaction_type": "income", "transaction_date": "2026-12-05"},
        {"id": "b", "description": "Aplicação CDB", "amount_cents": -5000, "transaction_type": "expense", "transaction_date": "2026-11-05"},
        {"id": "c", "description": "Resgate CDB", "amount_cents": 2000, "transaction_type": "income", "transaction_date": "2026-11-20"},
    ]
    out = build(ACCOUNTS, INVESTMENTS, txs, date(2026, 12, 20))
    assert out["patrimony"] == {"net_cents": 10000 + 314250 - 3000, "bank_cents": 10000, "invested_cents": 314250, "cards_cents": 3000}
    assert out["earned"]["month_cents"] == 14
    assert out["applied_cents"] == 5000 and out["withdrawn_cents"] == 2000
    assert out["months"][-1] == {"month": "2026-12", "earned_cents": 14, "applied_cents": 0, "withdrawn_cents": 0,
                                 "balance_cents": 314250}
    assert [c["name"] for c in out["closed"]] == ["CDB resgatado"]
    assert out["closed"][0]["rate_label"] == "100% CDI"


def _tx(id, text, cents, kind, day, nature="investment_transfer", account=1):
    return {"id": id, "description": text, "original_description": text, "amount_cents": cents, "transaction_type": kind,
            "transaction_nature": nature, "transaction_date": day, "financial_account_id": account}


def test_caixinha_money_counts_once_whatever_the_bank_called_it():
    # O Mercado Pago manda o mesmo aporte duas vezes, a segunda sem o nome da caixinha e com o sinal trocado.
    assert flow_kind(_tx("a", "Dinheiro reservado VIAGEM", 1, "expense", "2026-12-01", "internal_transfer")) == "application"
    assert flow_kind(_tx("b", "Dinheiro reservado", 1, "income", "2026-12-01", "internal_transfer")) is None
    assert flow_kind(_tx("c", "Dinheiro retirado VIAGEM", 1, "income", "2026-12-01", "internal_transfer")) == "withdrawal"
    assert flow_kind(_tx("d", "Dinheiro retirado", 1, "expense", "2026-12-01", "expense")) is None
    assert flow_kind(_tx("e", "Dinheiro reservado VIAGEM", 1, "expense", "2026-11-06", "expense")) == "application"


def test_cdb_uses_the_statement_side_and_ignores_the_investment_account():
    assert flow_kind(_tx("a", "Aplicação - Cdb Banco", 1, "expense", "2026-06-06", "expense"), {"9"}) == "application"
    assert flow_kind(_tx("b", "Resgate - Cdb Banco", 1, "income", "2026-06-16", "income"), {"9"}) == "withdrawal"
    # Na conta do investimento a compra chega como entrada e a venda como saída: os sinais estão trocados.
    assert flow_kind(_tx("c", "Transação", 1, "income", "2026-06-08", account=9), {"9"}) is None
    assert flow_kind(_tx("d", "Transação", 1, "expense", "2026-06-15", account=9), {"9"}) is None


def test_other_transactions_are_not_investments():
    for text, kind in (("Dinheiro recebido Fulano", "income"), ("Aplicativo de corrida", "expense"),
                       ("Resgate de cashback", "income"), ("Resgate de pontos", "income")):
        assert flow_kind(_tx("x", text, 1, kind, "2026-12-01", kind)) is None


def test_month_end_balances_are_rebuilt_backwards_from_today():
    txs = [
        _tx("a", "Dinheiro reservado VIAGEM", 100000, "expense", "2026-10-05", "expense"),
        _tx("b", "Dinheiro reservado VIAGEM", 150000, "expense", "2026-11-05", "expense"),
        _tx("c", "Rendimentos", 1250, "income", "2026-11-20"),
        _tx("d", "Dinheiro retirado VIAGEM", 2000, "income", "2026-12-10", "internal_transfer"),
        _tx("e", "Rendimentos", 750, "income", "2026-12-11"),
        _tx("f", "Dinheiro reservado VIAGEM", 9999, "expense", "2027-01-05", "expense"),  # futuro: ainda não aconteceu
    ]
    accounts = [{"id": 1, "type": "BANK", "name": "MP", "balance_cents": 0,
                 "raw_payload": {"bankData": {"reservedBalances": [_reserve("VIAGEM", 2500)]}}}]
    out = build(accounts, [], txs, date(2026, 12, 20))
    assert [m["balance_cents"] for m in out["months"]][-4:] == [0, 100000, 251250, 250000]
    assert [m["applied_cents"] for m in out["months"]][-4:] == [0, 100000, 150000, 0]
    assert out["withdrawn_cents"] == 2000 and len(out["movements"]) == 5


def test_money_put_away_is_neither_spending_nor_income_even_when_the_bank_says_so():
    from app import planner as pl
    base = {"amount_cents": 150_000, "transaction_date": "2026-11-20", "financial_account_id": "a"}
    kept = pl.prep_tx({**base, "id": 1, "description": "Dinheiro reservado VIAGEM", "transaction_type": "expense", "transaction_nature": "expense"})
    back = pl.prep_tx({**base, "id": 2, "description": "Dinheiro retirado", "transaction_type": "income", "transaction_nature": "income"})
    lunch = pl.prep_tx({**base, "id": 3, "description": "Restaurante", "transaction_type": "expense", "transaction_nature": "expense"})
    points = pl.prep_tx({**base, "id": 4, "description": "Resgate de pontos", "transaction_type": "income", "transaction_nature": "income"})
    assert [pl.spend_value(tx) for tx in (kept, back, lunch)] == [0, 0, 150_000]
    assert [tx["nature"] for tx in (kept, back, lunch, points)] == ["investment_transfer", "investment_transfer", "expense", "income"]
