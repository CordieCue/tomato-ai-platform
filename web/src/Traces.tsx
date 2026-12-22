import { useState } from 'react'
import { ChevronRight, Search, X } from 'lucide-react'
import { clock, currency, elapsed, encode, integer, useData } from './api'
import { Badge, CopyButton, Dialog, Empty, Loading, Notice, Title } from './ui'
import type { Team, Trace } from './types'

function TraceDetail({ trace: t, close }: { trace: Trace; close: () => void }) {
  const fields = [
    ['Team', t.team_name || t.team_id], ['Recorded', new Date(t.at).toLocaleString()],
    ['Route', t.route], ['Prompt', t.prompt], ['Provider', t.provider], ['Model', t.model],
    ['Latency', elapsed(t.latency_ms)], ['First token', elapsed(t.ttft_ms)],
    ['Input tokens', integer(t.input_tokens)], ['Output tokens', integer(t.output_tokens)],
    ['Cost', currency(t.cost_inr)], ['Cache', t.cache],
    ['Fallback', t.fallback ? 'Yes' : 'No'], ['Redactions', integer(t.redactions)],
    ['Gateway overhead', elapsed(t.overhead_ms)], ['Cache similarity', t.similarity == null ? '' : t.similarity.toFixed(3)],
    ['Experiment group', t.variant || '']
  ]
  return <Dialog title="Request details" close={close}>
    <div className="spread"><code>{t.id}</code><CopyButton value={t.id} label="Copy ID" /></div>
    <div className="actions"><Status code={t.status} />{t.error && <span>{t.error}</span>}</div>
    <dl className="details">{fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value || '—'}</dd></div>)}</dl>
    {t.run_id && <a href={'#traces?run_id=' + encode(t.run_id)} onClick={close}>View related requests</a>}
    {t.preview && <><h3>Redacted preview</h3><pre className="template">{t.preview}</pre></>}
    <h3>Provider attempts</h3>
    {!t.attempts.length ? <p>No upstream calls.</p> : <ol className="attempts">{t.attempts.map((a, i) =>
      <li key={i}><div className="spread"><strong>{a.provider}</strong><span>{elapsed(a.latency_ms)}</span></div>
        <div className="spread"><span>{a.model}</span><code>{a.status}</code></div></li>)}</ol>}
  </Dialog>
}
function Status({ code }: { code: number }) {
  return <Badge tone={code >= 200 && code < 300 ? 'good' : code >= 500 ? 'bad' : 'warn'}>{code}</Badge>
}
export function TraceTable({ traces }: { traces: Trace[] }) {
  const [selected, select] = useState<Trace>()
  if (!traces.length) return <Empty>No matching requests.</Empty>
  return <>
    <div className="scroller"><table>
      <thead><tr><th>Time</th><th>Team</th><th>Route</th><th>Provider</th><th>Status</th>
        <th>Latency</th><th>Tokens</th><th>Cost</th><th>Cache</th><th aria-label="Details" /></tr></thead>
      <tbody>{traces.map(t => <tr key={t.id} className="selectable" onClick={() => select(t)}>
        <td><button className="text trace-time" aria-label={'Inspect request ' + t.id} title={new Date(t.at).toLocaleString()}>
          {clock(new Date(t.at))}</button><small>{new Date(t.at).toLocaleDateString('en-GB', { month:'short', day:'numeric' })}</small></td>
        <td>{t.team_name || t.team_id || '—'}</td><td>{t.route || '—'}</td>
        <td>{t.provider || '—'}{t.fallback && <small>Fallback</small>}</td>
        <td><Status code={t.status} /></td><td>{elapsed(t.latency_ms)}</td>
        <td>{integer(t.input_tokens + t.output_tokens)}</td><td>{currency(t.cost_inr)}</td>
        <td>{t.cache === 'hit' ? <Badge tone="good">Hit</Badge> : t.cache || '—'}</td>
        <td><ChevronRight size={15} /></td>
      </tr>)}</tbody>
    </table></div>
    {selected && <TraceDetail trace={selected} close={() => select(undefined)} />}
  </>
}
export function Traces({ params }: { params: URLSearchParams }) {
  const teamId = params.get('team_id') || ''
  const runId = params.get('run_id') || ''
  const query = params.get('q') || ''
  const view = params.get('view') || ''
  function change(key: string, value: string) {
    if (value) params.set(key, value)
    else params.delete(key)
    window.location.replace('#traces?' + params.toString())
  }
  const { data, error, reload } = useData<{ traces: Trace[] }>('traces?limit=100' +
    (teamId ? '&team_id=' + encode(teamId) : '') + (runId ? '&run_id=' + encode(runId) : ''), 7000)
  const teams = useData<{teams: Team[]}>('teams')
  const matching = data?.traces.filter(t => {
    if (view === 'error' && t.status < 400) return false
    if (view === 'cached' && t.cache !== 'hit') return false
    if (view === 'fallback' && !t.fallback) return false
    return [t.id, t.run_id, t.model, t.provider, t.prompt, t.route, t.team_name].join(' ').toLowerCase().includes(query.toLowerCase())
  })
  return <>
    <Title title="Request traces" />
    <section className="pane">
      <div className="toolbar">
        <label className="search"><Search size={16} />
          <input type="search" placeholder="Filter latest 100 by ID, provider, route…" aria-label="Search latest traces"
            value={query} onChange={e => change('q', e.target.value)} />
        </label>
        <select aria-label="Team" value={teamId} onChange={e => change('team_id', e.target.value)}>
          <option value="">All teams</option>
          {teams.data?.teams.map(t => <option key={t.id} value={t.id}>{t.name}</option>)}
        </select>
        <select aria-label="Request outcome" value={view} onChange={e => change('view', e.target.value)}>
          <option value="">All outcomes</option><option value="error">Errors</option><option value="cached">Cache hits</option><option value="fallback">Fallbacks</option>
        </select>
        {runId && <button onClick={() => change('run_id', '')} title={runId}>Run {runId.slice(0, 10)}<X size={14} /></button>}
      </div>
      <Notice message={error || teams.error} retry={error ? reload : teams.reload} />
      {matching ? <TraceTable traces={matching} /> : !error && <Loading />}
      {matching && <div className="table-footer">{matching.length} of {data?.traces.length} recent requests</div>}
    </section>
  </>
}
