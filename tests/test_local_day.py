"""A Pluggy envia instantes em UTC; o dia certo é o do calendário no Brasil (UTC-3)."""

import pytest

from app.current_sync import local_day


@pytest.mark.parametrize("raw,expected", [
    ("2026-09-12T01:02:12.013Z", "2026-09-11"),   # compra das 22h02 do dia 11
    ("2026-05-31T00:07:51.000Z", "2026-05-30"),   # Pix das 21h07
    ("2026-09-24T21:42:18.000Z", "2026-09-24"),   # 18h42, mesmo dia
    ("2026-10-01T02:59:59.000Z", "2026-09-30"),   # vira o mês para trás
    ("2026-10-05T03:00:00.000Z", "2026-10-05"),   # meia-noite no Brasil
    ("2026-10-05T00:00:00.000Z", "2026-10-05"),   # data sem hora: já é o dia certo
    ("2026-10-05", "2026-10-05"),
    ("2026-10-05T22:30:00-03:00", "2026-10-05"),  # já com fuso do Brasil
    ("", ""),
    (None, ""),
    ("lixo", "lixo"),
])
def test_local_day(raw, expected):
    assert local_day(raw) == expected
