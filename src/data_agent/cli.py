"""Local CLI for the same analysis service exposed by the web app."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import make_runner, sources_path, state_path
from .data import MAX_CSV_BYTES, DataError, configured_sources, file_sources, import_csv
from .service import Analyst, load_sample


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
    web = commands.add_parser("serve", help="Serve the local ChatKit UI and API.")
    web.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    try:
        if args.command == "serve":
            return _serve(args.port)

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
                Analyst(make_runner()).analyze(datasets[args.dataset], args.question)
            )
            print(result.model_dump_json(indent=2))
            return 1 if result.status == "unavailable" else 0
    except DataError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except OSError:
        print("The requested local file could not be read or written.", file=sys.stderr)
        return 2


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
