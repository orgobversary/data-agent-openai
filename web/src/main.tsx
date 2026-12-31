import { ChatKit, useChatKit } from '@openai/chatkit-react';
import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './styles.css';

type Dataset = {
  id: string;
  label: string;
  engine: 'sqlite' | 'postgres';
  unavailable: string | null;
  tables: { name: string; columns: { name: string; type: string }[] }[];
};

type Catalog = {
  datasets: Dataset[];
  profile: 'hosted' | 'local';
  mode: 'scripted' | 'live';
  sample_prompts: string[];
  chatkit_domain_key: string;
};

type Cell = string | number | boolean | null;
type Evidence = {
  sql: string;
  parameters: Cell[];
  columns: string[];
  rows: Cell[][];
  truncated: boolean;
  method: string;
};

async function checked(response: Response): Promise<Response> {
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === 'string' ? body.detail : 'The request failed.');
  }
  return response;
}

function EvidencePanel({ evidence }: { evidence: Evidence[] }) {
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

function AnalystPanel({ dataset, catalog }: { dataset: Dataset; catalog: Catalog }) {
  const [evidence, setEvidence] = useState<Evidence[]>([]);
  const [error, setError] = useState('');
  const [loaded, setLoaded] = useState(Boolean(customElements.get('openai-chatkit')));

  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      if (active && !customElements.get('openai-chatkit')) {
        setError('ChatKit did not load. Check your network or use the JSON endpoint.');
      }
    }, 7000);
    void customElements.whenDefined('openai-chatkit').then(() => {
      if (active) {
        setLoaded(true);
        setError('');
      }
    });
    return () => { active = false; window.clearTimeout(timer); };
  }, []);

  const chat = useChatKit({
    api: {
      url: '/chatkit',
      domainKey: catalog.chatkit_domain_key,
      fetch: (input, init) => {
        const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
        headers.set('X-Dataset-Id', dataset.id);
        return fetch(input, { ...init, headers, credentials: 'same-origin' });
      },
    },
    history: { enabled: false },
    threadItemActions: { feedback: false },
    theme: {
      colorScheme: 'light',
      radius: 'soft',
      color: { accent: { primary: '#17634e', level: 1 } },
    },
    startScreen: {
      greeting: 'What would you like to know?',
      prompts: (dataset.id === 'sample' ? catalog.sample_prompts : ['Show a preview']).map(
        (prompt) => ({ label: prompt, prompt }),
      ),
    },
    composer: { placeholder: 'Ask about this dataset' },
    onResponseStart: () => { setError(''); setEvidence([]); },
    onEffect: ({ name, data }) => {
      if (name === 'analysis' && Array.isArray(data?.evidence)) setEvidence(data.evidence as Evidence[]);
    },
    onError: () => setError('The chat request failed. Try again or reset the session.'),
  });

  return (
    <section className="workspace" aria-label="Analyst">
      {error && <p className="notice" role="alert">{error}</p>}
      <div className="chat-wrap" aria-busy={!loaded}>
        <ChatKit control={chat.control} className="chat" />
        {!loaded && !error && <p className="notice">Loading ChatKit…</p>}
      </div>
      {evidence.length > 0 && <EvidencePanel evidence={evidence} />}
    </section>
  );
}

function App() {
  const [catalog, setCatalog] = useState<Catalog>();
  const [selected, setSelected] = useState('sample');
  const [resetVersion, setResetVersion] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function refresh() {
    const response = await checked(await fetch('/api/v1/datasets'));
    setCatalog(await response.json());
  }

  useEffect(() => {
    void refresh().catch((reason: Error) => setError(reason.message));
  }, []);

  async function update(operation: () => Promise<void>) {
    setBusy(true);
    setError('');
    try { await operation(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'The request failed.'); }
    finally { setBusy(false); }
  }

  const dataset = catalog?.datasets.find((item) => item.id === selected);
  return (
    <main>
      <header className="masthead">
        <div>
          <h1>Data Agent</h1>
          <p>Ask a question, then inspect the query and the rows behind the answer.</p>
        </div>
        {catalog && (
          <button disabled={busy} type="button" onClick={() => void update(async () => {
            await checked(await fetch('/api/v1/session/reset', { method: 'POST' }));
            setSelected('sample');
            setResetVersion((version) => version + 1);
            await refresh();
          })}>Reset session</button>
        )}
      </header>

      {error && <p className="notice" role="alert">{error}</p>}
      {!catalog && !error && <p role="status">Loading datasets…</p>}
      {catalog && (
        <div className="layout">
          <aside aria-label="Data source">
            <label htmlFor="dataset">Dataset</label>
            <select id="dataset" value={selected} disabled={busy} onChange={(event) => setSelected(event.target.value)}>
              {catalog.datasets.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
            </select>
            <p className="meta">{dataset?.engine === 'postgres' ? 'PostgreSQL' : 'SQLite'} <span>·</span> {catalog.mode === 'live' ? 'Live analysis' : 'Scripted walkthrough'}</p>
            {catalog.profile === 'local' && (
              <label className="import">
                Import CSV
                <input type="file" accept=".csv,text/csv" disabled={busy} onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = '';
                  if (!file) return;
                  void update(async () => {
                    const label = file.name.replace(/[^\x20-\x7e]/g, '').replace(/\.csv$/i, '');
                    const response = await checked(await fetch('/api/v1/datasets/import', {
                      method: 'POST', headers: { 'Content-Type': 'text/csv', 'X-Dataset-Label': label }, body: file,
                    }));
                    const result = await response.json() as { id: string };
                    await refresh();
                    setSelected(result.id);
                  });
                }} />
              </label>
            )}
            <section className="schema" aria-label="Schema">
              <h2>Schema</h2>
              {dataset?.tables.map((table, index) => (
                <details key={table.name} open={index === 0}>
                  <summary>{table.name}</summary>
                  <ul>{table.columns.map((column) => (
                    <li key={column.name}><span>{column.name}</span><code>{column.type}</code></li>
                  ))}</ul>
                </details>
              ))}
            </section>
          </aside>
          {dataset?.unavailable ? <p className="notice" role="alert">{dataset.unavailable}</p> :
            dataset && <AnalystPanel key={`${dataset.id}:${resetVersion}`} dataset={dataset} catalog={catalog} />}
        </div>
      )}
    </main>
  );
}

createRoot(document.getElementById('root') as HTMLElement).render(<App />);
