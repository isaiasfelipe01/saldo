import uuid

from fastapi.testclient import TestClient

from app import auth, current

ANA, ITEM = str(uuid.uuid4()), str(uuid.uuid4())


class Table:
    def __init__(self, rows):
        self.rows, self.filters = rows, {}

    def table(self, name):
        assert name == "pluggy_connections"
        self.filters = {}
        return self

    def delete(self):
        return self

    def eq(self, column, value):
        self.filters[column] = value
        return self

    def execute(self):
        gone = [row for row in self.rows if all(row[k] == v for k, v in self.filters.items())]
        self.rows[:] = [row for row in self.rows if row not in gone]
        return type("Response", (), {"data": gone})()


def test_a_person_removes_only_their_own_bank(monkeypatch):
    rows = [{"user_id": ANA, "item_id": ITEM}]
    monkeypatch.setattr(current, "supabase_client", Table(rows))
    monkeypatch.setattr(current, "invalidate", lambda user_id: None)
    http = TestClient(current.app)
    try:
        current.app.dependency_overrides[auth.current_user_id] = lambda: str(uuid.uuid4())
        assert http.delete(f"/pluggy/connections/{ITEM}").status_code == 404 and len(rows) == 1
        current.app.dependency_overrides[auth.current_user_id] = lambda: ANA
        assert http.delete(f"/pluggy/connections/{ITEM}").status_code == 204 and rows == []
    finally:
        current.app.dependency_overrides.clear()


def test_removing_needs_login():
    assert TestClient(current.app).delete(f"/pluggy/connections/{ITEM}").status_code == 401
