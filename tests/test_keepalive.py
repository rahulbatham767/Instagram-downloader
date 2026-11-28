import httpx
from fastapi.testclient import TestClient

from app import keepalive
from app.main import app


def test_healthz():
    client = TestClient(app)
    assert client.get("/healthz").json() == {"ok": True}
    assert client.head("/healthz").status_code == 200


def test_ping_requests_public_healthz(monkeypatch):
    seen = []

    def fake_get(url, **kwargs):
        seen.append(url)
        return httpx.Response(200, request=httpx.Request("GET", url))

    monkeypatch.setattr(keepalive, "BASE_URL", "https://example.onrender.com")
    monkeypatch.setattr(keepalive.httpx, "get", fake_get)
    assert keepalive.ping() is True
    assert seen == ["https://example.onrender.com/healthz"]
    assert keepalive.state["last_result"] == "ok"


def test_ping_failure_is_recorded_not_raised(monkeypatch):
    def fake_get(url, **kwargs):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(keepalive.httpx, "get", fake_get)
    assert keepalive.ping() is False
    assert keepalive.state["last_result"] == "failed: boom"
