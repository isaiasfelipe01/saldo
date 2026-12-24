from datetime import date

from app.invest import active_positions, build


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
    assert out["months"][-1] == {"month": "2026-12", "earned_cents": 14, "applied_cents": 0, "withdrawn_cents": 0}
    assert [c["name"] for c in out["closed"]] == ["CDB resgatado"]
    assert out["closed"][0]["rate_label"] == "100% CDI"
