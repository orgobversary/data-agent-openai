"""Same-origin HTTP API, browser sessions and the hosted sample profile."""

import asyncio
import json
import os
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_urlsafe
from shutil import rmtree
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

from chatkit.server import StreamingResult
from chatkit.store import NotFoundError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .chat import AnalystChat, ChatContext, ThreadStore
from .config import make_runner, sources_path, state_path
from .data import MAX_CSV_BYTES, DataError, Dataset, configured_sources, file_sources, import_csv
from .desk import MAX_ARTIFACT_BYTES, Desk
from .service import (
    MAX_HISTORY,
    MAX_QUESTION,
    SAMPLE_PROMPTS,
    Analysis,
    Analyst,
    ScriptedRunner,
    Turn,
    load_sample,
)

COOKIE = "data_agent_session"
LOCAL_ORIGIN = re.compile(r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?\Z")
IDLE_SECONDS = 45 * 60
MAX_SESSIONS = 64
MAX_IMPORTS = 5
MAX_CHAT_BYTES = 32_768
MAX_ANALYZE_BYTES = 96 * 1024


class AnalyzeRequest(BaseModel):
    dataset_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=1, max_length=MAX_QUESTION)
    history: list[Turn] = Field(default_factory=list, max_length=MAX_HISTORY)
    runtime_id: str = Field(default="default", min_length=1, max_length=64)


@dataclass
class Session:
    token: str
    last_used: float
    imports: dict[str, Dataset] = field(default_factory=dict)
    chats: dict[tuple[str, str], AnalystChat] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class DailyBudget:
    """Atomically admit runs across restarts using a separate SQLite file."""

    def __init__(self, directory: Path, limit: int):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "demo-budget.sqlite3"
        self.limit = limit
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS budget (day TEXT PRIMARY KEY, used INTEGER NOT NULL)"
            )

    def admit(self) -> bool:
        if self.limit <= 0:
            return False
        today = datetime.now(UTC).date().isoformat()
        try:
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                cursor = db.execute(
                    "INSERT INTO budget VALUES (?, 1) ON CONFLICT(day) "
                    "DO UPDATE SET used = used + 1 WHERE used < ?",
                    (today, self.limit),
                )
                return cursor.rowcount == 1
        except sqlite3.Error:
            return False


async def _body(request: Request, limit: int) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Request body exceeds the size limit.")
        body.extend(chunk)
    return bytes(body)


def create_app() -> FastAPI:
    profile = os.environ.get("DATA_AGENT_PROFILE", "local")
    origin = os.environ.get("DATA_AGENT_PUBLIC_ORIGIN", "").rstrip("/")
    if profile not in {"local", "hosted"}:
        raise DataError("DATA_AGENT_PROFILE must be local or hosted.")
    hosted = profile == "hosted"
    public_url = urlsplit(origin)
    if hosted and (
        public_url.scheme != "https"
        or not public_url.hostname
        or public_url.path
        or public_url.query
        or public_url.fragment
        or public_url.username
    ):
        raise DataError("Hosted mode requires a canonical HTTPS DATA_AGENT_PUBLIC_ORIGIN.")

    local_sources = (
        {}
        if hosted
        else {
            **file_sources(state_path() / "imports"),
            **configured_sources(sources_path()),
        }
    )
    chosen = Analyst(make_runner())
    desk = None if hosted else Desk.from_env()
    runtimes = {"default": chosen}
    scripted = Analyst(ScriptedRunner())
    domain_key = os.environ.get(
        "CHATKIT_DOMAIN_KEY", "domain_pk_localhost_dev" if not hosted else ""
    )
    if hosted and not domain_key:
        raise DataError("Hosted mode requires a CHATKIT_DOMAIN_KEY for the public origin.")
    budget = (
        DailyBudget(state_path(), int(os.environ.get("DATA_AGENT_DAILY_RUNS", "100")))
        if hosted
        else None
    )
    capacity = asyncio.Semaphore(4)
    sessions: dict[str, Session] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with TemporaryDirectory(prefix="data-agent-web-") as scratch:
            directory = Path(scratch)
            app.state.directory = directory
            app.state.sample = load_sample(directory)
            yield
            sessions.clear()

    app = FastAPI(
        title="Data Agent", version="1.0", lifespan=lifespan, docs_url=None if hosted else "/docs"
    )

    def allowed_request(request: Request) -> bool:
        hosts = request.headers.getlist("host")
        if len(hosts) != 1:
            return False
        supplied_origin = request.headers.getlist("origin")
        expected = origin if hosted else f"http://{hosts[0]}"
        if hosted and hosts[0] != public_url.netloc:
            return False
        if not hosted and not LOCAL_ORIGIN.fullmatch(expected):
            return False
        if supplied_origin and supplied_origin != [expected]:
            return False
        return request.headers.get("sec-fetch-site") in {None, "same-origin", "none"}

    @app.middleware("http")
    async def same_origin(request, call_next):
        if not allowed_request(request):
            return JSONResponse(
                {"detail": "Use the application's configured origin."}, status_code=403
            )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith(("/api/", "/chatkit")):
            response.headers["Cache-Control"] = "no-store"
        return response

    def session_for(request: Request) -> Session:
        now = monotonic()
        for token, state in list(sessions.items()):
            if not state.lock.locked() and now - state.last_used > IDLE_SECONDS:
                sessions.pop(token)
                rmtree(app.state.directory / token, ignore_errors=True)
        token = request.cookies.get(COOKIE, "")
        session = sessions.get(token)
        if session is not None:
            session.last_used = now
            return session
        if len(sessions) >= MAX_SESSIONS:
            raise HTTPException(503, "The demo is busy. Try again shortly.")
        session = Session(token_urlsafe(24), now)
        sessions[session.token] = session
        return session

    def set_session_cookie(response: Response, session: Session) -> None:
        response.set_cookie(COOKIE, session.token, httponly=True, secure=hosted, samesite="strict")

    def catalog(session: Session) -> dict[str, Dataset]:
        return {"sample": app.state.sample, **local_sources, **session.imports}

    def find_dataset(session: Session, name: str) -> Dataset:
        dataset = catalog(session).get(name)
        if dataset is None:
            raise HTTPException(404, "Dataset not found.")
        return dataset

    def require_desk() -> Desk:
        if desk is None:
            raise HTTPException(404, "Desk connections are available in the local app.")
        return desk

    async def run(
        dataset: Dataset, question: str, history: list[Turn], runtime_id: str = "default"
    ) -> Analysis:
        if runtime_id != "default":
            active = require_desk()
            if runtime_id not in runtimes:
                runtimes[runtime_id] = Analyst(active.runner(runtime_id))
            return await runtimes[runtime_id].analyze(dataset, question, history)
        if not hosted or chosen.runner.mode == "scripted":
            return await chosen.analyze(dataset, question, history)
        if capacity.locked():
            return await scripted.analyze(dataset, question, history)
        async with capacity:
            if await asyncio.to_thread(budget.admit):
                result = await chosen.analyze(dataset, question, history)
                if result.status != "unavailable":
                    return result
        return await scripted.analyze(dataset, question, history)

    @app.exception_handler(DataError)
    async def data_error(request: Request, exc: DataError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/api/v1/datasets")
    async def datasets(request: Request):
        session = session_for(request)
        records = []
        for dataset in catalog(session).values():
            unavailable = None
            try:
                tables = [table.model_dump() for table in await asyncio.to_thread(dataset.describe)]
            except DataError as exc:
                tables = []
                unavailable = str(exc)
            records.append(
                {
                    "id": dataset.id,
                    "label": dataset.label,
                    "engine": dataset.engine,
                    "tables": tables,
                    "unavailable": unavailable,
                }
            )
        response = JSONResponse(
            {
                "datasets": records,
                "profile": profile,
                "mode": chosen.runner.mode,
                "sample_prompts": SAMPLE_PROMPTS,
                "chatkit_domain_key": domain_key,
            }
        )
        set_session_cookie(response, session)
        return response

    @app.post("/api/v1/datasets/import")
    async def upload(request: Request):
        if hosted:
            raise HTTPException(404, "CSV imports are available in the local app.")
        session = session_for(request)
        async with session.lock:
            if len(session.imports) >= MAX_IMPORTS:
                raise HTTPException(409, "Reset this browser session before importing more files.")
            data = await _body(request, MAX_CSV_BYTES)
            dataset = await asyncio.to_thread(import_csv, data, app.state.directory / session.token)
            label = request.headers.get("x-dataset-label", "").strip()[:100] or "Imported CSV"
            dataset = Dataset(dataset.id, label, dataset.engine, dataset.location, dataset.tables)
            session.imports[dataset.id] = dataset
        response = JSONResponse({"id": dataset.id}, status_code=201)
        set_session_cookie(response, session)
        return response

    analyze_schema = AnalyzeRequest.model_json_schema()
    analyze_schema["properties"]["history"]["items"] = analyze_schema.pop("$defs")["Turn"]

    @app.post(
        "/api/v1/analyze",
        response_model=Analysis,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": analyze_schema},
                },
            }
        },
    )
    async def analyze(request: Request, response: Response):
        try:
            body = AnalyzeRequest.model_validate_json(await _body(request, MAX_ANALYZE_BYTES))
        except ValidationError as exc:
            raise HTTPException(
                422, "Provide a dataset ID, question, and optional turn history."
            ) from exc
        session = session_for(request)
        async with session.lock:
            dataset = find_dataset(session, body.dataset_id)
            result = await run(dataset, body.question, body.history, body.runtime_id)
        set_session_cookie(response, session)
        return result

    @app.post("/api/v1/session/reset")
    async def reset(request: Request):
        token = request.cookies.get(COOKIE, "")
        session = sessions.get(token)
        if session and session.lock.locked():
            raise HTTPException(409, "Wait for the current request before resetting.")
        if session:
            sessions.pop(token)
            await asyncio.to_thread(rmtree, app.state.directory / token, ignore_errors=True)
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, httponly=True, secure=hosted, samesite="strict")
        return response

    @app.get("/api/v1/desk")
    async def desk_settings():
        return require_desk().describe()

    @app.get("/api/v1/jobs")
    async def desk_jobs():
        return await asyncio.to_thread(require_desk().jobs)

    @app.post("/api/v1/jobs", status_code=201)
    async def launch_job(request: Request):
        active = require_desk()
        try:
            body = json.loads(await _body(request, 2_048))
            name = body["template"]
            if not isinstance(name, str) or body.get("confirm") is not True:
                raise ValueError
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise HTTPException(422, "Choose a job template and confirm the launch.") from exc
        return await asyncio.to_thread(active.start_job, name)

    @app.get("/api/v1/jobs/{identifier}")
    async def refresh_job(identifier: str):
        return await asyncio.to_thread(require_desk().job, identifier)

    @app.post("/api/v1/jobs/{identifier}/cancel")
    async def cancel_job(identifier: str):
        return await asyncio.to_thread(require_desk().job, identifier, cancel=True)

    @app.get("/api/v1/artifacts/{store_id}")
    async def list_artifacts(store_id: str):
        active = require_desk()
        return {"keys": await asyncio.to_thread(lambda: active.store(store_id).keys())}

    @app.post("/api/v1/artifacts/{store_id}", status_code=201)
    async def save_artifact(store_id: str, request: Request):
        active = require_desk()
        try:
            analysis = Analysis.model_validate_json(await _body(request, MAX_ARTIFACT_BYTES))
        except ValidationError as exc:
            raise HTTPException(422, "Provide an analysis result to save.") from exc
        return {"key": await asyncio.to_thread(active.save, store_id, analysis)}

    @app.get("/api/v1/artifacts/{store_id}/{key}", response_model=Analysis)
    async def load_artifact(store_id: str, key: str):
        return await asyncio.to_thread(require_desk().artifact, store_id, key)

    @app.post("/chatkit")
    async def chatkit(request: Request):
        session = session_for(request)
        name = request.headers.get("x-dataset-id", "sample")
        dataset = find_dataset(session, name)
        body = await _body(request, MAX_CHAT_BYTES)
        try:
            envelope = json.loads(body)
            request_type = envelope.get("type") if isinstance(envelope, dict) else None
        except (ValueError, UnicodeDecodeError):
            request_type = None
        message_types = {"threads.create", "threads.add_user_message"}
        library_types = {
            "threads.list",
            "threads.get_by_id",
            "threads.delete",
            "threads.update",
            "items.list",
        }
        if not isinstance(request_type, str) or request_type not in message_types | library_types:
            raise HTTPException(400, "This ChatKit request is not supported by the data analyst.")

        if request_type in message_types:
            supplied = (
                envelope.get("params", {}).get("input", {})
                if isinstance(envelope.get("params"), dict)
                else {}
            )
            if not isinstance(supplied, dict):
                raise HTTPException(400, "Invalid ChatKit message.")
            if supplied.get("attachments"):
                raise HTTPException(400, "Use the CSV importer to add a data source.")
        runtime_id = request.headers.get("x-runtime-id", "default")
        if runtime_id != "default" and runtime_id not in require_desk().runtimes:
            raise DataError("Unknown runtime profile.")
        context_key = (name, runtime_id)
        if context_key not in session.chats:
            session.chats[context_key] = AnalystChat(ThreadStore())
        server = session.chats[context_key]

        async def analyze_message(question, history):
            return await run(dataset, question, history, runtime_id)

        context = ChatContext(analyze_message)
        try:
            if request_type in message_types:
                # The SDK can start processing only while the stream is being consumed.
                async with session.lock:
                    result = await server.process(body, context)

                async def stream():
                    async with session.lock:
                        if session.token in sessions:
                            async for chunk in result:
                                yield chunk

                if not isinstance(result, StreamingResult):
                    raise HTTPException(400, "Expected a ChatKit stream.")
                response = StreamingResponse(stream(), media_type="text/event-stream")
                response.headers["X-Accel-Buffering"] = "no"
            else:
                async with session.lock:
                    result = await server.process(body, context)
                response = Response(result.json, media_type="application/json")
        except NotFoundError as exc:
            raise HTTPException(404, "Thread not found.") from exc
        except ValueError as exc:
            raise HTTPException(400, "Invalid ChatKit request.") from exc
        set_session_cookie(response, session)
        return response

    asset_dir = Path(os.environ.get("DATA_AGENT_WEB_DIST", "web/dist"))
    if asset_dir.is_dir():
        app.mount("/", StaticFiles(directory=asset_dir, html=True), name="frontend")
    return app
