"""Operator settings shared by the command line and web entry points."""

import os
from pathlib import Path

from .data import DataError
from .service import AgentRunner, ScriptedRunner


def state_path() -> Path:
    return Path(os.environ.get("DATA_AGENT_STATE_DIR", ".data-agent")).resolve()


def sources_path() -> Path | None:
    value = os.environ.get("DATA_AGENT_SOURCES")
    return Path(value).resolve() if value else None


def make_runner() -> AgentRunner:
    mode = os.environ.get("DATA_AGENT_MODE", "scripted").lower()
    if mode == "scripted":
        return ScriptedRunner()
    if mode != "live":
        raise DataError("Set DATA_AGENT_MODE to scripted or live.")
    key, model = os.environ.get("OPENAI_API_KEY"), os.environ.get("OPENAI_MODEL")
    if not key or not model:
        raise DataError("Live mode requires server-side OPENAI_API_KEY and OPENAI_MODEL.")
    try:
        from .openai_runner import OpenAIAgentRunner
    except ImportError as exc:
        raise DataError("Install the openai extra for live analysis.") from exc
    return OpenAIAgentRunner(key, model)
