# Data Agent

Ask questions about a CSV, SQLite database, or PostgreSQL source and inspect the query behind the answer. The same Python service powers a CLI, a versioned JSON API, and a small self-hosted ChatKit interface.

## Quickstart

Use Python 3.12 or later and [uv](https://docs.astral.sh/uv/). The browser UI also needs Node.js 24 or later and npm.

```sh
uv sync --locked --all-extras
uv run --locked --all-extras data-agent datasets
uv run --locked --all-extras data-agent ask sample 'What is the total quantity?'
```

The bundled CSV has three rows. Total quantity is **5** and the average price is **15** for both categories. The default scripted mode runs real SQLite queries for the sample prompts and `Show a preview`, without calling a model.

```sh
npm --prefix web ci --ignore-scripts
npm --prefix web run build
uv run --locked --all-extras data-agent serve
```

Open <http://127.0.0.1:8000>. Select a prompt, then expand **Query evidence** to inspect the calculation, rows, SQL, and bound values. The browser loads the ChatKit component from OpenAI's CDN. The CLI and JSON endpoint work without that component.

## Use your own key and data

Copy `.env.example` to `.env`. Set `DATA_AGENT_MODE=live`, `OPENAI_API_KEY`, and `OPENAI_MODEL` to a model your key can use. Keep the file on the server. Launch the CLI or browser with that file.

```sh
uv run --locked --all-extras --env-file .env data-agent ask sample 'Compare prices by category.'
uv run --locked --all-extras --env-file .env data-agent serve
```

Live mode sends the question, recent conversation, allowed schema, and bounded query evidence to the configured provider. The CSV stays in local SQLite. Use public or approved data for live runs. Some result values may contain sensitive text even when the file itself stays local.

| Workflow | How to use it |
|---|---|
| CSV in the app | Choose **Import CSV** and select a UTF-8 file. The import and chat threads are scoped to the browser session. Reset clears both. |
| CSV in the CLI | Run `uv run --locked --all-extras data-agent import ./orders.csv --id orders`, followed by `data-agent ask orders 'Show a preview'` through the same `uv run` command. Imports live under `.data-agent/imports/`; restart an already-running web server to include them in its catalog. |
| Existing SQLite | Copy `sources.example.toml` to `sources.toml`. Set the path and tables to match your database. Run with `DATA_AGENT_SOURCES=./sources.toml`. The Chinook example path refers to the local research asset and can be replaced with your own copy. |
| PostgreSQL | Configure `engine = "postgres"`, `dsn_env = "DATA_AGENT_POSTGRES_DSN"`, and schema-qualified tables or views such as `public.orders`. Set the DSN in the environment or private env file. Use a role with SELECT on only the approved data. |

Queries work within one table or view at a time, with filters, grouping, count, sum, average, minimum, and maximum. Use a view for a prepared join. CSV imports accept at most 10 MiB, 50,000 rows, and 32 uniquely named columns. Empty values become SQL NULL. Query evidence includes at most 30 rows per read.

## Build on the agent

- **Python.** Create an `Analyst(runner)` and call `await analyst.analyze(dataset, question, history)`. The standard `AgentRunner` receives a schema, bounded history, and a callable accepting a structured `Query`. Implement that interface to use another SDK or provider.
- **HTTP.** Use `GET /api/v1/datasets`, `POST /api/v1/datasets/import`, and `POST /api/v1/analyze`. The local server exposes its request and response contracts at `/docs`.
- **ChatKit.** The optional `/chatkit` adapter converts ChatKit messages into the same analyst call and streams progress and the completed answer. The client receives the result evidence through a client effect. Browser attachment upload goes through the CSV import endpoint.

See [integration and hosting](docs/integration.md) for portable HTTP examples, UX customization, and the hosted demo profile. See the [reference index](docs/reference-index.md) for the local scaffolds and datasets used during development.

## Verify

```sh
uv run --locked --all-extras ruff check src tests
uv run --locked --all-extras pytest
npm --prefix web run build
```

Set `TEST_POSTGRES_DSN` to a disposable PostgreSQL test database to run the PostgreSQL integration case. The test creates and drops a test schema and role.
