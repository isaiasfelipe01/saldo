"""Limite de gasto por categoria: define, muda e tira; recusa o que não é gasto."""

import copy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import dashboard

FOOD, DELIVERY, SALARY, INVEST, OTHERS = (f"00000000-0000-0000-0000-{n:012d}" for n in range(1, 6))


class FakeTable:
    """Só o que a rota usa: update com filtros de igualdade."""

    def __init__(self, store):
        self.store, self.body, self.filters = store, None, []

    def update(self, body):
        self.body = body
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def execute(self):
        if self.store["error"]:
            raise RuntimeError(self.store["error"])
        for row in self.store["rows"]:
            if all(str(row.get(key)) == str(value) for key, value in self.filters):
                row.update(self.body)


@pytest.fixture
def store(monkeypatch):
    rows = [
        {"id": FOOD, "user_id": "me", "name": "Alimentação", "type": "expense", "living_cost": True},
        {"id": DELIVERY, "user_id": "me", "name": "Alimentação / Delivery", "type": "expense"},
        {"id": SALARY, "user_id": "me", "name": "Salário", "type": "income"},
        {"id": INVEST, "user_id": "me", "name": "Investimentos", "type": "expense"},
        {"id": OTHERS, "user_id": "someone-else", "name": "Lazer", "type": "expense"},
    ]
    data = {"rows": rows, "error": None}
    monkeypatch.setattr(dashboard, "_rows",
                        lambda table, user: [copy.deepcopy(row) for row in data["rows"] if row["user_id"] == user])
    client = type("Client", (), {"table": lambda self, name: FakeTable(data)})()
    monkeypatch.setattr(dashboard, "supabase_client", client)
    return data


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(dashboard.router)
    app.dependency_overrides[dashboard._user_id] = lambda: "me"
    return TestClient(app)


def limit_of(store, category_id):
    return next(row for row in store["rows"] if row["id"] == category_id).get("monthly_limit_cents")


def put(client, category_id, body):
    return client.put(f"/v2/categories/{category_id}/limit", json=body)


def test_sets_changes_and_removes_the_limit(client, store):
    answer = put(client, FOOD, {"monthly_limit_cents": 120000})
    assert answer.status_code == 200
    assert [row["name"] for row in answer.json()] == ["Alimentação", "Alimentação / Delivery", "Investimentos", "Salário"]
    assert answer.json()[0]["monthly_limit_cents"] == 120000
    assert put(client, FOOD, {"monthly_limit_cents": 90000}).json()[0]["monthly_limit_cents"] == 90000
    assert put(client, FOOD, {"monthly_limit_cents": None}).json()[0]["monthly_limit_cents"] is None


def test_a_main_category_limit_does_not_touch_its_subcategories(client, store):
    put(client, DELIVERY, {"monthly_limit_cents": 30000})
    put(client, FOOD, {"monthly_limit_cents": 120000})
    assert (limit_of(store, FOOD), limit_of(store, DELIVERY)) == (120000, 30000)
    assert store["rows"][0]["living_cost"] is True


@pytest.mark.parametrize("body", [{"monthly_limit_cents": 0}, {"monthly_limit_cents": -5}, {}, {"monthly_limit_cents": "abc"}])
def test_refuses_values_that_are_not_a_limit(client, store, body):
    assert put(client, FOOD, body).status_code == 422
    assert limit_of(store, FOOD) is None


@pytest.mark.parametrize("category_id,status", [(SALARY, 422), (INVEST, 422), (OTHERS, 404)])
def test_refuses_income_non_spending_and_other_peoples_categories(client, store, category_id, status):
    assert put(client, category_id, {"monthly_limit_cents": 1000}).status_code == status
    assert limit_of(store, category_id) is None


def test_explains_when_the_database_has_no_limit_column_yet(client, store):
    store["error"] = "{'code': 'PGRST204', 'message': \"Could not find the 'monthly_limit_cents' column of 'categories'\"}"
    answer = put(client, FOOD, {"monthly_limit_cents": 1000})
    assert answer.status_code == 503
    assert "supabase_category_limit.sql" in answer.json()["detail"]
