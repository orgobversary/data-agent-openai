import asyncio
import json

import httpx2
from openai import AsyncOpenAI

from data_agent.openai_runner import OpenAIAgentRunner
from data_agent.service import Analyst, load_sample


def test_real_sdk_runs_function_tool_and_returns_evidence(tmp_path, monkeypatch):
    calls = []

    def mock_provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert request.url.path == "/v1/responses"
        if len(calls) == 1:
            assert payload["tools"][0]["name"] == "read_data"
            output = [
                {
                    "type": "function_call",
                    "id": "fc_demo",
                    "call_id": "call_demo",
                    "name": "read_data",
                    "status": "completed",
                    "arguments": json.dumps(
                        {
                            "plan": {
                                "table": "data",
                                "metrics": [{"operation": "sum", "column": "quantity"}],
                            }
                        }
                    ),
                }
            ]
        else:
            tool_output = next(
                item for item in payload["input"] if item.get("type") == "function_call_output"
            )
            assert json.loads(tool_output["output"])["rows"] == [[5]]
            output = [
                {
                    "type": "message",
                    "id": "msg_demo",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "annotations": [],
                            "text": json.dumps(
                                {
                                    "status": "answered",
                                    "answer": "Total quantity is 5.",
                                }
                            ),
                        }
                    ],
                }
            ]
        return httpx2.Response(
            200,
            json={
                "object": "response",
                "id": f"resp_{len(calls)}",
                "created_at": 0,
                "status": "completed",
                "output": output,
                "model": "test-model",
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 8,
                    "total_tokens": 20,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    async def analyze():
        async with (
            httpx2.AsyncClient(transport=httpx2.MockTransport(mock_provider)) as transport,
            AsyncOpenAI(api_key="test-key", http_client=transport) as client,
        ):
            monkeypatch.setattr("data_agent.openai_runner.AsyncOpenAI", lambda **kwargs: client)
            runner = OpenAIAgentRunner("test-key", "test-model")
            return await Analyst(runner).analyze(load_sample(tmp_path), "Total quantity?")

    result = asyncio.run(analyze())
    assert result.mode == "live"
    assert result.status == "answered"
    assert result.evidence[0].rows == [[5]]
    assert len(calls) == 2
