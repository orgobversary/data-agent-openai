import asyncio
import json
from types import SimpleNamespace

import httpx
from fastapi.testclient import TestClient

from data_agent.compatible_runner import CompatibleRunner
from data_agent.desk import BucketMount, Desk, JobTemplate
from data_agent.hub_adapters import HuggingFaceBucket, HuggingFaceJobs
from data_agent.service import Analyst, load_sample
from data_agent.web import create_app


def test_direct_chat_runtime_uses_structured_query(tmp_path, monkeypatch):
    calls = []
    original_client = httpx.AsyncClient

    def complete(request):
        assert request.url.path == "/v1/chat/completions"
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["model"] == "configured-model"
        if len(calls) == 1:
            message = {
                "tool_calls": [
                    {
                        "id": "call",
                        "type": "function",
                        "function": {
                            "name": "read_data",
                            "arguments": json.dumps(
                                {
                                    "table": "data",
                                    "metrics": [{"operation": "count"}],
                                }
                            ),
                        },
                    }
                ]
            }
        else:
            assert json.loads(payload["messages"][-1]["content"])["rows"] == [[3]]
            message = {"content": json.dumps({"status": "answered", "answer": "Three rows."})}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(complete),
            **kwargs,
        ),
    )
    result = asyncio.run(
        Analyst(
            CompatibleRunner(
                "https://model.example/v1",
                "configured-model",
                None,
            )
        ).analyze(load_sample(tmp_path), "Count rows.")
    )
    assert result.answer == "Three rows."
    assert result.evidence[0].rows == [[3]]


def test_hub_adapters_map_installed_sdk_methods():
    uploaded = {}
    remote = []

    class FakeHub:
        def run_job(self, *, volumes, **kwargs):
            assert kwargs["flavor"] == "cpu-basic"
            assert kwargs["command"] == ["python", "--version"]
            assert volumes[0].read_only and volumes[0].source == "owner/data"
            return SimpleNamespace(id="remote-job")

        def inspect_job(self, *, job_id, namespace):
            assert job_id == "remote-job" and namespace == "owner"
            return SimpleNamespace(status=SimpleNamespace(stage="RUNNING"))

        def cancel_job(self, *, job_id, namespace):
            remote.append((job_id, namespace))

        def batch_bucket_files(self, bucket_id, *, add):
            assert bucket_id == "owner/data"
            for contents, path in add:
                uploaded[path] = contents

        def list_bucket_tree(self, bucket_id, prefix):
            assert bucket_id == "owner/data" and prefix == "desk"
            return (SimpleNamespace(type="file", path=path) for path in uploaded)

        def get_bucket_paths_info(self, bucket_id, *, paths):
            return (SimpleNamespace(path=path, size=len(uploaded[path])) for path in paths)

        def download_bucket_files(self, bucket_id, *, files, raise_on_missing_files):
            assert raise_on_missing_files
            for file, destination in files:
                destination.write_bytes(uploaded[file.path])

    compute = HuggingFaceJobs("test-token", "owner")
    compute.api = FakeHub()
    template = JobTemplate(
        id="check", label="Check", image="python", command=["python", "--version"]
    )
    identifier = compute.start(
        template, [("owner/data", BucketMount(bucket="data", target="/data"))]
    )
    assert identifier == "remote-job" and compute.status(identifier) == "RUNNING"
    compute.cancel(identifier)
    assert remote == [("remote-job", "owner")]

    store = HuggingFaceBucket("test-token", "owner/data")
    store.api = FakeHub()
    store.put("test.json", b"test")
    assert store.keys() == ["test.json"]
    assert store.get("test.json", 5) == b"test"


def test_desk_endpoints_and_restart_persistence(tmp_path, monkeypatch):
    config = tmp_path / "desk.toml"
    config.write_text("""
[[runtime]]
id = "alternate"
label = "Alternate SDK"
adapter = "python"
factory = "data_agent.service:ScriptedRunner"

[compute]
namespace = "owner"

[[job]]
id = "check"
label = "Check"
image = "python"
command = ["python", "--version"]
""")
    monkeypatch.setenv("DATA_AGENT_DESK", str(config))
    monkeypatch.setenv("DATA_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_AGENT_MODE", "scripted")
    monkeypatch.setenv("DATA_AGENT_PROFILE", "local")
    launched = []

    class Compute:
        def start(self, template, mounts):
            launched.append(template.id)
            assert mounts == []
            return "provider-handle"

        def status(self, remote_id):
            assert remote_id == "provider-handle"
            return "running"

        def cancel(self, remote_id):
            assert remote_id == "provider-handle"

    monkeypatch.setattr(Desk, "_backend", lambda self: Compute())
    with TestClient(create_app(), base_url="http://localhost") as client:
        assert client.get("/api/v1/desk").json()["runtimes"][1]["id"] == "alternate"
        request = {
            "dataset_id": "sample",
            "question": "What is the total quantity?",
            "runtime_id": "alternate",
        }
        analysis = client.post("/api/v1/analyze", json=request).json()
        assert analysis["evidence"][0]["rows"] == [[5]]
        assert client.post("/api/v1/jobs", json={"template": "check"}).status_code == 422
        assert not launched
        job = client.post("/api/v1/jobs", json={"template": "check", "confirm": True}).json()
        assert launched == ["check"]
        saved = client.post("/api/v1/artifacts/local", json=analysis).json()["key"]

    with TestClient(create_app(), base_url="http://localhost") as client:
        record = client.get("/api/v1/jobs").json()[0]
        assert record["id"] == job["id"]
        assert client.get(f"/api/v1/jobs/{record['id']}").json()["status"] == "running"
        assert (
            client.post(f"/api/v1/jobs/{record['id']}/cancel").json()["status"]
            == "cancellation-requested"
        )
        assert client.get("/api/v1/artifacts/local").json() == {"keys": [saved]}
        assert client.get(f"/api/v1/artifacts/local/{saved}").json() == analysis


def test_hosted_does_not_load_or_expose_desk_connections(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_AGENT_DESK", "/missing")
    monkeypatch.setenv("DATA_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_AGENT_MODE", "scripted")
    monkeypatch.setenv("DATA_AGENT_PROFILE", "hosted")
    monkeypatch.setenv("DATA_AGENT_PUBLIC_ORIGIN", "https://demo.example")
    monkeypatch.setenv("CHATKIT_DOMAIN_KEY", "domain_pk_test")
    with TestClient(create_app(), base_url="https://demo.example") as client:
        for path in ("/api/v1/desk", "/api/v1/jobs", "/api/v1/artifacts/local"):
            assert client.get(path).status_code == 404
        assert (
            client.post(
                "/api/v1/analyze",
                json={
                    "dataset_id": "sample",
                    "question": "Preview",
                    "runtime_id": "external",
                },
            ).status_code
            == 404
        )


def test_custom_storage_binding(tmp_path, monkeypatch):
    config = tmp_path / "desk.toml"
    config.write_text(f"""
[[bucket]]
id = "archive"
adapter = "python"
factory = "data_agent.desk:LocalArtifacts"
options = {{directory = "{tmp_path / "archive"}"}}
""")
    monkeypatch.setenv("DATA_AGENT_DESK", str(config))
    desk = Desk.from_env()
    store = desk.store("archive")
    key = "1" * 32 + ".json"
    store.put(key, b"{}")
    assert store.keys() == [key]
    assert store.get(key, 5) == b"{}"
