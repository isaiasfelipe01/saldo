"""Fatura e parcela derivadas dos dados da Pluggy."""

import pytest

from app.cards import bill_month, enrich, installment_info


def test_official_pluggy_fields_win():
    payload = {"description": "LOJA 01/02", "creditCardMetadata": {"installmentNumber": 3, "totalInstallments": 10}}
    assert installment_info(payload) == (3, 10)


@pytest.mark.parametrize("text,expected", [
    ("AMAZON*MKTP BR PARC 03/10", (3, 10)),
    ("Parcela 2 de 6 - Magazine", (2, 6)),
    ("MERCADOLIVRE*3PRODUTOS 02/06", (2, 6)),
    ("COMPRA 12/12", (12, 12)),
    ("Restaurante dia 10/12 festa", None),    # data no meio do texto, sem palavra de parcela
    ("LOJA 1/1", None),                        # uma parcela só não é parcelamento
    ("LOJA 13/12", None),                      # parcela maior que o total
    ("PADARIA", None),
])
def test_description_patterns(text, expected):
    assert installment_info({"description": text}) == expected


def test_bill_month_only_when_well_formed():
    assert bill_month({"creditCardMetadata": {"billForecastDate": "2026-10"}}) == "2026-10"
    assert bill_month({"creditCardMetadata": {"billForecastDate": "2026-13"}}) is None
    assert bill_month({"creditCardMetadata": {}}) is None
    assert bill_month({}) is None


def test_enrich_drops_raw_payload_and_ignores_non_card_rows():
    card = enrich({"id": "a", "credit_card_id": "c1",
                   "raw_payload": {"description": "LOJA PARC 4/12", "creditCardMetadata": {"billForecastDate": "2026-11"}}})
    assert "raw_payload" not in card
    assert (card["bill_month"], card["installment_number"], card["installment_total"]) == ("2026-11", 4, 12)

    pix = enrich({"id": "b", "credit_card_id": None, "raw_payload": {"description": "Pix 03/10"}})
    assert (pix["bill_month"], pix["installment_number"], pix["installment_total"]) == (None, None, None)
