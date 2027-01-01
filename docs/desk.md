# Desk connections

The local desk starts with scripted analysis and a local artifact store. Copy `desk.example.toml` to `desk.toml`, then pass it to the app and CLI.

```sh
export DATA_AGENT_DESK=./desk.toml
uv sync --locked --all-extras
npm --prefix web ci --ignore-scripts
npm --prefix web run build
uv run --locked --all-extras data-agent desk connections
uv run --locked --all-extras data-agent serve
```

Keep provider credentials in the server environment or a private `.env` file loaded with `uv run --env-file .env`. The browser selects configured IDs. The hosted sample profile continues to use its default model configuration and disables desk connections.

## Runtimes

Add one or more `[[runtime]]` sections. Use the **Runtime** picker in the desk, `--runtime <id>` in the CLI, or `runtime_id` in `POST /api/v1/analyze`. ChatKit accepts `X-Runtime-Id` and keeps a separate thread store for each dataset and runtime pair.

| Adapter | Configuration |
| --- | --- |
| `scripted` | No credentials. Runs known example questions and previews. |
| `openai-agents` | Set `model` and optionally `key_env`, which defaults to `OPENAI_API_KEY`. |
| `chat-completions` | Set `model`, `base_url` ending in the endpoint's API prefix such as `/v1`, and `key_env` if needed. The endpoint must support Chat Completions function calling and the model must emit the reply JSON. HTTP is available on loopback for local serving. |
| `python` | Set `factory = "my_package.runtime:make_runner"` and optional `options`. Install the package in the desk environment. The trusted factory returns an `AgentRunner` and can wrap another SDK. |

The Python adapter receives the question, recent turns, allowed schema, and a callable for structured reads. Keep query execution inside that callable so the same evidence appears across the CLI, API, and UI.

## Remote compute

Fill in `[compute]` with a Hugging Face namespace and a token environment variable. Add a `[[job]]` section per approved image, argument list, hardware flavor, and timeout. Use a scoped credential authorized for Jobs in that namespace. The browser shows the image, flavor, timeout, and bucket mounts before launch. Only an explicit operator action submits a job. The model cannot launch jobs or supply commands.

```sh
uv run --locked --all-extras data-agent desk jobs
uv run --locked --all-extras data-agent desk start-job python-smoke --confirm
uv run --locked --all-extras data-agent desk job-status <desk-job-id>
uv run --locked --all-extras data-agent desk cancel-job <desk-job-id>
```

The local desk ID and provider ID are saved under `.data-agent/jobs/`. If a provider does not confirm submission, check Jobs in your namespace before retrying. Job execution can incur charges. Cancel requests are followed by a status refresh. See [Hugging Face Jobs](https://huggingface.co/docs/hub/jobs).

## Persistence and bucket mounts

Use `[[bucket]]` to register an existing private Hugging Face bucket and the name of a scoped token variable. When you select a store and save an analysis, the desk writes the answer and query evidence as JSON under that bucket's `desk/` prefix. The local store writes to `.data-agent/artifacts/`. Browser session reset clears the current views and uploaded datasets. Saved artifacts and job handles remain available.

```sh
uv run --locked --all-extras data-agent ask sample 'What is the total quantity?' | \
  uv run --locked --all-extras data-agent desk save-analysis - --store local
uv run --locked --all-extras data-agent desk artifacts --store local
uv run --locked --all-extras data-agent desk get-analysis <artifact-key> --store local
```

For a job to access a configured bucket, add `[[job.mounts]]` to its template, set `bucket` to the configured bucket ID and choose a target under `/data` or `/outputs`. Mounts are read-only by default. Use `read_only = false` for an output mount. The Jobs credential also needs access to mounted buckets. Desk exports can include query results, so choose a destination appropriate for the data. See [Hugging Face Buckets](https://huggingface.co/docs/huggingface_hub/guides/buckets).

## HTTP entry points

| Method and path | Purpose |
| --- | --- |
| `GET /api/v1/desk` | List runtime IDs, job templates, and artifact stores. |
| `GET /api/v1/jobs` | List saved job handles. |
| `POST /api/v1/jobs` | Launch with `{"template":"python-smoke","confirm":true}`. |
| `GET /api/v1/jobs/{id}` | Refresh provider status. |
| `POST /api/v1/jobs/{id}/cancel` | Request cancellation. |
| `GET /api/v1/artifacts/{store}` | List saved analysis keys. |
| `POST /api/v1/artifacts/{store}` | Save the JSON response from `/api/v1/analyze`. |
| `GET /api/v1/artifacts/{store}/{key}` | Retrieve an analysis and its evidence. |

The Python `ComputeBackend` and `ArtifactStore` protocols define the interfaces used by the desk. The built-in remote implementation uses Hugging Face. Additional backends can implement these contracts and be wired into the operator configuration layer.

To attach a different compute service, set `adapter = "python"` in `[compute]`, use `namespace` as a stable label for that provider account, and set `factory = "my_package.compute:make_backend"`. For another object store, set `adapter = "python"` and `factory = "my_package.storage:make_store"` in a `[[bucket]]` entry. Both accept an optional `options` table passed as named factory arguments. The HTTP and browser flows use the same IDs and contracts regardless of adapter.
