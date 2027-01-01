import { useEffect, useState } from 'react';

export type Evidence = {
  sql: string;
  parameters: (string | number | boolean | null)[];
  columns: string[];
  rows: (string | number | boolean | null)[][];
  truncated: boolean;
  method: string;
};

export type Analysis = {
  answer: string;
  dataset_id: string;
  evidence: Evidence[];
  mode: 'scripted' | 'live';
  status: 'answered' | 'clarification' | 'unavailable';
};

type Connection = { id: string; label: string };
export type DeskConnections = {
  runtimes: (Connection & { adapter?: string; model?: string })[];
  jobs: (Connection & {
    image: string; flavor: string; timeout: number;
    mounts: { bucket: string; target: string; read_only: boolean }[];
  })[];
  stores: Connection[];
};

type Job = { id: string; template: string; status: string; remote_id: string };

export async function checked(response: Response): Promise<Response> {
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === 'string' ? body.detail : 'The request failed.');
  }
  return response;
}

async function request<T>(path: string, body?: object): Promise<T> {
  return (await checked(await fetch('/api/v1' + path, body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }))).json();
}

export function EvidencePanel({ evidence }: { evidence: Evidence[] }) {
  return (
    <details className="evidence" open>
      <summary>Query evidence <span>{evidence.length}</span></summary>
      {evidence.map((query, index) => (
        <section className="query" key={index}>
          <p>{query.method}</p>
          <div className="table-scroll">
            <table>
              <thead><tr>{query.columns.map((column, index) => <th scope="col" key={index}>{column}</th>)}</tr></thead>
              <tbody>
                {query.rows.map((row, index) => (
                  <tr key={index}>{row.map((value, cell) => <td key={cell}>{value === null ? 'NULL' : String(value)}</td>)}</tr>
                ))}
                {query.rows.length === 0 && <tr><td colSpan={query.columns.length}>No matching rows</td></tr>}
              </tbody>
            </table>
          </div>
          {query.truncated && <p>Showing the first {query.rows.length} rows.</p>}
          <details className="sql">
            <summary>SQL and bound parameters</summary>
            <pre>{query.sql}{'\n'}{JSON.stringify(query.parameters)}</pre>
          </details>
        </section>
      ))}
    </details>
  );
}

export function DeskAnalysis({ datasetId, runtimeId, prompts, onResult }: {
  datasetId: string;
  runtimeId: string;
  prompts: string[];
  onResult: (result: Analysis) => void;
}) {
  const [turns, setTurns] = useState<{ question: string; result: Analysis }[]>([]);
  const [question, setQuestion] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const latest = turns.at(-1);

  async function ask(value: string) {
    if (!value.trim() || busy) return;
    setBusy(true);
    setError('');
    try {
      const result = await request<Analysis>('/analyze', {
        dataset_id: datasetId, question: value, runtime_id: runtimeId,
        history: turns.slice(-6).map((turn) => ({ question: turn.question, answer: turn.result.answer })),
      });
      setTurns((previous) => [...previous.slice(-11), { question: value, result }]);
      setQuestion('');
      onResult(result);
    } catch (reason) { setError(String(reason instanceof Error ? reason.message : reason)); }
    finally { setBusy(false); }
  }

  return (
    <section className="workspace" aria-label="Analyst">
      <div className="panel">
        <h2>Ask about this data</h2>
        <div className="actions" aria-label="Example questions">
          {prompts.map((prompt) => <button key={prompt} type="button" disabled={busy} onClick={() => void ask(prompt)}>{prompt}</button>)}
        </div>
        <div className="transcript" aria-live="polite">
          {turns.map(({ question: asked, result }, index) => (
            <article key={index} className="turn">
              <p className="question">{asked}</p>
              <p className="answer">{result.answer}</p>
              <p className="meta">{result.mode === 'live' ? 'Live analysis' : 'Scripted walkthrough'}</p>
            </article>
          ))}
        </div>
        <form className="ask" onSubmit={(event) => { event.preventDefault(); void ask(question); }}>
          <label className="sr-only" htmlFor="question">Question</label>
          <input id="question" placeholder="Ask a question" maxLength={2000} value={question} onChange={(event) => setQuestion(event.target.value)} />
          <button className="primary" disabled={busy || !question.trim()}>Send</button>
        </form>
        {busy && <p className="meta" role="status">Checking the dataset…</p>}
        {error && <p className="notice" role="alert">{error}</p>}
      </div>
      {latest && latest.result.evidence.length > 0 && <EvidencePanel evidence={latest.result.evidence} />}
    </section>
  );
}

export function ComputePanel({ templates }: { templates: DeskConnections['jobs'] }) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [selection, setSelection] = useState(templates[0]?.id ?? '');
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const current = templates.find((item) => item.id === selection);

  useEffect(() => {
    void request<Job[]>('/jobs').then(setJobs).catch((reason: Error) => setError(reason.message));
  }, []);

  async function action(task: () => Promise<Job>) {
    setBusy(true);
    setError('');
    try {
      const result = await task();
      setJobs((previous) => [result, ...previous.filter((job) => job.id !== result.id)]);
      setConfirm(false);
    } catch (reason) { setError(String(reason instanceof Error ? reason.message : reason)); }
    finally { setBusy(false); }
  }

  return (
    <section className="workspace panel" aria-labelledby="compute-title">
      <h2 id="compute-title">Remote compute</h2>
      {current ? (
        <form className="job-form" onSubmit={(event) => {
          event.preventDefault();
          void action(() => request<Job>('/jobs', { template: selection, confirm }));
        }}>
          <label htmlFor="template">Job template</label>
          <select id="template" value={selection} onChange={(event) => { setSelection(event.target.value); setConfirm(false); }}>
            {templates.map((template) => <option value={template.id} key={template.id}>{template.label}</option>)}
          </select>
          <p className="meta">{current.image} · {current.flavor} · {current.timeout}s limit</p>
          {current.mounts.map((mount) => (
            <p className="meta" key={mount.target}>{mount.bucket} → {mount.target} · {mount.read_only ? 'read-only' : 'read/write'}</p>
          ))}
          <div className="actions">
            <label><input type="checkbox" checked={confirm} onChange={(event) => setConfirm(event.target.checked)} /> Confirm launch and possible compute charges</label>
            <button className="primary" disabled={!confirm || busy}>Launch job</button>
          </div>
        </form>
      ) : <p className="meta">Configure a compute connection and job templates in the desk configuration.</p>}
      {error && <p className="notice" role="alert">{error}</p>}
      {jobs.length > 0 && <ul className="items">{jobs.map((job) => (
        <li key={job.id}>
          <div><strong>{job.template}</strong><p className="meta">{job.status} {job.remote_id && '· ' + job.remote_id}</p></div>
          {job.remote_id && <div className="actions">
            <button disabled={busy} onClick={() => void action(() => request<Job>('/jobs/' + job.id))}>Refresh</button>
            <button disabled={busy} onClick={() => {
              if (window.confirm('Cancel this remote job?')) void action(() => request<Job>('/jobs/' + job.id + '/cancel', {}));
            }}>Cancel</button>
          </div>}
        </li>
      ))}</ul>}
    </section>
  );
}

export function ArtifactsPanel({ stores, latest }: { stores: Connection[]; latest?: Analysis }) {
  const [store, setStore] = useState(stores[0]?.id ?? 'local');
  const [keys, setKeys] = useState<string[]>([]);
  const [loaded, setLoaded] = useState<Analysis>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    void request<{ keys: string[] }>('/artifacts/' + store).then((value) => {
      if (active) setKeys(value.keys);
    }).catch((reason: Error) => { if (active) setError(reason.message); });
    return () => { active = false; };
  }, [store]);

  async function update(operation: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await operation(); }
    catch (reason) { setError(String(reason instanceof Error ? reason.message : reason)); }
    finally { setBusy(false); }
  }

  return (
    <section className="workspace panel" aria-labelledby="artifact-title">
      <h2 id="artifact-title">Saved analyses</h2>
      <label htmlFor="store">Artifact store</label>
      <select id="store" disabled={busy} value={store} onChange={(event) => {
        setKeys([]); setLoaded(undefined); setError(''); setStore(event.target.value);
      }}>
        {stores.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
      <div className="actions">
        <button className="primary" disabled={!latest || busy} onClick={() => {
          if (!latest || (store !== 'local' && !window.confirm('Save the answer and query evidence to this bucket?'))) return;
          void update(async () => {
            const result = await request<{ key: string }>('/artifacts/' + store, latest);
            setKeys((previous) => [result.key, ...previous]);
          });
        }}>Save latest analysis</button>
        {!latest && <span className="meta">Run an analysis to save it here.</span>}
      </div>
      {error && <p className="notice" role="alert">{error}</p>}
      {keys.length > 0 && <ul className="items">{keys.map((key) => (
        <li key={key}>
          <code>{key}</code>
          <button disabled={busy} onClick={() => void update(async () => {
            setLoaded(await request<Analysis>('/artifacts/' + store + '/' + key));
          })}>Open</button>
        </li>
      ))}</ul>}
      {loaded && <article className="turn"><p className="answer">{loaded.answer}</p>
        {loaded.evidence.length > 0 && <EvidencePanel evidence={loaded.evidence} />}
      </article>}
    </section>
  );
}
