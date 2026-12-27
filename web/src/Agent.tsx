import { useState } from 'react'
import { Bot, RotateCcw } from 'lucide-react'
import { api, currency, elapsed, pretty, refreshAll, useData } from './api'
import { Badge, Empty, Loading, Notice, Title, useAction } from './ui'
import type { Order, Overview, Resolution } from './types'

const tones: Record<string, string> = { refunded: 'good', already_refunded: 'good', eligible: 'good', ineligible: 'bad', not_found: 'bad' }

export function Agent({ providers }: { providers: Overview['providers'] }) {
  const { data, error, reload } = useData<{ orders: Order[] }>('agent/orders')
  const [order, setOrder] = useState('T101')
  const [message, setMessage] = useState('My order was cancelled. Please refund it.')
  const [confirmed, setConfirmed] = useState(false)
  const [fail, setFail] = useState('')
  const [result, setResult] = useState<Resolution>()
  const { run, busy, error: failure } = useAction()
  return <>
    <Title title="Refund agent"><button disabled={busy} onClick={() => run(async () => {
      await api('agent/reset', 'POST', {})
      setResult(undefined)
      reload()
    })}><RotateCcw size={15} />Reset demo orders</button></Title>
    <Notice message={error} retry={reload} />
    <div className="split">
      <section className="pane">
        <div className="pane-head"><h2>Customer request</h2></div>
        {!data && !error && <Loading />}
        {data && <form className="stack inset" onSubmit={e => {
          e.preventDefault()
          void run(async () => {
            setResult(undefined)
            setResult(await api<Resolution>('agent/refund', 'POST', {
              order_id: order, message, confirmed, ...(fail ? { fail_provider: fail } : {}) }))
            refreshAll()
          })
        }}>
          <fieldset className="orders"><legend>Order</legend>{data.orders.map(o => <label key={o.order_id}>
            <input type="radio" name="order" value={o.order_id} checked={order === o.order_id} onChange={() => setOrder(o.order_id)} />
            <span><strong>{o.order_id}</strong> {o.item}<small>{o.reason}</small></span>
            <span className="amount">{currency(o.amount_inr)}<Badge tone={tones[o.status]}>{pretty(o.status)}</Badge></span>
          </label>)}</fieldset>
          <label>Message<textarea rows={3} required maxLength={1000} value={message} onChange={e => setMessage(e.target.value)} /></label>
          <label className="check"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
            Customer confirmed the refund amount</label>
          <label>Simulate an outage<select value={fail} onChange={e => setFail(e.target.value)}>
            <option value="">All providers healthy</option>
            {providers.map(p => <option key={p.name} value={p.name}>{p.name} is down</option>)}</select></label>
          <Notice message={failure} />
          <div className="actions end"><button className="primary" disabled={busy}><Bot size={16} />{busy ? 'Working…' : 'Send to agent'}</button></div>
        </form>}
      </section>
      <section className="pane" aria-live="polite">
        <div className="pane-head"><h2>Resolution</h2>
          {result && <Badge tone={tones[result.decision] || 'warn'}>{pretty(result.decision)}</Badge>}</div>
        {!result ? <Empty>{busy ? 'The agent is working through its tools…' : 'Send a request to see the decision and each tool call.'}</Empty>
          : <div className="stack inset">
            <blockquote>{result.reply}</blockquote>
            {result.degraded && <p>No model could finish this request. This answer comes from order records only.</p>}
            <p><strong>Verified record:</strong> {result.outcome}</p>
            <h3>Tool calls</h3>
            {!result.tools.length ? <p>No tool was called.</p> : <ol className="attempts">{result.tools.map((t, i) => <li key={i}>
              <div className="spread"><code>{t.name}({t.order_id})</code><span>{t.by === 'app' && 'by the app, '}{pretty(t.result)}</span></div></li>)}</ol>}
            <dl className="details">
              <div><dt>Model calls</dt><dd>{result.trace_ids.length}</dd></div>
              <div><dt>Provider</dt><dd>{result.provider || 'None available'}</dd></div>
              <div><dt>Prompt</dt><dd>{result.prompt_version ? 'refund v' + result.prompt_version : '—'}</dd></div>
              <div><dt>Time</dt><dd>{elapsed(result.latency_ms)}</dd></div>
              <div><dt>Cost</dt><dd>{currency(result.cost_inr)}</dd></div>
              <div><dt>Escalated</dt><dd>{result.escalated ? 'Yes' : 'No'}</dd></div>
            </dl>
            <a className="button" href={'#traces?run_id=' + result.run_id}>View traces for this run</a>
          </div>}
      </section>
    </div>
  </>
}
