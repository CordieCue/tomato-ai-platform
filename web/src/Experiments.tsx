import { useState, type FormEvent, type ReactNode } from 'react'
import { Play, Square } from 'lucide-react'
import { api, currency, elapsed, encode, percent, stamp, useData } from './api'
import { Badge, Empty, Loading, Notice, Title, useAction } from './ui'
import type { Arm, Experiment, ShadowReport } from './types'

const kinds = { ab: 'A/B routing', shadow: 'Shadow traffic' }

function Comparison({ heads, rows }: { heads: string[]; rows: [string, ReactNode, ReactNode][] }) {
  return <div className="scroller"><table><thead><tr><th>Metric</th>{heads.map(h => <th key={h}>{h}</th>)}</tr></thead>
    <tbody>{rows.map(([name, a, b]) => <tr key={name}><td>{name}</td><td>{a}</td><td>{b}</td></tr>)}</tbody></table></div>
}

function Report({ test }: { test: Experiment }) {
  if (test.kind === 'shadow') {
    const r = test.report as ShadowReport
    if (!r.samples) return <Empty>No mirrored requests yet.</Empty>
    return <>
      <dl className="stats">
        <div><dt>Mirrored requests</dt><dd>{r.samples}</dd></div>
        <div><dt>Candidate errors</dt><dd>{r.errors}</dd></div>
        <div><dt>Answer similarity</dt><dd>{r.mean_similarity == null ? '—' : r.mean_similarity.toFixed(2)}</dd></div>
        <div><dt>Same action</dt><dd>{percent(r.same_action_rate)}</dd></div>
      </dl>
      <Comparison heads={['Served to users', test.candidate + ' (shadow)']} rows={[
        ['p50 latency', elapsed(r.primary_p50_ms), elapsed(r.candidate_p50_ms)],
        ['Total cost', currency(r.primary_inr), currency(r.candidate_inr)]]} />
    </>
  }
  const { A, B } = test.report as { A: Arm; B: Arm }
  if (!A.requests && !B.requests) return <Empty>No requests yet.</Empty>
  return <Comparison heads={['A: ' + test.control, 'B: ' + test.candidate]} rows={[
    ['Requests', A.requests, B.requests],
    ['p50 latency', elapsed(A.p50_ms), elapsed(B.p50_ms)],
    ['p95 latency', elapsed(A.p95_ms), elapsed(B.p95_ms)],
    ['Error rate', percent(A.error_rate), percent(B.error_rate)],
    ['Cost per request', currency(A.cost_per_request_inr), currency(B.cost_per_request_inr)]]} />
}

export function Experiments() {
  const { data, error, reload } = useData<{ experiments: Experiment[]; models: string[] }>('experiments', 8000)
  const [kind, setKind] = useState<keyof typeof kinds>('ab')
  const { run, busy, error: failure } = useAction()
  function start(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = new FormData(e.currentTarget)
    void run(async () => {
      await api('experiments', 'POST', { kind, route: String(form.get('route')).trim() || '*', control: form.get('control'),
        candidate: form.get('candidate'), percent: Number(form.get('percent')) })
      reload()
    })
  }
  return <>
    <Title title="Experiments" />
    <Notice message={error} retry={reload} />
    {!data && !error && <Loading />}
    {data && <section className="pane">
      <div className="pane-head"><h2>Start an experiment</h2>
        <div className="segmented">{Object.entries(kinds).map(([id, label]) => <button key={id} type="button" aria-pressed={kind === id}
          onClick={() => setKind(id as keyof typeof kinds)}>{label}</button>)}</div></div>
      <form className="toolbar" onSubmit={start}>
        <label>Route<input name="route" placeholder="* for every route" /></label>
        <label>Current model<select name="control" defaultValue={data.models[0]}>{data.models.map(m => <option key={m}>{m}</option>)}</select></label>
        <label>Candidate<select name="candidate" defaultValue={data.models[1]}>{data.models.map(m => <option key={m}>{m}</option>)}</select></label>
        <label>Share of traffic (%)<input name="percent" type="number" min="0" max="100" required defaultValue="50" /></label>
        <button className="primary" disabled={busy}><Play size={15} />Start</button>
      </form>
      <p className="muted inset">{kind === 'ab'
        ? 'Users in group B get the candidate’s answer. A conversation stays in one group.'
        : 'The candidate answers a copy of each request after the user has been served. Its answer is compared and discarded.'}</p>
      <Notice message={failure} />
    </section>}
    {data && !data.experiments.length && <Empty>No experiments yet.</Empty>}
    {data?.experiments.map(test => <section className="pane" key={test.id}>
      <div className="pane-head"><h2>{kinds[test.kind]} on {test.route === '*' ? 'every route' : test.route}</h2>
        <div className="actions"><span className="muted">{test.percent}% since {stamp(test.created)}</span>
          {test.active ? <><Badge tone="good">Running</Badge><button disabled={busy} onClick={() => run(async () => {
            await api('experiments/' + encode(test.id) + '/stop', 'POST', {})
            reload()
          })}><Square size={13} />Stop</button></> : <Badge>Stopped</Badge>}</div></div>
      <Report test={test} />
    </section>)}
  </>
}
