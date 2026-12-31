# Integration and hosting

## HTTP workflow

Start the local server with the README commands. Keep the cookie jar for requests using a browser-imported dataset.

```sh
curl -sS -c /tmp/data-agent-cookies http://127.0.0.1:8000/api/v1/datasets
curl -sS -b /tmp/data-agent-cookies -H 'Content-Type: application/json' \
  --data '{"dataset_id":"sample","question":"What is the total quantity?"}' \
  http://127.0.0.1:8000/api/v1/analyze
```

`POST /api/v1/datasets/import` takes raw UTF-8 CSV bytes. You can supply an optional ASCII `X-Dataset-Label`. Save the returned ID and use the same session cookie to query it. The local API accepts an optional `history` array of up to six `{"question":"…","answer":"…"}` turns. `POST /api/v1/session/reset` discards the browser session. CLI imports are local files and have a separate lifecycle.

Analysis returns `status` (`answered`, `clarification`, or `unavailable`), `mode` (`live` or `scripted`), `dataset_id`, `answer`, and `evidence`. Each evidence record includes parameterized SQL, the parameters, output columns and rows, the calculation method, and a truncation flag. A successful query establishes what the database returned. Review the query and scope when interpreting the model's phrasing.

## ChatKit and custom UX

The React app sets the current dataset in the `X-Dataset-Id` header. The server resolves that ID against its session's catalog and keeps a separate thread store for each dataset in that session. Thread history lets ChatKit supply follow-up context to the analyst. The UI's evidence panel reads the adapter's `analysis` client effect, and ChatKit keeps the rendering and composer logic.

To customize the UI, edit the theme and prompts in `web/src/main.tsx`, or build your own interface on the JSON endpoints. Add widget actions through `ChatKitServer.action` if your UI needs them. Validate action payloads and derive source access from the session. Consult the [self-hosted setup](https://developers.openai.com/api/docs/guides/custom-chatkit), [theming options](https://developers.openai.com/api/docs/guides/chatkit-themes), and [actions docs](https://developers.openai.com/api/docs/guides/chatkit-actions).

To add a model provider, implement the Python `AgentRunner` protocol and inject it into `Analyst`. The OpenAI example lives in `src/data_agent/openai_runner.py`. The shared analyst collects receipts only from the query callable, so runtime adapters can change without replacing the data adapters or public response format.

## Hosted sample profile

The container serves the bundled sample. Anonymous visitors get isolated, expiring thread stores; uploaded files and configured sources are unavailable in this profile. A SQLite file counts live admissions per UTC day across restarts. Live mode defaults to 100 admissions per day and falls back to scripted answers when the budget is exhausted, capacity is busy, or the provider is unavailable. A fallback is marked **Scripted walkthrough** in ChatKit and `mode: "scripted"` in the API.

```sh
docker build -t data-agent-demo .
docker volume create data-agent-demo-state
docker run --rm -p 127.0.0.1:8000:8000 \
  --env-file ./demo.env \
  --mount source=data-agent-demo-state,target=/app/state \
  data-agent-demo
```

Configure `demo.env` with your canonical HTTPS `DATA_AGENT_PUBLIC_ORIGIN`, the public `CHATKIT_DOMAIN_KEY` for that origin, and `DATA_AGENT_DAILY_RUNS`. For live demo questions, also set `DATA_AGENT_MODE=live`, `OPENAI_API_KEY`, and `OPENAI_MODEL` using an operator-owned key. Set `DATA_AGENT_MODE=scripted` to serve the walkthrough without model credentials. Put TLS in front of the container, preserve the configured Host header, and disable buffering for `/chatkit`. Keep one app instance with the mounted state volume. Verify `GET /healthz` through the public hostname, then try a sample prompt and confirm the evidence panel displays its SQL.

The demo keeps threads in memory, including across browser requests, until reset, expiry, or server restart. The hosted profile is a single-instance sample site. Teams adapting it for user data can supply their own authentication and durable ChatKit store.
