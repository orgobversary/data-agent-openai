"""Operator-configured runtimes, remote compute and artifact persistence."""

import os
import re
import tomllib
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import make_runner, state_path
from .data import DATASET_ID, DataError
from .service import AgentRunner, Analysis, ScriptedRunner

MAX_ARTIFACT_BYTES = 1_048_576
ARTIFACT_KEY = re.compile(r"[0-9a-f]{32}\.json\Z")
JOB_ID = re.compile(r"[0-9a-f]{32}\Z")


class RuntimeProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    id: str
    label: str
    adapter: str
    model: str | None = None
    base_url: str | None = None
    key_env: str | None = None
    factory: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class BucketMount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bucket: str
    target: str = Field(pattern=r"^/(?:data|outputs)(?:/[a-zA-Z0-9_-]+)*$")
    read_only: bool = True


class JobTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    image: str = Field(min_length=1)
    command: list[str] = Field(min_length=1, max_length=32)
    flavor: str = "cpu-basic"
    timeout: int = Field(default=300, ge=30, le=3600)
    mounts: list[BucketMount] = Field(default_factory=list, max_length=8)


class Job(BaseModel):
    id: str
    template: str
    scope: str
    remote_id: str
    started_at: datetime
    status: str = "submitted"


class BucketConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    bucket: str | None = Field(default=None, pattern=r"^[\w.-]+/[\w.-]+$")
    token_env: str = "HF_TOKEN"
    adapter: str = "huggingface"
    label: str | None = None
    factory: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class ComputeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(min_length=1)
    token_env: str = "HF_TOKEN"
    adapter: str = "huggingface"
    factory: str | None = None
    options: dict[str, Any] = Field(default_factory=dict)


class DeskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime: list[RuntimeProfile] = Field(default_factory=list, max_length=20)
    job: list[JobTemplate] = Field(default_factory=list, max_length=20)
    compute: ComputeConfig | None = None
    bucket: list[BucketConfig] = Field(default_factory=list, max_length=10)


class ComputeBackend(Protocol):
    def start(self, template: JobTemplate, mounts: list[tuple[str, BucketMount]]) -> str: ...
    def status(self, remote_id: str) -> str: ...
    def cancel(self, remote_id: str) -> None: ...


class ArtifactStore(Protocol):
    def put(self, key: str, data: bytes) -> None: ...
    def keys(self) -> list[str]: ...
    def get(self, key: str, limit: int) -> bytes: ...


class LocalArtifacts:
    def __init__(self, directory: Path | str):
        self.directory = Path(directory)

    def put(self, key: str, data: bytes) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write(self.directory / key, data)

    def keys(self) -> list[str]:
        candidates = sorted(
            (path for path in self.directory.glob("*.json") if ARTIFACT_KEY.fullmatch(path.name)),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        return [path.name for path in candidates[:50]]

    def get(self, key: str, limit: int) -> bytes:
        try:
            with (self.directory / key).open("rb") as file:
                return file.read(limit + 1)
        except FileNotFoundError as exc:
            raise DataError("Artifact not found.") from exc


def _write(path: Path, contents: bytes) -> None:
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.touch(mode=0o600, exist_ok=False)
        temporary.write_bytes(contents)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _credential(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise DataError(f"Set the server environment variable {name}.")
    return value


def _factory(path: str | None, options: dict[str, Any], methods: tuple[str, ...]):
    module, _, name = (path or "").partition(":")
    if not module or not name:
        raise DataError("A Python adapter needs an installed module:factory.")
    try:
        adapter = getattr(import_module(module), name)(**options)
    except (ImportError, AttributeError, TypeError) as exc:
        raise DataError("The configured Python adapter could not be loaded.") from exc
    if any(not callable(getattr(adapter, method, None)) for method in methods):
        raise DataError("The Python adapter does not implement the selected contract.")
    return adapter


def _runtime(profile: RuntimeProfile) -> AgentRunner:
    if profile.adapter == "scripted":
        return ScriptedRunner()
    if profile.adapter == "python":
        runner = _factory(profile.factory, profile.options, ("run",))
        if getattr(runner, "mode", None) not in {"live", "scripted"}:
            raise DataError("The Python factory must return an AgentRunner with a mode.")
        return runner
    if not profile.model:
        raise DataError("The runtime needs a model ID.")
    try:
        if profile.adapter == "openai-agents":
            from .openai_runner import OpenAIAgentRunner

            return OpenAIAgentRunner(
                _credential(profile.key_env or "OPENAI_API_KEY"), profile.model
            )
        if profile.adapter == "chat-completions":
            from .compatible_runner import CompatibleRunner

            url = urlsplit(profile.base_url or "")
            if (
                not url.hostname
                or url.username
                or url.query
                or url.fragment
                or (
                    url.scheme != "https"
                    and not (
                        url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                    )
                )
            ):
                raise DataError("Use HTTPS for chat endpoints, or HTTP on loopback.")
            key = _credential(profile.key_env) if profile.key_env else None
            return CompatibleRunner(profile.base_url, profile.model, key)
    except ImportError as exc:
        raise DataError("Install the matching optional dependencies for this runtime.") from exc
    raise DataError("Unknown runtime adapter.")


class Desk:
    def __init__(self, directory: Path, config: DeskConfig):
        self.directory = directory
        self.runtimes = {entry.id: entry for entry in config.runtime}
        self.templates = {entry.id: entry for entry in config.job}
        self.buckets = {entry.id: entry for entry in config.bucket}
        self.compute = config.compute
        for entries, index, reserved in (
            (config.runtime, self.runtimes, "default"),
            (config.job, self.templates, ""),
            (config.bucket, self.buckets, "local"),
        ):
            if (
                len(entries) != len(index)
                or reserved in index
                or any(not DATASET_ID.fullmatch(key) for key in index)
            ):
                raise DataError("Desk configuration IDs must be unique, lowercase and unreserved.")
        if self.templates and not self.compute:
            raise DataError("Job templates require a configured compute namespace.")
        for bucket in config.bucket:
            if bucket.adapter not in {"huggingface", "python"}:
                raise DataError("Unknown bucket adapter.")
            if bucket.adapter == "huggingface" and not bucket.bucket:
                raise DataError("A Hugging Face bucket needs its namespace/name.")
        if self.compute and self.compute.adapter not in {"huggingface", "python"}:
            raise DataError("Unknown compute adapter.")
        for template in config.job:
            if any(
                mount.bucket not in self.buckets or not self.buckets[mount.bucket].bucket
                for mount in template.mounts
            ) or len({mount.target for mount in template.mounts}) != len(template.mounts):
                raise DataError("Job mounts need configured bucket IDs and unique paths.")

    @classmethod
    def from_env(cls):
        path = os.environ.get("DATA_AGENT_DESK")
        try:
            config = DeskConfig.model_validate(
                tomllib.loads(Path(path).read_text(encoding="utf-8")) if path else {}
            )
        except (OSError, ValueError) as exc:
            raise DataError("Check the operator's desk TOML configuration.") from exc
        return cls(state_path(), config)

    def describe(self) -> dict:
        return {
            "runtimes": [{"id": "default", "label": "Server default"}]
            + [
                {"id": item.id, "label": item.label, "adapter": item.adapter, "model": item.model}
                for item in self.runtimes.values()
            ],
            "jobs": [
                {
                    "id": item.id,
                    "label": item.label,
                    "image": item.image,
                    "flavor": item.flavor,
                    "timeout": item.timeout,
                    "mounts": [mount.model_dump() for mount in item.mounts],
                }
                for item in self.templates.values()
            ],
            "stores": [{"id": "local", "label": "Local workspace"}]
            + [
                {"id": item.id, "label": item.label or item.bucket or item.id}
                for item in self.buckets.values()
            ],
        }

    def runner(self, runtime_id: str) -> AgentRunner:
        if runtime_id == "default":
            return make_runner()
        profile = self.runtimes.get(runtime_id)
        if profile is None:
            raise DataError("Unknown runtime profile.")
        return _runtime(profile)

    def _backend(self) -> ComputeBackend:
        if self.compute is None:
            raise DataError("No remote compute backend is configured.")
        if self.compute.adapter == "python":
            return _factory(
                self.compute.factory, self.compute.options, ("start", "status", "cancel")
            )
        try:
            from .hub_adapters import HuggingFaceJobs
        except ImportError as exc:
            raise DataError("Install the hub extra for Hugging Face Jobs.") from exc
        return HuggingFaceJobs(_credential(self.compute.token_env), self.compute.namespace)

    def start_job(self, template_id: str) -> Job:
        template = self.templates.get(template_id)
        if template is None:
            raise DataError("Unknown job template.")
        backend = self._backend()
        directory = self.directory / "jobs"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        job = Job(
            id=uuid4().hex,
            template=template_id,
            scope=f"{self.compute.adapter}:{self.compute.namespace}",
            remote_id="",
            started_at=datetime.now(UTC),
            status="submitting",
        )
        path = directory / f"{job.id}.json"
        _write(path, job.model_dump_json().encode())
        try:
            mounts = [(self.buckets[mount.bucket].bucket, mount) for mount in template.mounts]
            job.remote_id = backend.start(template, mounts)
        except DataError:
            job.status = "submission-unconfirmed"
            _write(path, job.model_dump_json().encode())
            raise
        job.status = "submitted"
        _write(path, job.model_dump_json().encode())
        return job

    def jobs(self) -> list[Job]:
        paths = sorted(
            (
                path
                for path in (self.directory / "jobs").glob("*.json")
                if JOB_ID.fullmatch(path.stem)
            ),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        return [Job.model_validate_json(path.read_bytes()) for path in paths[:25]]

    def job(self, identifier: str, *, cancel: bool = False) -> Job:
        if not JOB_ID.fullmatch(identifier):
            raise DataError("Unknown desk job ID.")
        path = self.directory / "jobs" / f"{identifier}.json"
        try:
            job = Job.model_validate_json(path.read_bytes())
        except FileNotFoundError as exc:
            raise DataError("Unknown desk job ID.") from exc
        if not job.remote_id:
            return job
        if self.compute is None or f"{self.compute.adapter}:{self.compute.namespace}" != job.scope:
            raise DataError("Restore the job's configured compute namespace.")
        backend = self._backend()
        if cancel:
            backend.cancel(job.remote_id)
            job.status = "cancellation-requested"
        else:
            job.status = backend.status(job.remote_id)
        _write(path, job.model_dump_json().encode())
        return job

    def store(self, store_id: str) -> ArtifactStore:
        if store_id == "local":
            return LocalArtifacts(self.directory / "artifacts")
        config = self.buckets.get(store_id)
        if config is None:
            raise DataError("Unknown artifact store.")
        if config.adapter == "python":
            return _factory(config.factory, config.options, ("put", "keys", "get"))
        try:
            from .hub_adapters import HuggingFaceBucket
        except ImportError as exc:
            raise DataError("Install the hub extra for Hugging Face buckets.") from exc
        return HuggingFaceBucket(_credential(config.token_env), config.bucket)

    def save(self, store_id: str, analysis: Analysis) -> str:
        body = analysis.model_dump_json(indent=2).encode()
        if len(body) > MAX_ARTIFACT_BYTES:
            raise DataError("The analysis is too large to save.")
        key = f"{uuid4().hex}.json"
        self.store(store_id).put(key, body)
        return key

    def artifact(self, store_id: str, key: str) -> Analysis:
        if not ARTIFACT_KEY.fullmatch(key):
            raise DataError("Unknown artifact ID.")
        try:
            data = self.store(store_id).get(key, MAX_ARTIFACT_BYTES)
            if len(data) > MAX_ARTIFACT_BYTES:
                raise DataError("This artifact exceeds the download limit.")
            return Analysis.model_validate_json(data)
        except ValidationError as exc:
            raise DataError("The stored object is not a valid analysis export.") from exc
