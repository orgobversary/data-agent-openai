import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from data_agent.service import SAMPLE_PROMPTS, Mode, Reply
from data_agent.web import DailyBudget, create_app


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_PROFILE", "local")
    monkeypatch.setenv("DATA_AGENT_MODE", "scripted")
    monkeypatch.setenv("DATA_AGENT_STATE_DIR", str(tmp_path))
    return create_app()


def input_text(question):
    return {
        "content": [{"type": "input_text", "text": question}],
        "attachments": [],
        "inference_options": {},
    }


def chat_events(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


def test_chatkit_evidence_matches_json_and_accepts_follow_up(local):
    with TestClient(local, base_url="http://localhost") as client:
        response = client.post(
            "/api/v1/analyze", json={"dataset_id": "sample", "question": SAMPLE_PROMPTS[2]}
        )
        assert response.status_code == 200
        expected = response.json()
        created = chat_events(
            client.post(
                "/chatkit",
                json={
                    "type": "threads.create",
                    "params": {"input": input_text(SAMPLE_PROMPTS[2])},
                },
            )
        )
        thread = next(
            event["thread"]["id"] for event in created if event["type"] == "thread.created"
        )
        effect = next(event["data"] for event in created if event["type"] == "client_effect")
        assert effect["evidence"] == expected["evidence"]
        followup = chat_events(
            client.post(
                "/chatkit",
                json={
                    "type": "threads.add_user_message",
                    "params": {
                        "input": input_text("And by category?"),
                        "thread_id": thread,
                    },
                },
            )
        )
        assert (
            next(event["data"] for event in followup if event["type"] == "client_effect")[
                "evidence"
            ]
            == expected["evidence"]
        )
        original = client.cookies
        client.cookies = {}
        assert (
            client.post(
                "/chatkit",
                json={
                    "type": "threads.get_by_id",
                    "params": {"thread_id": thread},
                },
            ).status_code
            == 404
        )
        client.cookies = original
        assert client.post("/api/v1/session/reset").status_code == 204


def test_upload_is_session_scoped_and_reset_removes_access(local):
    with TestClient(local, base_url="http://localhost") as client:
        assert (
            client.post(
                "/api/v1/datasets/import", headers={"Origin": "https://other.example"}
            ).status_code
            == 403
        )
        response = client.post("/api/v1/datasets/import", content=b"kind,amount\na,2\n")
        dataset = response.json()["id"]
        request = {"dataset_id": dataset, "question": "Show a preview"}
        assert response.status_code == 201
        assert client.post("/api/v1/analyze", json=request).json()["evidence"][0]["rows"] == [
            ["a", 2]
        ]
        cookies = client.cookies
        client.cookies = {}
        assert client.post("/api/v1/analyze", json=request).status_code == 404
        client.cookies = cookies
        assert client.post("/api/v1/session/reset").status_code == 204
        assert client.post("/api/v1/analyze", json=request).status_code == 404
        assert client.post("/api/v1/analyze", content=b"a" * 99_000).status_code == 413


def test_hosted_falls_back_after_cap_and_excludes_local_sources(tmp_path, monkeypatch):
    class LiveRunner:
        mode: Mode = "live"

        async def run(self, question, history, tables, query):
            return Reply(status="unavailable", answer="Provider unavailable.")

    monkeypatch.setattr("data_agent.web.make_runner", LiveRunner)
    monkeypatch.setenv("DATA_AGENT_PROFILE", "hosted")
    monkeypatch.setenv("DATA_AGENT_PUBLIC_ORIGIN", "https://demo.example")
    monkeypatch.setenv("CHATKIT_DOMAIN_KEY", "domain_pk_test")
    monkeypatch.setenv("DATA_AGENT_DAILY_RUNS", "1")
    monkeypatch.setenv("DATA_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_AGENT_SOURCES", "/intentionally/missing")
    with TestClient(create_app(), base_url="https://demo.example") as client:
        datasets = client.get("/api/v1/datasets").json()
        assert [dataset["id"] for dataset in datasets["datasets"]] == ["sample"]
        assert client.post("/api/v1/datasets/import", content=b"a\n1\n").status_code == 404
        assert client.get("/healthz", headers={"Host": "other.example"}).status_code == 403
        question = {"dataset_id": "sample", "question": SAMPLE_PROMPTS[0]}
        for _ in range(2):
            result = client.post("/api/v1/analyze", json=question).json()
            assert result["mode"] == "scripted" and result["evidence"][0]["rows"] == [[3]]
    assert (tmp_path / "demo-budget.sqlite3").exists()
    assert not DailyBudget(tmp_path, 1).admit()


def test_hosted_daily_cap_is_atomic(tmp_path):
    budget = DailyBudget(tmp_path, 3)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(lambda _: budget.admit(), range(12))) == 3
