"""Data catalog, bounded CSV ingestion, and structured reads."""

import csv
import io
import math
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_ROWS = 50_000
MAX_COLUMNS = 32
MAX_RESULT_ROWS = 30
QUERY_SECONDS = 3
DATASET_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
Cell = str | int | float | bool | None


class DataError(ValueError):
    """A data request that can be described safely to the caller."""


class Column(BaseModel):
    name: str
    type: str
    numeric: bool = False


class Table(BaseModel):
    name: str
    columns: list[Column]


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: str
    operator: Literal["eq", "ne", "lt", "lte", "gt", "gte", "is_null", "not_null"]
    value: Cell = None


class Metric(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["count", "sum", "avg", "min", "max"]
    column: str | None = None


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table: str
    columns: list[str] = Field(default_factory=list, max_length=8)
    filters: list[Filter] = Field(default_factory=list, max_length=8)
    group_by: list[str] = Field(default_factory=list, max_length=4)
    metrics: list[Metric] = Field(default_factory=list, max_length=8)
    limit: int = Field(default=10, ge=1, le=MAX_RESULT_ROWS)


class Evidence(BaseModel):
    sql: str
    parameters: list[Cell]
    columns: list[str]
    rows: list[list[Cell]]
    truncated: bool
    method: str


def quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _cell(value: object) -> Cell:
    if isinstance(value, str):
        return value if len(value) <= 500 else value[:499] + "…"
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (int, bool)) or value is None:
        return value
    if isinstance(value, (Decimal, date, datetime, time)):
        return str(value)
    return "[unsupported value type]"


def _compiled(query: Query, table: Table, marker: str) -> tuple[str, list[Cell]]:
    columns = {column.name: column for column in table.columns}

    def named(name: str) -> str:
        if name not in columns:
            raise DataError("The selected column is not in this dataset.")
        return quote(name)

    if query.metrics and query.columns:
        raise DataError("Choose either preview columns or aggregate metrics.")
    if query.group_by and not query.metrics:
        raise DataError("Grouping requires at least one metric.")

    if query.metrics:
        selections = [named(name) for name in query.group_by]
        for index, metric in enumerate(query.metrics, start=1):
            if metric.column is None and metric.operation != "count":
                raise DataError("This metric requires a column.")
            operand = named(metric.column) if metric.column is not None else "*"
            if metric.operation in {"sum", "avg"} and not columns[metric.column].numeric:
                raise DataError("This metric requires a numeric column.")
            selections.append(
                f"{metric.operation.upper()}({operand}) AS {quote(f'metric_{index}')}"
            )
    else:
        selections = [named(name) for name in (query.columns or list(columns)[:8])]

    clauses, parameters = [], []
    operators = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}
    for condition in query.filters:
        column = named(condition.column)
        if condition.operator in {"is_null", "not_null"}:
            if condition.value is not None:
                raise DataError("Null filters do not take a value.")
            predicate = "IS NULL" if condition.operator == "is_null" else "IS NOT NULL"
            clauses.append(f"{column} {predicate}")
            continue
        if condition.value is None:
            raise DataError("Use a null filter to compare missing values.")
        if isinstance(condition.value, str) and (
            len(condition.value) > 500 or "\x00" in condition.value
        ):
            raise DataError("Filter text must contain at most 500 characters and no NUL bytes.")
        if isinstance(condition.value, float) and not math.isfinite(condition.value):
            raise DataError("Filter values must be finite.")
        if isinstance(condition.value, int) and not -(2**63) <= condition.value < 2**63:
            raise DataError("Integer filter values must fit in 64 bits.")
        clauses.append(f"{column} {operators[condition.operator]} {marker}")
        parameters.append(condition.value)

    relation = (
        ".".join(map(quote, table.name.split(".", 1))) if marker == "%s" else quote(table.name)
    )
    sql = f"SELECT {', '.join(selections)} FROM {relation}"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    if query.group_by:
        grouping = ", ".join(map(named, query.group_by))
        sql += f" GROUP BY {grouping} ORDER BY {grouping}"
    return f"{sql} LIMIT {marker}", [*parameters, query.limit + 1]


@dataclass(frozen=True)
class Dataset:
    id: str
    label: str
    engine: Literal["sqlite", "postgres"]
    location: str
    tables: tuple[str, ...]

    def _sqlite(self):
        try:
            db = sqlite3.connect(Path(self.location).resolve().as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise DataError("The SQLite database could not be opened.") from exc
        return _setup_sqlite(db)

    def _postgres(self):
        import psycopg

        return psycopg.connect(self.location, connect_timeout=5)

    def _describe(self, db) -> list[Table]:
        result = []
        for name in self.tables:
            if self.engine == "sqlite":
                columns = db.execute(
                    "SELECT name, type FROM pragma_table_xinfo(?) WHERE hidden = 0 ORDER BY cid",
                    (name,),
                )
                numeric = ("INT", "REAL", "FLOAT", "DOUB", "DEC", "NUM")
            else:
                schema, table = name.split(".", 1)
                columns = db.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position",
                    (schema, table),
                )
                numeric = ("SMALLINT", "INTEGER", "BIGINT", "REAL", "DOUBLE", "DECIMAL", "NUMERIC")

            fields = [
                Column(
                    name=column, type=kind or "untyped", numeric=kind.upper().startswith(numeric)
                )
                for column, kind in columns
            ]
            if not fields:
                raise DataError(f"Configured table is missing or inaccessible: {name}.")
            result.append(Table(name=name, columns=fields))
        return result

    def _read(self, operation):
        if self.engine == "sqlite":
            try:
                with closing(self._sqlite()) as db:
                    return operation(db, "?")
            except sqlite3.Error as exc:
                raise DataError(
                    "SQLite could not complete this read within the query limits."
                ) from exc
        try:
            import psycopg
        except ImportError as exc:
            raise DataError("Install the postgres extra to use this data source.") from exc
        try:
            with self._postgres() as db:
                db.execute("SET TRANSACTION READ ONLY")
                db.execute(f"SET LOCAL statement_timeout = '{QUERY_SECONDS}s'")
                return operation(db, "%s")
        except psycopg.Error as exc:
            raise DataError(
                "PostgreSQL could not complete this read. Check access and query limits."
            ) from exc

    def describe(self) -> list[Table]:
        return self._read(lambda db, marker: self._describe(db))

    def query(self, query: Query) -> Evidence:
        if query.table not in self.tables:
            raise DataError("Choose a table from the dataset schema.")

        def read(db, marker):
            table = next(table for table in self._describe(db) if table.name == query.table)
            sql, parameters = _compiled(query, table, marker)
            cursor = db.execute(sql, parameters)
            rows = cursor.fetchmany(query.limit + 1)
            operations = [
                f"{metric.operation.upper()}({metric.column or '*'})" for metric in query.metrics
            ]
            method = ", ".join(operations) or "Row preview"
            if query.group_by:
                method += " grouped by " + ", ".join(query.group_by)
            if query.filters:
                method += f" with {len(query.filters)} filter(s)"
            return Evidence(
                sql=sql,
                parameters=parameters,
                columns=[column[0] for column in cursor.description],
                rows=[[_cell(value) for value in row] for row in rows[: query.limit]],
                truncated=len(rows) > query.limit,
                method=method,
            )

        return self._read(read)


def _setup_sqlite(db: sqlite3.Connection) -> sqlite3.Connection:
    try:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        deadline = monotonic() + QUERY_SECONDS
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 1_000)
    except sqlite3.Error:
        db.close()
        raise
    return db


def _numeric_type(values: list[str]) -> str:
    values = [value for value in values if value.strip()]
    if not values:
        return "TEXT"
    if all(
        re.fullmatch(r"[+-]?(0|[1-9][0-9]{0,18})", value) and -(2**63) <= int(value) < 2**63
        for value in values
    ):
        return "INTEGER"
    decimal = r"[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
    if all(
        re.fullmatch(decimal, value) or re.fullmatch(r"[+-]?(0|[1-9][0-9]{0,14})", value)
        for value in values
    ) and all(math.isfinite(float(value)) for value in values):
        return "REAL"
    return "TEXT"


def import_csv(contents: bytes, directory: Path, name: str | None = None) -> Dataset:
    if len(contents) > MAX_CSV_BYTES:
        raise DataError("CSV files may contain at most 10 MiB.")
    dataset_id = name or f"csv-{uuid4().hex}"
    if not DATASET_ID.fullmatch(dataset_id) or dataset_id == "sample":
        raise DataError(
            "Choose an ID such as orders-2026 using lowercase letters, digits or dashes."
        )
    try:
        source = csv.reader(io.StringIO(contents.decode("utf-8-sig"), newline=""), strict=True)
        header = [value.strip() for value in next(source, [])]
        if not 1 <= len(header) <= MAX_COLUMNS or any(
            not value or len(value) > 128 or "\x00" in value for value in header
        ):
            raise DataError("CSV needs 1–32 nonempty column names of at most 128 characters.")
        if len({value.casefold() for value in header}) != len(header):
            raise DataError("CSV column names must be unique.")
        rows = []
        for row in source:
            if not row:
                continue
            if len(row) != len(header) or any("\x00" in value for value in row):
                raise DataError("Every CSV row must match the header and contain no NUL bytes.")
            if len(rows) >= MAX_ROWS:
                raise DataError("CSV files may contain at most 50,000 rows.")
            rows.append(row)
    except (UnicodeDecodeError, csv.Error) as exc:
        raise DataError("Provide a valid UTF-8 CSV with consistently quoted fields.") from exc
    if not rows:
        raise DataError("CSV must contain at least one data row.")

    types = [_numeric_type(list(values)) for values in zip(*rows, strict=True)]
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / f"{dataset_id}.sqlite3"
    temporary = directory / f".{uuid4().hex}.sqlite3"
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            fields = ", ".join(f"{quote(column)} {kind}" for column, kind in zip(header, types))
            db.execute(f'CREATE TABLE "data" ({fields})')
            placeholders = ", ".join("?" for _ in header)
            converters = {"INTEGER": int, "REAL": float, "TEXT": str}
            db.executemany(
                f'INSERT INTO "data" VALUES ({placeholders})',
                (
                    [
                        converters[kind](value) if value.strip() else None
                        for value, kind in zip(row, types, strict=True)
                    ]
                    for row in rows
                ),
            )
        temporary.chmod(0o600)
        try:
            target.hardlink_to(temporary)
        except FileExistsError as exc:
            raise DataError("That dataset ID already exists.") from exc
    finally:
        temporary.unlink(missing_ok=True)
    return Dataset(dataset_id, dataset_id, "sqlite", str(target), ("data",))


def configured_sources(path: Path | None) -> dict[str, Dataset]:
    if path is None:
        return {}
    import os

    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        datasets = {}
        for entry in raw.get("source", []):
            name, engine = entry["id"], entry["engine"]
            tables = tuple(entry["tables"])
            if not DATASET_ID.fullmatch(name) or name == "sample" or name in datasets:
                raise ValueError
            if not tables or len(tables) > 20 or any(not t or "\x00" in t for t in tables):
                raise ValueError
            if engine == "sqlite":
                location = str((path.parent / entry["path"]).resolve())
            elif engine == "postgres":
                if any(len(t.split(".")) != 2 or not all(t.split(".")) for t in tables):
                    raise ValueError
                location = os.environ[entry["dsn_env"]]
            else:
                raise ValueError
            datasets[name] = Dataset(name, entry.get("label", name), engine, location, tables)
        return datasets
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise DataError(
            "Check sources.toml, table allowlists, and PostgreSQL DSN variables."
        ) from exc


def file_sources(directory: Path) -> dict[str, Dataset]:
    return {
        path.stem: Dataset(path.stem, path.stem, "sqlite", str(path), ("data",))
        for path in directory.glob("*.sqlite3")
        if DATASET_ID.fullmatch(path.stem) and path.stem != "sample"
    }
