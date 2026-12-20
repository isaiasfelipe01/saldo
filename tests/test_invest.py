from datetime import date

from app.invest import build


def test_build_splits_earnings_applications_and_patrimony():
    accounts = [
        {"id": 1, "type": "BANK", "balance_cents": 10000},
        {"id": 2, "type": "CREDIT", "balance_cents": 3000},
        {"id": 3, "type": "INVESTMENT", "name": "CDB", "balance_cents": 5000},
        {"id": 4, "type": "INVESTMENT", "name": "Zerado", "balance_cents": 0},
    ]
    investments = [{"id": 9, "name": "CDB velho", "balance_cents": 0, "status": "TOTAL_WITHDRAWAL",
                    "raw_payload": {"rate": 100, "rateType": "CDI", "purchaseDate": "2026-01-02T03:00:00Z"}}]
    txs = [
        {"id": "a", "description": "Rendimentos", "amount_cents": 14, "transaction_type": "income", "transaction_date": "2026-12-05"},
        {"id": "b", "description": "Aplicação CDB", "amount_cents": -5000, "transaction_type": "expense", "transaction_date": "2026-11-05"},
        {"id": "c", "description": "Resgate CDB", "amount_cents": 2000, "transaction_type": "income", "transaction_date": "2026-11-20"},
    ]
    out = build(accounts, investments, txs, date(2026, 12, 20))
    assert out["patrimony"] == {"net_cents": 12000, "bank_cents": 10000, "invested_cents": 5000, "cards_cents": 3000}
    assert [p["name"] for p in out["positions"]] == ["CDB"]
    assert out["earned"]["month_cents"] == 14
    assert out["applied_cents"] == 5000 and out["withdrawn_cents"] == 2000
    assert out["months"][-1] == {"month": "2026-12", "earned_cents": 14, "applied_cents": 0, "withdrawn_cents": 0}
    assert out["closed"][0]["rate_label"] == "100% CDI"
