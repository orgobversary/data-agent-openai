"""Local CLI for the same analysis service exposed by the web app."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import make_runner, sources_path, state_path
from .data import MAX_CSV_BYTES, DataError, configured_sources, file_sources, import_csv
from .desk import MAX_ARTIFACT_BYTES, Desk
from .service import Analysis, Analyst, load_sample


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask questions about a read-only dataset.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("datasets", help="List datasets and schemas.")
    upload = commands.add_parser("import", help="Import a UTF-8 CSV into local SQLite.")
    upload.add_argument("csv", type=Path)
    upload.add_argument("--id", required=True)
    ask = commands.add_parser("ask", help="Run a question and print JSON evidence.")
    ask.add_argument("dataset")
    ask.add_argument("question")
    ask.add_argument("--runtime", default="default")
    desk_cli = commands.add_parser("desk", help="Manage runtimes, jobs and saved analyses.")
    desk_commands = desk_cli.add_subparsers(dest="desk_command", required=True)
    desk_commands.add_parser("connections", help="List available connections.")
    desk_commands.add_parser("jobs", help="List this desk's saved job handles.")
    start = desk_commands.add_parser("start-job", help="Launch a configured remote job.")
    start.add_argument("template")
    start.add_argument("--confirm", action="store_true", required=True)
    for name in ("job-status", "cancel-job"):
        desk_commands.add_parser(name).add_argument("id")
    artifacts = desk_commands.add_parser("artifacts", help="List saved analyses.")
    artifacts.add_argument("--store", default="local")
    for name in ("save-analysis", "get-analysis"):
        artifact = desk_commands.add_parser(name)
        artifact.add_argument("file" if name == "save-analysis" else "key")
        artifact.add_argument("--store", default="local")
    web = commands.add_parser("serve", help="Serve the local ChatKit UI and API.")
    web.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    try:
        if args.command == "serve":
            return _serve(args.port)
        if args.command == "desk":
            return _desk_command(args)

        directory = state_path() / "imports"
        configured = configured_sources(sources_path())
        if args.command == "import":
            if args.id in configured:
                raise DataError("That dataset ID already exists.")
            with args.csv.open("rb") as source:
                dataset = import_csv(source.read(MAX_CSV_BYTES + 1), directory, args.id)
            print(dataset.id)
            return 0

        with TemporaryDirectory(prefix="data-agent-") as scratch:
            sample = load_sample(Path(scratch))
            datasets = {"sample": sample, **file_sources(directory), **configured}
            if args.command == "datasets":
                print(
                    json.dumps(
                        [
                            {
                                "id": dataset.id,
                                "label": dataset.label,
                                "engine": dataset.engine,
                                "tables": [table.model_dump() for table in dataset.describe()],
                            }
                            for dataset in datasets.values()
                        ],
                        indent=2,
                    )
                )
                return 0

            if args.dataset not in datasets:
                raise DataError("Unknown dataset ID. Run data-agent datasets.")
            result = asyncio.run(
                Analyst(
                    make_runner()
                    if args.runtime == "default"
                    else Desk.from_env().runner(args.runtime)
                ).analyze(datasets[args.dataset], args.question)
            )
            print(result.model_dump_json(indent=2))
            return 1 if result.status == "unavailable" else 0
    except DataError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("The requested local file could not be read or written.", file=sys.stderr)
        return 2


def _desk_command(args) -> int:
    desk = Desk.from_env()
    action = args.desk_command
    if action == "connections":
        result = desk.describe()
    elif action == "jobs":
        result = [job.model_dump(mode="json") for job in desk.jobs()]
    elif action == "start-job":
        result = desk.start_job(args.template).model_dump(mode="json")
    elif action in {"job-status", "cancel-job"}:
        result = desk.job(args.id, cancel=action == "cancel-job").model_dump(mode="json")
    elif action == "artifacts":
        result = desk.store(args.store).keys()
    elif action == "get-analysis":
        result = desk.artifact(args.store, args.key).model_dump(mode="json")
    else:
        if args.file == "-":
            body = sys.stdin.buffer.read(MAX_ARTIFACT_BYTES + 1)
        else:
            with Path(args.file).open("rb") as source:
                body = source.read(MAX_ARTIFACT_BYTES + 1)
        if len(body) > MAX_ARTIFACT_BYTES:
            raise DataError("The analysis is too large to save.")
        try:
            analysis = Analysis.model_validate_json(body)
        except ValueError as exc:
            raise DataError("Provide a JSON analysis result to save.") from exc
        result = {"key": desk.save(args.store, analysis)}
    print(json.dumps(result, indent=2))
    return 0


def _serve(port: int) -> int:
    try:
        import uvicorn

        from .web import create_app
    except ImportError as exc:
        raise DataError("Install the web extra to serve the ChatKit UI.") from exc
    uvicorn.run(create_app(), host="127.0.0.1", port=port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
