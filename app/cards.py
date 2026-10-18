"""Campos derivados de compras no cartão: fatura e parcela.

Tudo é calculado a partir do que a Pluggy já enviou (`raw_payload`); nada é gravado no banco.
"""

import re

_INSTALLMENT_WORDS = re.compile(r"parc(?:ela|\.)?\D{0,6}?(\d{1,2})\s*(?:/|de)\s*(\d{1,2})\b", re.I)
_INSTALLMENT_TAIL = re.compile(r"(?:^|\s)(\d{1,2})\s*/\s*(\d{1,2})\s*$")


def _valid(number, total) -> tuple[int, int] | None:
    try:
        number, total = int(number), int(total)
    except (TypeError, ValueError):
        return None
    return (number, total) if 2 <= total <= 60 and 1 <= number <= total else None


def installment_info(payload: dict) -> tuple[int, int] | None:
    """(parcela, total) quando a compra é parcelada.

    Primeiro os campos oficiais da Pluggy; depois "PARC 03/10" ou "03/10" no fim da descrição.
    """
    metadata = payload.get("creditCardMetadata") or {}
    official = _valid(metadata.get("installmentNumber"), metadata.get("totalInstallments"))
    if official:
        return official
    for text in (payload.get("descriptionRaw"), payload.get("description")):
        text = str(text or "").strip()
        for pattern in (_INSTALLMENT_WORDS, _INSTALLMENT_TAIL):
            match = pattern.search(text)
            found = match and _valid(match.group(1), match.group(2))
            if found:
                return found
    return None


def bill_month(payload: dict) -> str | None:
    """Mês (AAAA-MM) da fatura em que a compra entra, quando a Pluggy informa."""
    value = str((payload.get("creditCardMetadata") or {}).get("billForecastDate") or "")[:7]
    return value if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value) else None


def enrich(row: dict) -> dict:
    """Acrescenta bill_month, installment_number e installment_total e remove o payload bruto."""
    payload = row.pop("raw_payload", None) or {}
    is_card = bool(row.get("credit_card_id")) or bool(payload.get("creditCardMetadata"))
    parcel = installment_info(payload) if is_card else None
    row["bill_month"] = bill_month(payload) if is_card else None
    row["installment_number"] = parcel[0] if parcel else None
    row["installment_total"] = parcel[1] if parcel else None
    return row
