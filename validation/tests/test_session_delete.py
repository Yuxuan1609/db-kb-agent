from __future__ import annotations

from core.session import SessionStore
from core.web_api import create_app
from fastapi.testclient import TestClient


def test_close_session_updates_status_and_clears_runtime(tmp_path, monkeypatch):
    store = SessionStore(db_path=tmp_path / "close.db")
    session_id = store.create_session("close-regression")["id"]
    cleared = []
    monkeypatch.setattr(
        SessionStore,
        "_clear_session_runtime",
        staticmethod(cleared.append),
    )

    store.close_session(session_id)

    session = store.get_session(session_id)
    assert session["status"] == "closed"
    assert session["closed_at"]
    assert cleared == [session_id]
    store.close()


def test_delete_session_removes_row_and_clears_runtime(tmp_path, monkeypatch):
    store = SessionStore(db_path=tmp_path / "delete.db")
    session_id = store.create_session("delete-regression")["id"]
    cleared = []
    monkeypatch.setattr(
        SessionStore,
        "_clear_session_runtime",
        staticmethod(cleared.append),
    )

    store.delete_session(session_id)

    assert store.get_session(session_id) is None
    assert store._conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()[0] == 0
    assert cleared == [session_id]
    store.close()


class _DeleteService:
    def __init__(self):
        self.unbound = []

    def unbind_if_active(self, session_id):
        self.unbound.append(session_id)


def test_web_delete_session_unbinds_and_deletes(tmp_path, monkeypatch):
    store = SessionStore(db_path=tmp_path / "web-delete.db")
    session_id = store.create_session("web-delete-regression")["id"]
    service = _DeleteService()
    monkeypatch.setattr("core.web_api._get_store", lambda: store)
    monkeypatch.setattr("core.web_api._get_service", lambda: service)
    monkeypatch.setattr(
        SessionStore,
        "_clear_session_runtime",
        staticmethod(lambda session_id: None),
    )
    client = TestClient(create_app())

    deleted = client.delete(f"/api/sessions/{session_id}")

    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}
    assert service.unbound == [session_id]
    assert store.get_session(session_id) is None
    assert client.delete(f"/api/sessions/{session_id}").status_code == 404
    store.close()
