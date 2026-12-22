import { useState, type FormEvent } from 'react'
import { KeyRound, Plus, Settings2, Trash2 } from 'lucide-react'
import { api, currency, encode, integer, refreshAll, useData } from './api'
import { Badge, CopyButton, Dialog, Empty, Loading, Notice, Title, useAction } from './ui'
import type { Policy, Team } from './types'

const policies = { cheapest: 'Cheapest', fastest: 'Fastest', quality: 'Best quality' }

function PolicySelect({ value, onChange, label }: { value: Policy; onChange: (p: Policy) => void; label: string }) {
  return <select aria-label={label} value={value} onChange={e => onChange(e.target.value as Policy)}>
    {Object.entries(policies).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
  </select>
}
function TeamEditor({ team, close }: { team: Team; close: () => void }) {
  const [policy, setPolicy] = useState(team.policy)
  const [routes, setRoutes] = useState(() => Object.entries(team.routes || {}))
  const { run, error, busy } = useAction()
  function update(index: number, name: string, policy: Policy) {
    setRoutes(routes.map((route, i) => index === i ? [name, policy] : route))
  }
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const data = new FormData(e.currentTarget)
    void run(async () => {
      const values = Object.fromEntries(routes.map(([name, policy]) => [name.trim(), policy]))
      if (Object.keys(values).length !== routes.length || '' in values) throw new Error('Use a unique name for each route.')
      const configuration = {
        name: String(data.get('name')).trim(),
        rpm: Number(data.get('rpm')), budget_inr: Number(data.get('budget_inr')),
        token_budget: Number(data.get('token_budget')), cache_ttl: Number(data.get('cache_ttl')),
        cache_threshold: Number(data.get('cache_threshold')), policy, routes: values,
        blocked_topics: String(data.get('blocked_topics')).split(',').map(s => s.trim()).filter(Boolean)
      }
      await api('teams/' + encode(team.id), 'PATCH', configuration)
      refreshAll()
      close()
    })
  }
  return <Dialog title="Team settings" close={() => { if (!busy) close() }}>
    <form className="stack" onSubmit={save}>
      <div className="fields">
        <label>Team name<input name="name" required defaultValue={team.name} /></label>
        <label>Requests per minute per key<input name="rpm" required type="number" min="0" defaultValue={team.rpm} /></label>
        <label>Budget in ₹<input name="budget_inr" type="number" required min="0" step="any" defaultValue={team.budget_inr} /></label>
        <label>Token budget<input name="token_budget" type="number" required min="0" defaultValue={team.token_budget} /></label>
        <label>Cache TTL in seconds<input name="cache_ttl" type="number" required min="0" defaultValue={team.cache_ttl} /></label>
        <label>Similarity threshold<input name="cache_threshold" min="0" max="1" step="any" required type="number" defaultValue={team.cache_threshold} /></label>
      </div>
      <label>Blocked topics<input name="blocked_topics" placeholder="Comma-separated phrases" defaultValue={team.blocked_topics.join(', ')} /></label>
      <label>Default routing<PolicySelect value={policy} onChange={setPolicy} label="Default policy" /></label>
      <div className="spread"><h3>Route overrides</h3>
        <button type="button" onClick={() => setRoutes([...routes, ['', policy]])}><Plus size={15} />Add route</button></div>
      {routes.map(([name, current], i) => <div className="route" key={i}>
        <input required aria-label="Route name" placeholder="Route name" value={name} onChange={e => update(i, e.target.value, current as Policy)} />
        <PolicySelect label={'Policy for ' + name} value={current as Policy} onChange={value => update(i, name, value)} />
        <button className="icon" type="button" aria-label={'Remove ' + name} onClick={() => setRoutes(routes.filter((_, n) => n !== i))}><Trash2 size={15} /></button>
      </div>)}
      <Notice message={error} />
      <div className="actions end"><button type="button" disabled={busy} onClick={close}>Cancel</button>
        <button className="primary" disabled={busy}>{busy ? 'Saving…' : 'Save changes'}</button></div>
    </form>
  </Dialog>
}
function TeamKeys({ team, created, close }: { team: Team; created: (key: string) => void; close: () => void }) {
  const [confirm, setConfirm] = useState('')
  const { busy, run, error } = useAction()
  const path = 'teams/' + encode(team.id) + '/keys'
  return <Dialog title={team.name + ' keys'} close={() => { if (!busy) close() }}>
    {!team.keys.length && <Empty>No keys issued.</Empty>}
    {team.keys.map(key => <div className="spread" key={key.id}>
      <code>{key.prefix}…</code>
      {key.revoked ? <Badge>Revoked</Badge> : confirm === key.id ? <div className="actions">
        <button disabled={busy} onClick={() => setConfirm('')}>Cancel</button>
        <button className="primary" disabled={busy} onClick={() => run(async () => {
          await api(path + '/' + encode(key.id), 'DELETE')
          refreshAll()
          setConfirm('')
        })}>Confirm revocation</button>
      </div> : <button disabled={busy} onClick={() => setConfirm(key.id)}>Revoke</button>}
    </div>)}
    <Notice message={error} />
    <div className="actions end"><button className="primary" disabled={busy} onClick={() => run(async () => {
      const response = await api<{api_key: string}>(path, 'POST', {})
      created(response.api_key)
    })}><Plus size={15} />Issue key</button></div>
  </Dialog>
}
function NewTeam({ created, close }: {created: (key: string) => void; close: () => void}) {
  const { run, error, busy } = useAction()
  const [name, setName] = useState('')
  return <Dialog title="Create team" close={() => { if (!busy) close() }}>
    <form className="stack" onSubmit={e => {
      e.preventDefault()
      void run(async () => {
        const result = await api<{api_key: string}>('teams', 'POST', { name: name.trim() })
        created(result.api_key)
      })
    }}>
      <label>Team name<input required autoComplete="off" value={name} onChange={e => setName(e.target.value)} /></label>
      <p className="muted">The team starts with one API key and the platform’s default limits. Adjust them in team settings.</p>
      <Notice message={error} />
      <div className="actions end"><button className="primary" disabled={busy || !name.trim()}>Create team and key</button></div>
    </form>
  </Dialog>
}
export function Teams() {
  const { data, error, reload } = useData<{teams: Team[]}>('teams')
  const [dialog, setDialog] = useState<{ kind: string; id?: string }>()
  const [secret, setSecret] = useState('')
  const team = data?.teams.find(t => t.id === dialog?.id)
  function close() { setDialog(undefined); setSecret('') }
  function created(key: string) {
    setSecret(key)
    setDialog(undefined)
    refreshAll()
  }
  return <>
    <Title title="Teams & keys"><button className="primary" onClick={() => setDialog({kind:'new'})}><Plus size={16} />New team</button></Title>
    <Notice message={error} retry={reload} />
    {!data && !error && <Loading />}
    {data && <section className="pane">
      {!data.teams.length ? <Empty>Create a team to start issuing keys.</Empty> :
      <div className="scroller"><table><thead><tr>
        <th>Team</th><th>Budget used</th><th>Tokens used</th><th>RPM per key</th><th>Routing</th><th>Actions</th>
      </tr></thead><tbody>{data.teams.map(team =>
        <tr key={team.id}>
          <td><a href={'#traces?team_id=' + encode(team.id)} title="View traces"><strong>{team.name}</strong></a></td>
          <td>{currency(team.spent_inr)}<small>of {currency(team.budget_inr)}</small></td>
          <td>{integer(team.spent_tokens)}<small>of {integer(team.token_budget)}</small></td>
          <td>{integer(team.rpm)}</td>
          <td>{policies[team.policy] || team.policy}<small>{Object.keys(team.routes || {}).length || 'No'} route overrides</small></td>
          <td><div className="actions"><button onClick={() => setDialog({kind:'keys', id:team.id})}><KeyRound size={14} />
            Keys ({team.keys.filter(k => !k.revoked).length})</button>
            <button onClick={() => setDialog({kind:'edit', id:team.id})}><Settings2 size={14} />Settings</button>
          </div></td>
        </tr>)}</tbody></table></div>}
    </section>}
    {dialog?.kind === 'new' && <NewTeam created={created} close={close} />}
    {dialog?.kind === 'edit' && team && <TeamEditor team={team} close={close} />}
    {dialog?.kind === 'keys' && team && <TeamKeys team={team} created={created} close={close} />}
    {secret && <Dialog title="API key created" close={close}>
      <p>Save this key now. You can only see the full value once.</p>
      <div className="secret"><code>{secret}</code></div>
      <div className="actions end"><CopyButton value={secret} label="Copy key" /><button onClick={close} className="primary">Done</button></div>
    </Dialog>}
  </>
}
