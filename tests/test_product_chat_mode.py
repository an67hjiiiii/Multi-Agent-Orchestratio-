from fastapi.testclient import TestClient

from app import main as main_module
from app.auth.store import AuthStore
from app.main import app


def _login_headers(tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "STORAGE_BACKEND", "file")
    monkeypatch.setattr(main_module, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "RUNS_DIR", str(tmp_path / "runs"))
    auth = AuthStore(tmp_path / "auth")
    user = auth.register(email="product-chat@example.test", password="long-enough-password")
    token, _ = auth.create_session(user["user_id"])
    app.state.auth_store = auth
    return {"Authorization": f"Bearer {token}"}


def test_product_greeting_is_persisted_without_retrieval_or_model_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m0")
    headers = _login_headers(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            headers=headers,
            json={"message": "hi", "product_mode": True},
        )
        assert response.status_code == 200
        run = response.json()
        conversation = client.get(
            f"/api/conversations/{run['conversation_id']}", headers=headers
        ).json()

    assert run["status"] == "COMPLETE"
    assert "Chào bạn!" in run["answer"]
    assert run["metrics"]["llm_calls"] == 0
    assert any(event["stage"] == "product_help_response" for event in run["events"])
    assert [message["role"] for message in conversation["messages"]] == ["USER", "ASSISTANT"]
    assert conversation["messages"][-1]["run_id"] == run["run_id"]


def test_product_mode_keeps_technical_no_evidence_grounded(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m0")
    headers = _login_headers(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            headers=headers,
            json={"message": "What is the project's production region?", "product_mode": True},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "NO_EVIDENCE"
    assert response.json()["metrics"]["llm_calls"] == 0


def test_research_mode_greeting_still_uses_the_grounded_baseline(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m0")
    headers = _login_headers(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.post("/api/chat", headers=headers, json={"message": "hi"})

    assert response.status_code == 200
    assert response.json()["status"] == "NO_EVIDENCE"
    assert not any(event["stage"] == "product_help_response" for event in response.json()["events"])


def test_product_mode_keeps_sprint3_planning_on_the_configured_m1_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    headers = _login_headers(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.post("/api/chat", headers=headers, json={
            "message": "What database is authoritative for product state?", "product_mode": True,
        })

    assert response.status_code == 200
    run = response.json()
    assert run["condition"] == "C"
    assert run["effective_config"]["flags"] == {"P": True, "N": True, "O": True}
    planning = next(event for event in run["events"] if event["stage"] == "planning_retrieval")
    assert planning["enabled"] is True
    assert any(event["stage"] == "validated_plan_handoff" for event in run["events"])


def test_product_chat_reuses_selected_conversation_and_isolates_new_and_foreign_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m0")
    monkeypatch.setattr(main_module, "STORAGE_BACKEND", "file")
    monkeypatch.setattr(main_module, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "RUNS_DIR", str(tmp_path / "runs"))
    auth = AuthStore(tmp_path / "auth")
    user_a = auth.register(email="chat-a@example.test", password="long-enough-password")
    user_b = auth.register(email="chat-b@example.test", password="long-enough-password")
    token_a, _ = auth.create_session(user_a["user_id"])
    token_b, _ = auth.create_session(user_b["user_id"])
    app.state.auth_store = auth
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    with TestClient(app) as client:
        first = client.post("/api/chat", headers=headers_a, json={
            "message": "What database is authoritative for product state?", "product_mode": True,
        }).json()
        first_followup = client.post("/api/chat", headers=headers_a, json={
            "message": "What framework is used for the backend?",
            "conversation_id": first["conversation_id"], "product_mode": True,
        }).json()
        fresh = client.post("/api/chat", headers=headers_a, json={
            "message": "What is documented in this separate conversation?", "product_mode": True,
        }).json()
        listed_b = client.get("/api/conversations", headers=headers_b).json()
        foreign_b = client.get(
            f"/api/conversations/{first['conversation_id']}", headers=headers_b
        )

    assert first_followup["conversation_id"] == first["conversation_id"]
    assert first_followup["conversation_context"]["message_count"] == 2
    assert fresh["conversation_id"] != first["conversation_id"]
    assert fresh["conversation_context"]["message_count"] == 0
    assert listed_b == []
    assert foreign_b.status_code == 404
