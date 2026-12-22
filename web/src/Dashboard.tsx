import { useState } from 'react'
import { ArrowUpRight, Bot, CalendarDays, ChevronRight, Network } from 'lucide-react'
import { currency, elapsed, encode, integer, percent, useData } from './api'
import type { Overview, Trace } from './types'
import { Badge, Empty, Loading, Notice, Title } from './ui'
import { TraceTable } from './Traces'

function Volume({ data, hours }: { data: Overview; hours: number }) {
  const [metric, select] = useState<'requests' | 'spend_inr'>('requests')
  const [hover, setHover] = useState<number>()
  const format = metric === 'requests' ? integer : currency
  const series = data.series
  const max = Math.max(0, ...series.map(s => s[metric]))
  const step = metric === 'requests' ? Math.max(1, Math.ceil(max / 4)) : max / 4
  const active = hover == null ? null : series[hover]
  const label = (iso: string) => new Date(iso).toLocaleString('en-GB', hours > 24
    ? { day: 'numeric', month: 'short' }
    : { hour: '2-digit', minute: '2-digit' })
  const labels = series.length > 1 ? Math.min(4, series.length - 1) : 0
  return <section className="pane volume">
    <div className="pane-head">
      <h2>Gateway activity</h2>
      <div className="segmented">
        <button onClick={() => select('requests')} aria-pressed={metric === 'requests'}>Requests</button>
        <button onClick={() => select('spend_inr')} aria-pressed={metric === 'spend_inr'}>Spend</button>
      </div>
    </div>
    {!max ? <Empty>{!data.requests ? <>No requests yet. <a href="#agent">Run the refund agent</a></> : 'No spend in this period.'}</Empty>
      : <div className="chart-area">
        <div className="ticks">{[4, 3, 2, 1, 0].map(n => <span key={n}>{format(step * n)}</span>)}</div>
        <div className="chart" onMouseLeave={() => setHover(undefined)}>
          {[0, 1, 2, 3, 4].map(n => <div key={n} className="line" style={{ bottom: (25 * n) + '%' }} />)}
          <div className="columns" role="img" aria-label={'Total ' + (metric === 'requests' ? 'requests ' : 'spend ') + format(data[metric])}>
            {series.map((s, i) => <div key={s.at} className="bar" onPointerEnter={() => setHover(i)}
              onPointerDown={() => setHover(i)}>
              <div className="fill" style={{ height: (s[metric] * 25 / step) + '%' }}>
                {metric === 'requests' && s.errors > 0 && <i style={{ height: Math.min(100, s.errors * 100 / s.requests) + '%' }} />}
              </div>
            </div>)}
          </div>
          {active && hover != null && <div className="tooltip" style={{ left: 'clamp(58px, ' + ((hover + .5) / series.length * 100) + '%, 100% - 58px)' }}>
            <small>{new Date(active.at).toLocaleString('en-GB', { day:'numeric', month:'short', hour:'2-digit', minute:'2-digit' })}</small>
            <b>{integer(active.requests)} requests</b>
            <span>{integer(active.errors)} errors</span>
            <span>{currency(active.spend_inr)}</span>
          </div>}
          <div className="axis">{Array.from({ length: labels + 1 }, (_, i) =>
            <span key={i}>{label(series[Math.round(i * (series.length - 1) / (labels || 1))].at)}</span>)}</div>
        </div>
        <div className="legend"><span><i />{metric === 'requests' ? 'Successful' : 'Spend in INR'}</span>
          {metric === 'requests' && <span><i className="errors" />Errors</span>}
          <details className="chart-table"><summary>Table view</summary>
            <div className="scroller"><table><thead><tr><th>Bucket start</th><th>Requests</th><th>Errors</th><th>Spend</th></tr></thead>
              <tbody>{series.map(s => <tr key={s.at}><td>{new Date(s.at).toLocaleString()}</td><td>{s.requests}</td><td>{s.errors}</td><td>{currency(s.spend_inr)}</td></tr>)}</tbody></table></div>
          </details>
        </div>
      </div>}
  </section>
}
function TeamSpend({ teams }: { teams: Overview['teams'] }) {
  const ranked = [...teams].sort((a, b) => b.spend_inr - a.spend_inr || b.requests - a.requests)
  const max = ranked[0]?.spend_inr
  return <section className="pane spend">
    <div className="pane-head"><h2>Spend by team</h2>
      <a className="subtle-link" href="#teams" aria-label="Manage teams" title="Manage teams"><ArrowUpRight size={17} /></a>
    </div>
    {ranked.length ? <div className="ranked">{ranked.map(t => <a className="ranking" key={t.id}
      href={'#traces?team_id=' + encode(t.id)}>
      <div><span className="truncate">{t.name}</span><strong>{currency(t.spend_inr)}</strong></div>
      <div className="meter"><i style={{ width: (max ? 100 * t.spend_inr / max : 0) + '%' }} /></div>
      <small>{integer(t.requests)} requests</small>
    </a>)}</div> : <Empty>No team spend in this period.</Empty>}
  </section>
}
export function Dashboard({ data, hours }: { data: Overview; hours: number }) {
  const recent = useData<{traces: Trace[]}>('traces?limit=6', 10000)
  const figures = [
    ['Requests', integer(data.requests)], ['Total spend', currency(data.spend_inr)],
    ['p50 latency', data.requests ? elapsed(data.p50_ms) : '—'],
    ['p95 latency', data.requests ? elapsed(data.p95_ms) : '—'],
    ['Gateway overhead p95', elapsed(data.overhead_p95_ms)],
    ['Error rate', data.requests ? percent(data.error_rate) : '—'],
    ['Cache hit rate', percent(data.cache_hit_rate)],
    ['Fallbacks', integer(data.fallbacks)]
  ]
  return <>
    <Title title="Gateway overview"><div className="actions">
      <label className="select-icon"><CalendarDays size={15} /><select aria-label="Overview time range" value={hours}
        onChange={e => { window.location.hash = '#overview?hours=' + e.target.value }}>
        <option value="1">Last hour</option><option value="24">Last 24 hours</option><option value="168">Last 7 days</option>
      </select></label>
      <a className="button primary" href="#agent"><Bot size={17} />Run refund agent</a>
    </div></Title>
    <dl className="stats pane">{figures.map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{value}</dd></div>)}</dl>
    <div className="dashboard-grid"><Volume data={data} hours={hours} /><TeamSpend teams={data.teams} /></div>
    <section className="pane provider-list">
      <div className="pane-head"><h2>Provider circuits</h2></div>
      {data.providers.length ? <div className="providers">{data.providers.map(p =>
        <div key={p.name} className="provider">
          <Network size={19} />
          <div className="provider-model"><strong>{p.name}</strong><small className="truncate" title={p.model}>{p.model}</small></div>
          <div><strong>{integer(p.requests)}</strong><small>Requests</small></div>
          <div><strong>{p.requests ? elapsed(p.p50_ms) : '—'}</strong><small>p50</small></div>
          <Badge tone={p.state === 'closed' ? 'good' : 'warn'}>{p.state}</Badge>
        </div>)}</div> : <Empty>No configured providers.</Empty>}
    </section>
    <section className="pane"><div className="pane-head"><h2>Latest requests</h2>
      <a className="subtle-link" href="#traces">View traces<ChevronRight size={15} /></a>
    </div>
      <Notice message={recent.error} retry={recent.reload} />
      {recent.data ? <TraceTable traces={recent.data.traces} /> : !recent.error && <Loading />}
    </section>
  </>
}
