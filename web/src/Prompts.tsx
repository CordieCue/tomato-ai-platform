import { useState } from 'react'
import { FlaskConical, Plus, Rocket } from 'lucide-react'
import { api, currency, elapsed, encode, percent, pretty, refreshAll, stamp, useData } from './api'
import { Badge, Dialog, Empty, Loading, Notice, Title, useAction } from './ui'
import type { Dataset, EvalRun, Prompt, Version } from './types'

function VersionEditor({ prompt, base, close }: { prompt: string; base?: Version; close: () => void }) {
  const [name, setName] = useState(prompt)
  const [template, setTemplate] = useState(base?.template || '')
  const { run, busy, error } = useAction()
  const variables = [...new Set([...template.matchAll(/{{\s*([A-Za-z_]\w*)\s*}}/g)].map(m => m[1]))]
  return <Dialog title={prompt ? 'New version of ' + prompt : 'New prompt'} close={() => { if (!busy) close() }}>
    <form className="stack" onSubmit={e => {
      e.preventDefault()
      void run(async () => {
        await api('prompts/' + encode(name.trim()) + '/versions', 'POST', { template })
        refreshAll()
        close()
      })
    }}>
      {!prompt && <label>Prompt name<input required pattern="[a-z][a-z0-9_\-]{0,63}" placeholder="support-reply" value={name}
        onChange={e => setName(e.target.value)} /></label>}
      <label>Template<textarea required rows={12} value={template} onChange={e => setTemplate(e.target.value)} /></label>
      <p className="muted">{variables.length ? 'Variables: ' + variables.join(', ') : 'Write {{variable_name}} where the caller supplies a value.'}</p>
      <Notice message={error} />
      <div className="actions end"><button type="button" disabled={busy} onClick={close}>Cancel</button>
        <button className="primary" disabled={busy || !template.trim()}>{busy ? 'Saving…' : 'Save version'}</button></div>
    </form>
  </Dialog>
}

function PromptPane({ prompt, edit }: { prompt: Prompt; edit: (base: Version) => void }) {
  const [chosen, choose] = useState(prompt.active_version)
  const { run, busy, error } = useAction()
  const version = prompt.versions.find(v => v.version === chosen) || prompt.versions[0]
  const active = version.version === prompt.active_version
  return <section className="pane">
    <div className="pane-head"><h2>{prompt.name}</h2>
      <button onClick={() => edit(version)}><Plus size={15} />New version</button></div>
    <div className="registry">
      <ul className="versions">{[...prompt.versions].reverse().map(v => <li key={v.version}>
        <button aria-pressed={v.version === version.version} onClick={() => choose(v.version)}>
          <strong>v{v.version}</strong>{v.version === prompt.active_version && <Badge tone="good">Live</Badge>}
          <small>{stamp(v.created_at)}</small>
        </button></li>)}</ul>
      <div className="stack">
        <pre className="template">{version.template}</pre>
        <p className="muted">{version.variables.length ? 'Variables: ' + version.variables.join(', ') : 'No variables'}</p>
        <Notice message={error} />
        <div className="actions end">
          <button className="primary" disabled={active || busy} onClick={() => run(async () => {
            await api('prompts/' + encode(prompt.name) + '/promote', 'POST', { version: version.version })
            refreshAll()
          })}><Rocket size={15} />{active ? 'Serving live traffic' : 'Promote v' + version.version}</button>
        </div>
      </div>
    </div>
  </section>
}

export function Prompts() {
  const { data, error, reload } = useData<{ prompts: Prompt[] }>('prompts')
  const [editor, setEditor] = useState<{ prompt: string; base?: Version }>()
  return <>
    <Title title="Prompt registry"><button className="primary" onClick={() => setEditor({ prompt: '' })}><Plus size={16} />New prompt</button></Title>
    <Notice message={error} retry={reload} />
    {!data && !error && <Loading />}
    {data && !data.prompts.length && <Empty>No prompts yet.</Empty>}
    {data?.prompts.map(p => <PromptPane key={p.name} prompt={p} edit={base => setEditor({ prompt: p.name, base })} />)}
    {editor && <VersionEditor {...editor} close={() => setEditor(undefined)} />}
  </>
}

function RunPane({ run }: { run: EvalRun }) {
  const best = Math.max(0, ...run.results.map(r => r.accuracy))
  const running = run.status === 'queued' || run.status === 'running'
  return <section className="pane">
    <div className="pane-head"><h2>{pretty(run.dataset)}</h2>
      <div className="actions"><span className="muted">{stamp(run.created_at)}</span>
        <Badge tone={run.status === 'completed' ? 'good' : run.status === 'failed' ? 'bad' : 'warn'}>
          {running ? run.status + ' ' + run.completed + '/' + run.total : run.status}</Badge></div></div>
    {running && <div className="meter progress"><i style={{ width: (100 * run.completed / run.total) + '%' }} /></div>}
    <Notice message={run.error ? 'The run failed: ' + run.error : ''} />
    {!run.results.length ? <Empty>No results yet.</Empty> : <div className="scroller"><table>
      <thead><tr><th>Prompt</th><th>Model</th><th>Accuracy</th><th>Mean time per case</th><th>Total cost</th><th>Errors</th></tr></thead>
      <tbody>{run.results.map(r => <tr key={r.version + r.model}>
        <td><strong>v{r.version}</strong></td><td>{r.model}</td>
        <td><div className="score"><span>{percent(r.accuracy)}</span><div className="meter"><i style={{ width: (100 * r.accuracy) + '%' }} /></div>
          {!running && best > 0 && r.accuracy === best && <Badge tone="good">Best</Badge>}</div></td>
        <td>{elapsed(r.latency_ms)}</td><td>{currency(r.cost_inr)}</td><td>{r.errors}</td>
      </tr>)}</tbody></table></div>}
    <div className="table-footer"><a className="subtle-link" href={'#traces?run_id=' + run.id}>View traces for this run</a></div>
  </section>
}

export function Evaluations() {
  const { data, error, reload } = useData<{ datasets: Dataset[]; runs: EvalRun[]; models: string[] }>('evals', 4000)
  const prompts = useData<{ prompts: Prompt[] }>('prompts')
  const [dataset, setDataset] = useState('refund-v1')
  const versions = prompts.data?.prompts.find(p => p.name === 'refund')?.versions.map(v => v.version) || []
  const [pair, setPair] = useState<[number, number]>([1, 2])
  const { run, busy, error: failure } = useAction()
  const [chosenModels, setChosenModels] = useState<string[] | null>(null)
  const models = chosenModels ?? data?.models?.slice(0, 2) ?? []
  const cases = data?.datasets.find(d => d.id === dataset)?.cases || []
  return <>
    <Title title="Evaluations" />
    <Notice message={error || prompts.error} retry={error ? reload : prompts.reload} />
    {!data && !error && <Loading />}
    {data && <section className="pane">
      <div className="pane-head"><h2>Compare two prompt versions</h2></div>
      <form className="toolbar" onSubmit={e => {
        e.preventDefault()
        void run(async () => { await api('evals', 'POST', { dataset, versions: pair, models }); reload() })
      }}>
        <label>Dataset<select value={dataset} onChange={e => setDataset(e.target.value)}>
          {data.datasets.map(d => <option key={d.id} value={d.id}>{d.name} ({d.cases.length} cases)</option>)}</select></label>
        {[0, 1].map(i => <label key={i}>{i ? 'Candidate' : 'Baseline'}<select value={pair[i]}
          onChange={e => setPair(i ? [pair[0], Number(e.target.value)] : [Number(e.target.value), pair[1]])}>
          {versions.map(v => <option key={v} value={v}>refund v{v}</option>)}</select></label>)}
        {[0, 1].map(i => <label key={i}>Model {i + 1}<select value={models[i] ?? ''}
          onChange={e => setChosenModels(i ? [models[0], e.target.value] : [e.target.value, models[1]])}>
          {data.models?.map(model => <option key={model} value={model}>{model}</option>)}</select></label>)}
        <button className="primary" disabled={busy || pair[0] === pair[1] || models.length !== 2 || models[0] === models[1]}><FlaskConical size={15} />{busy ? 'Queueing…' : 'Run comparison'}</button>
      </form>
      <Notice message={failure} />
      <details className="cases"><summary>Show the {cases.length} test cases</summary>
        <div className="scroller"><table><thead><tr><th>Customer message</th><th>Expected</th></tr></thead>
          <tbody>{cases.map(c => <tr key={c.input}><td className="wrap">{c.input}</td><td>{c.expected}</td></tr>)}</tbody></table></div></details>
    </section>}
    {data && !data.runs.length && <Empty>No runs yet.</Empty>}
    {data?.runs.map(r => <RunPane key={r.id} run={r} />)}
  </>
}
