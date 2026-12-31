import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from data_agent.cli import main
from data_agent.data import DataError, Dataset, Filter, Metric, Query, import_csv
from data_agent.service import Analyst, Reply, ScriptedRunner, load_sample


def test_sample_and_runtime_adapter(tmp_path):
    dataset = load_sample(tmp_path)

    class AlternateRunner:
        mode = "scripted"

        async def run(self, question, history, tables, query):
            assert tables[0].name == "data"
            result = await query(Query(table="data", metrics=[Metric(operation="count")]))
            return Reply(status="answered", answer=f"Found {result.rows[0][0]}.")

    result = asyncio.run(Analyst(AlternateRunner()).analyze(dataset, "Count rows"))
    scripted = asyncio.run(
        Analyst(ScriptedRunner()).analyze(dataset, "How many rows are in the sample?")
    )
    assert result.answer == "Found 3."
    assert result.evidence == scripted.evidence


@pytest.mark.parametrize(
    "contents", [b"", b"a,A\n1,2\n", b"a,b\n1\n", b"a\n\xff", b'a\n"unfinished']
)
def test_invalid_csv_never_registers_a_file(tmp_path, contents):
    with pytest.raises(DataError):
        import_csv(contents, tmp_path, "invalid")
    assert not list(tmp_path.iterdir())


def test_csv_quoting_null_and_non_destructive_import(tmp_path):
    sample = 'Group,amount,ID\r\n"a,b",12.5,001\r\n"a,b",,002\r\nother,7,003\r\n'
    dataset = import_csv(sample.encode("utf-8-sig"), tmp_path, "transactions")
    assert dataset.query(Query(table="data", columns=["ID"], limit=1)).rows == [["001"]]
    grouped = dataset.query(
        Query(
            table="data",
            group_by=["Group"],
            metrics=[Metric(operation="sum", column="amount")],
        )
    )
    assert grouped.rows == [["a,b", 12.5], ["other", 7.0]]
    assert dataset.query(
        Query(table="data", filters=[Filter(column="amount", operator="is_null")], columns=["ID"])
    ).rows == [["002"]]
    with pytest.raises(DataError, match="already exists"):
        import_csv(b"another\n1\n", tmp_path, "transactions")
    assert not list(tmp_path.glob(".*.sqlite3"))


def test_sqlite_allowlist_filter_and_row_limits(tmp_path):
    dbpath = tmp_path / "external.db"
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.execute("CREATE TABLE orders (category TEXT, quantity INTEGER)")
        db.execute("CREATE TABLE secrets (value TEXT)")
        db.executemany(
            "INSERT INTO orders VALUES (?, ?)", [("retail", 2), ("retail", 4), ("other", 1)]
        )
    dataset = Dataset("store", "Store", "sqlite", str(dbpath), ("orders",))
    assert [table.name for table in dataset.describe()] == ["orders"]
    result = dataset.query(Query(table="orders", limit=1))
    assert result.truncated and len(result.rows) == 1
    injected = "' OR 1=1 --"
    result = dataset.query(
        Query(table="orders", filters=[Filter(column="category", operator="eq", value=injected)])
    )
    assert injected not in result.sql and result.parameters[0] == injected and result.rows == []
    for plan in (
        Query(table="secrets"),
        Query(table="orders", columns=["quantity; DROP TABLE orders"]),
    ):
        with pytest.raises(DataError):
            dataset.query(plan)
    with closing(dataset._sqlite()) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM orders")


def test_cli_evidence(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATA_AGENT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DATA_AGENT_MODE", "scripted")
    monkeypatch.setattr("sys.argv", ["data-agent", "ask", "sample", "What is the total quantity?"])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["evidence"][0]["rows"] == [[5]]


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_DSN"), reason="requires a PostgreSQL test database"
)
def test_postgres_grouped_read_and_role(tmp_path):
    from psycopg import connect, errors, sql
    from psycopg.conninfo import make_conninfo

    dsn = os.environ["TEST_POSTGRES_DSN"]
    role = "reader_" + uuid4().hex[:10]
    schema = "test_" + uuid4().hex[:10]
    with connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'testpass123'").format(sql.Identifier(role))
            )
            table = sql.Identifier(schema, "orders")
            admin.execute(
                sql.SQL("CREATE TABLE {} (category TEXT, quantity INTEGER)").format(table)
            )
            admin.execute(
                sql.SQL("INSERT INTO {} VALUES ('books', 2), ('books', NULL), ('games', 3)").format(
                    table
                )
            )
            admin.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(role)
                )
            )
            admin.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(table, sql.Identifier(role)))
            reader = make_conninfo(dsn, user=role, password="testpass123")
            pgdata = Dataset("pg", "PG", "postgres", reader, (f"{schema}.orders",))
            sqlite = import_csv(b"category,quantity\nbooks,2\nbooks,\ngames,3\n", Path(tmp_path))
            kwargs = {
                "group_by": ["category"],
                "metrics": [Metric(operation="sum", column="quantity")],
            }
            assert (
                pgdata.query(Query(table=f"{schema}.orders", **kwargs)).rows
                == sqlite.query(Query(table="data", **kwargs)).rows
            )
            with pytest.raises(DataError):
                pgdata.query(Query(table="pg_catalog.pg_roles"))
            with (
                connect(reader, autocommit=True) as database,
                pytest.raises(errors.InsufficientPrivilege),
            ):
                database.execute(sql.SQL("DELETE FROM {}").format(table))
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
