import { ChatKit, useChatKit } from '@openai/chatkit-react';
import { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import {
  type Analysis, type DeskConnections, type Evidence, ArtifactsPanel, checked,
  ComputePanel, DeskAnalysis, EvidencePanel,
} from './desk';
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

function AnalystPanel({ dataset, catalog, runtimeId, onResult }: {
  dataset: Dataset; catalog: Catalog; runtimeId: string; onResult: (result: Analysis) => void;
}) {
  const [evidence, setEvidence] = useState<Evidence[]>([]);
  const [error, setError] = useState('');
  const [loaded, setLoaded] = useState(Boolean(customElements.get('openai-chatkit')));

  useEffect(() => {
    let active = true;
    if (!customElements.get('openai-chatkit') && !document.getElementById('chatkit-script')) {
      const script = document.createElement('script');
      script.id = 'chatkit-script';
      script.src = 'https://cdn.platform.openai.com/deployments/chatkit/chatkit.js';
      script.addEventListener('error', () => script.remove(), { once: true });
      document.head.append(script);
    }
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
        headers.set('X-Runtime-Id', runtimeId);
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
      if (name === 'analysis' && Array.isArray(data?.evidence)) {
        setEvidence(data.evidence as Evidence[]);
        if (typeof data.answer === 'string') onResult(data as Analysis);
      }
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
  const [connections, setConnections] = useState<DeskConnections>();
  const [runtime, setRuntime] = useState('default');
  const [chatkit, setChatkit] = useState(false);
  const [section, setSection] = useState<'Analyze' | 'Compute' | 'Artifacts'>('Analyze');
  const [latest, setLatest] = useState<Analysis>();
  const [resetVersion, setResetVersion] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function refresh() {
    const response = await checked(await fetch('/api/v1/datasets'));
    const next: Catalog = await response.json();
    setCatalog(next);
    if (next.profile === 'local') {
      setConnections(await (await checked(await fetch('/api/v1/desk'))).json());
    }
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
  const currentRuntime = connections?.runtimes.find((item) => item.id === runtime);
  const panelKey = `${dataset?.id}:${runtime}:${resetVersion}`;
  const showChatKit = catalog?.profile === 'hosted' || chatkit;
  return (
    <main>
      <header className="masthead">
        <div>
          <h1>{catalog?.profile === 'hosted' ? 'Data Agent' : 'Data Agent Desk'}</h1>
          <p>Ask a question, then inspect the query and the rows behind the answer.</p>
        </div>
        {catalog && (
          <button disabled={busy} type="button" onClick={() => void update(async () => {
            await checked(await fetch('/api/v1/session/reset', { method: 'POST' }));
            setSelected('sample');
            setLatest(undefined);
            setResetVersion((version) => version + 1);
            await refresh();
          })}>Reset session</button>
        )}
      </header>

      {error && <p className="notice" role="alert">{error}</p>}
      {!catalog && !error && <p role="status">Loading datasets…</p>}
      {connections && (
        <nav aria-label="Desk sections" className="desk-nav">
          {(['Analyze', 'Compute', 'Artifacts'] as const).map((tab) => (
            <button type="button" key={tab} aria-pressed={section === tab} onClick={() => setSection(tab)}>{tab}</button>
          ))}
        </nav>
      )}
      {section === 'Compute' && connections && <ComputePanel templates={connections.jobs} />}
      {section === 'Artifacts' && connections && <ArtifactsPanel stores={connections.stores} latest={latest} />}
      {catalog && <div hidden={section !== 'Analyze'}>
        <div className="layout">
          <aside aria-label="Data source">
            <label htmlFor="dataset">Dataset</label>
            <select id="dataset" value={selected} disabled={busy} onChange={(event) => setSelected(event.target.value)}>
              {catalog.datasets.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
            </select>
            <p className="meta">{dataset?.engine === 'postgres' ? 'PostgreSQL' : 'SQLite'}</p>
            {connections && (
              <div className="runtime-settings">
                <label htmlFor="runtime">Runtime</label>
                <select id="runtime" value={runtime} onChange={(event) => setRuntime(event.target.value)}>
                  {connections.runtimes.map((entry) => <option key={entry.id} value={entry.id}>{entry.label}</option>)}
                </select>
                {currentRuntime?.model && <p className="meta">{currentRuntime.model}</p>}
                <label className="mode-toggle"><input type="checkbox" checked={chatkit} onChange={(event) => setChatkit(event.target.checked)} /> Use ChatKit</label>
              </div>
            )}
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
            dataset && (showChatKit
              ? <AnalystPanel key={panelKey} dataset={dataset} catalog={catalog} runtimeId={runtime} onResult={setLatest} />
              : <DeskAnalysis key={panelKey} datasetId={dataset.id} runtimeId={runtime}
                  prompts={dataset.id === 'sample' ? catalog.sample_prompts : ['Show a preview']} onResult={setLatest} />)}
        </div>
      </div>}
    </main>
  );
}

createRoot(document.getElementById('root') as HTMLElement).render(<App />);
