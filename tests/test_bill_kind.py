"""Trocar o tipo de uma conta cadastrada entre fixa e variável."""

import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import bills

POWER, LOAN = (f"00000000-0000-0000-0000-{n:012d}" for n in (1, 2))


class Query:
    def __init__(self, rows):
        self.rows, self.body, self.tests = rows, None, []

    def select(self, *_):
        return self

    def update(self, body):
        self.body = body
        return self

    def eq(self, key, value):
        self.tests.append(lambda row: str(row.get(key)) == str(value))
        return self

    def gte(self, key, value):
        self.tests.append(lambda row: str(row.get(key)) >= str(value))
        return self

    def execute(self):
        found = [row for row in self.rows if all(test(row) for test in self.tests)]
        for row in found:
            row.update(self.body or {})
        return type("Result", (), {"data": copy.deepcopy(found)})()


@pytest.fixture
def tables(monkeypatch):
    base = {"user_id": "me", "active": True, "amount_cents": None, "due_day": 9, "category_id": None, "match_keywords": []}
    data = {
        "bills": [{**base, "id": POWER, "name": "Conta de luz", "kind": "variable"},
                  {**base, "id": LOAN, "name": "Curso", "kind": "installment", "amount_cents": 45_000}],
        "bill_occurrences": [{"id": "o1", "user_id": "me", "bill_id": POWER, "status": "pending", "month": "2999-01-01",
                              "due_date": "2999-01-09", "expected_cents": 8_000}],
    }
    monkeypatch.setattr(bills, "supabase_client", type("Client", (), {"table": lambda self, name: Query(data[name])})())
    return data


@pytest.fixture
def client(tables):
    app = FastAPI()
    app.include_router(bills.router)
    app.dependency_overrides[bills._user_id] = lambda: "me"
    return TestClient(app)


def test_variable_becomes_fixed_with_a_value_and_the_next_months_follow(client, tables):
    answer = client.put(f"/v2/bills/{POWER}", json={"kind": "fixed", "amount_cents": 7_000})
    assert answer.status_code == 200 and answer.json()["kind"] == "fixed"
    assert tables["bill_occurrences"][0]["expected_cents"] == 7_000


def test_fixed_without_a_value_is_refused(client, tables):
    assert client.put(f"/v2/bills/{POWER}", json={"kind": "fixed"}).status_code == 422
    assert tables["bills"][0]["kind"] == "variable"


def test_installments_keep_their_kind(client, tables):
    assert client.put(f"/v2/bills/{LOAN}", json={"kind": "fixed", "amount_cents": 1}).status_code == 422
    # O app sempre manda o tipo junto: repetir o mesmo não é uma troca.
    assert client.put(f"/v2/bills/{LOAN}", json={"kind": "installment", "name": "Curso novo"}).json()["name"] == "Curso novo"
    assert tables["bills"][1]["kind"] == "installment"
