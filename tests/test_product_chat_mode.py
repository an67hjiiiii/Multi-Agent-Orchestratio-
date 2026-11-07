from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app import main as main_module
from app.auth.store import AuthStore
from app.main import app


def _login_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("PROVIDER", "fake")
    monkeypatch.setattr(main_module, "STORAGE_BACKEND", "file")
    monkeypatch.setattr(main_module, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main_module, "RUNS_DIR", str(tmp_path / "runs"))
    auth = AuthStore(tmp_path / "auth")
    user = auth.register(email="product-chat@example.test", password="long-enough-password")
    token, _ = auth.create_session(user["user_id"])
    app.state.auth_store = auth
    return {"Authorization": f"Bearer {token}"}


def _capture_pipeline(monkeypatch):
    run = AsyncMock(return_value={
        "run_id": "run_test_boundary",
        "status": "COMPLETE",
        "answer": "ok",
        "effective_config": {},
        "metrics": {},
        "events": [],
    })
    monkeypatch.setattr(
        main_module, "owner_pipeline", lambda *_args: SimpleNamespace(run=run)
    )
    return run


def test_product_mode_rejects_client_research_condition_or_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    headers = _login_headers(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PROVIDER", "ollama")
    run = _capture_pipeline(monkeypatch)

    with TestClient(app) as client:
        condition_response = client.post("/api/chat", headers=headers, json={
            "message": "Question", "product_mode": True, "condition": "A",
        })
        provider_response = client.post("/api/chat", headers=headers, json={
            "message": "Question", "product_mode": True, "provider": "fake",
        })

    assert condition_response.status_code == 400
    assert provider_response.status_code == 400
    assert condition_response.json()["detail"] == "RESEARCH_CONTROLS_NOT_AVAILABLE_IN_PRODUCT_MODE"
    assert provider_response.json()["detail"] == "RESEARCH_CONTROLS_NOT_AVAILABLE_IN_PRODUCT_MODE"
    run.assert_not_awaited()


def test_product_mode_fails_closed_when_real_provider_is_not_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    headers = _login_headers(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("PROVIDER", raising=False)
    run = _capture_pipeline(monkeypatch)

    with TestClient(app) as client:
        missing_provider = client.post("/api/chat", headers=headers, json={
            "message": "Question", "product_mode": True,
        })
        monkeypatch.setenv("PROVIDER", "fake")
        fake_provider = client.post("/api/chat", headers=headers, json={
            "message": "Question", "product_mode": True,
        })

    for response in (missing_provider, fake_provider):
        assert response.status_code == 503
        assert response.json()["detail"] == "PRODUCT_PROVIDER_NOT_CONFIGURED: set PROVIDER=ollama"
    run.assert_not_awaited()


def test_product_mode_uses_server_condition_and_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PROVIDER", "ollama")
    monkeypatch.setenv("PRODUCT_CONDITION", "B")
    headers = _login_headers(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PROVIDER", "ollama")
    run = _capture_pipeline(monkeypatch)

    with TestClient(app) as client:
        response = client.post("/api/chat", headers=headers, json={
            "message": "Question", "product_mode": True,
        })

    assert response.status_code == 200
    assert run.await_args.args[:3] == ("Question", "B", "ollama")
    assert run.await_args.kwargs["product_mode"] is True


def test_research_mode_keeps_explicit_condition_and_provider_controls(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PROVIDER", "ollama")
    headers = _login_headers(tmp_path, monkeypatch)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PROVIDER", "ollama")
    run = _capture_pipeline(monkeypatch)

    with TestClient(app) as client:
        response = client.post("/api/chat", headers=headers, json={
            "message": "Question", "condition": "B", "provider": "fake",
        })

    assert response.status_code == 200
    assert run.await_args.args[:3] == ("Question", "B", "fake")
    assert run.await_args.kwargs["product_mode"] is False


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


def test_complex_product_mode_keeps_sprint3_planning_on_the_configured_m1_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("IMPLEMENTATION_PROFILE", "m1")
    headers = _login_headers(tmp_path, monkeypatch)

    with TestClient(app) as client:
        response = client.post("/api/chat", headers=headers, json={
            "message": (
                "Review the API architecture, database and security design, identify risks, "
                "and produce a dependency-aware implementation plan."
            ),
            "product_mode": True,
        })

    assert response.status_code == 200
    run = response.json()
    assert run["condition"] == "C"
    assert run["effective_config"]["flags"] == {"P": True, "N": True, "O": True}
    planning = next(event for event in run["events"] if event["stage"] == "planning_retrieval")
    assert planning["enabled"] is True
    assert any(event["stage"] == "validated_plan_handoff" for event in run["events"])


def test_product_chat_reuses_selected_conversation_and_isolates_new_and_foreign_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("PROVIDER", "fake")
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
