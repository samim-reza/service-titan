"""The server starts, the password gate holds, and a call can't start without a proper start message."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app.config

    monkeypatch.setenv("APP_PASSWORD", "test-pass")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    app.config.get_settings.cache_clear()
    import app.main

    importlib.reload(app.main)
    with TestClient(app.main.app) as test_client:
        yield test_client
    app.config.get_settings.cache_clear()


def test_password_gate(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/static/style.css").status_code == 200  # the login page needs it
    assert client.get("/api/agents").status_code == 401
    page = client.get("/", follow_redirects=False)
    assert page.status_code == 303 and page.headers["location"] == "/login"
    assert client.post("/login", data={"password": "nope"}).status_code == 401
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/media") as ws:
            ws.receive_text()
    assert client.post("/login", data={"password": "test-pass"}, follow_redirects=False).status_code == 303
    agents = client.get("/api/agents").json()
    assert [a["name"] for a in agents] == ["Sarah"]
    assert client.get("/api/config").json()["campaigns"][0]["key"] == "free_estimate"


def test_agents_api_and_a_bad_start(client: TestClient) -> None:
    client.post("/login", data={"password": "test-pass"})
    created = client.post("/api/agents", json={"name": "Mike", "voice": "aura-2-orion-en", "campaigns": ["furnace_tune_up"]})
    assert created.status_code == 201
    assert client.post("/api/agents", json={"name": "", "voice": "aura-2-orion-en", "campaigns": []}).status_code == 422
    agent_id = created.json()["id"]
    assert client.patch(f"/api/agents/{agent_id}", json={"active": False}).json()["active"] is False
    assert client.delete(f"/api/agents/{agent_id}").status_code == 204
    with client.websocket_connect("/media") as ws:
        ws.send_text('{"event": "media"}')
        assert '"error"' in ws.receive_text()
