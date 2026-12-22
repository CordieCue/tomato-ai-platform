import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Activity, Bot, ChevronRight, FileCode2, FlaskConical, House, KeyRound, Layers,
  LogOut, Menu, RefreshCw, ShieldCheck, Split, Users, X
} from 'lucide-react'
import { api, clock, refreshAll, sessionKey, useData } from './api'
import type { Overview } from './types'
import { Loading, Notice, useAction } from './ui'
import { Dashboard } from './Dashboard'
import { Traces } from './Traces'
import { Teams } from './Teams'
import { Prompts, Evaluations } from './Prompts'
import { Agent } from './Agent'
import { Experiments } from './Experiments'
import './style.css'

const menu = [
  { id: 'overview', label: 'Overview', glyph: House, group: 'Monitor' },
  { id: 'traces', label: 'Request traces', glyph: Activity },
  { id: 'teams', label: 'Teams & keys', glyph: Users, group: 'Manage' },
  { id: 'prompts', label: 'Prompt registry', glyph: FileCode2 },
  { id: 'evals', label: 'Evaluations', glyph: FlaskConical },
  { id: 'experiments', label: 'Experiments', glyph: Split },
  { id: 'agent', label: 'Refund agent', glyph: Bot, group: 'Playground' }
]
function Brand() {
  return <a href="#overview" className="brand"><img src="/tomato.svg" width="31" height="31" alt="" />Tomato</a>
}
function Login({ enter }: { enter: () => void }) {
  const [token, setToken] = useState('')
  const { run, error, busy } = useAction()
  return <main className="login"><form onSubmit={e => {
    e.preventDefault()
    void run(async () => {
      sessionStorage.setItem(sessionKey, token.trim())
      await api('overview?hours=24')
      enter()
    })
  }}>
    <Brand />
    <h1>Gateway console</h1>
    <label>Admin token<input type="password" name="token" autoComplete="current-password" required value={token}
      onChange={e => setToken(e.target.value)} /></label>
    <Notice message={error} />
    <button className="primary" disabled={busy || !token.trim()}><KeyRound size={16} />{busy ? 'Verifying…' : 'Sign in'}</button>
  </form></main>
}

function Console({ signOut }: { signOut: () => void }) {
  const [hash, setHash] = useState(window.location.hash)
  const [open, setOpen] = useState(false)
  const [page, query] = hash.slice(1).split('?')
  const params = new URLSearchParams(query)
  const current = menu.find(item => item.id === page) || menu[0]
  const hours = [1, 24, 168].includes(Number(params.get('hours'))) ? Number(params.get('hours')) : 24
  const { data, error, reload, at } = useData<Overview>('overview?hours=' + hours, 15000)
  useEffect(() => {
    function change() {
      setHash(window.location.hash)
      setOpen(false)
      window.scrollTo({ top: 0 })
    }
    function key(e: KeyboardEvent) { if (e.key === 'Escape') setOpen(false) }
    window.addEventListener('hashchange', change)
    window.addEventListener('keydown', key)
    return () => {
      window.removeEventListener('hashchange', change)
      window.removeEventListener('keydown', key)
    }
  }, [])
  useEffect(() => { document.title = current.label + ' | Tomato gateway' }, [current])
  return <div className="app">
    <a className="skip" href="#main" onClick={e => { e.preventDefault(); document.getElementById('main')?.focus() }}>Skip to content</a>
    {open && <button aria-label="Dismiss navigation" className="scrim" onClick={() => setOpen(false)} />}
    <aside id="menu" className={open ? 'open' : ''}>
      <div className="side-head"><Brand />
        <button className="mobile icon" aria-label="Close navigation" onClick={() => setOpen(false)}><X size={17} /></button>
      </div>
      <nav aria-label="Main">
        {menu.map(({ id, label, glyph: Icon, group }) => <div key={id}>
          {group && <div className="nav-label">{group}</div>}
          <a href={'#' + id} aria-current={id === current.id ? 'page' : undefined} onClick={() => setOpen(false)}><Icon size={18} />{label}</a>
        </div>)}
      </nav>
      <div className="operator"><ShieldCheck size={19} /><span>Administrator</span>
        {sessionStorage.getItem(sessionKey) && <button className="icon subtle" aria-label="Sign out" title="Sign out" onClick={signOut}><LogOut size={16} /></button>}
      </div>
    </aside>
    <div className="workspace">
      <header className="topbar">
        <div className="shell-row">
          <button aria-controls="menu" aria-expanded={open} aria-label="Open navigation" className="mobile icon" onClick={() => setOpen(true)}><Menu size={18} /></button>
          <span className="crumb"><Layers size={16} />AI gateway<ChevronRight size={14} /></span>
          <span className="crumb-page">{current.label}</span>
          <div className="grow" />
          {at && <span className="stamp">Updated {clock(at)}</span>}
          <button className="icon" title="Refresh data" aria-label="Refresh data" onClick={refreshAll}><RefreshCw size={15} /></button>
        </div>
      </header>
      <main tabIndex={-1} id="main">
        <Notice message={error} retry={reload} />
        {!data && !error && <Loading />}
        {data && <>
          {current.id === 'overview' && <Dashboard data={data} hours={hours} />}
          {current.id === 'traces' && <Traces params={params} />}
          {current.id === 'teams' && <Teams />}
          {current.id === 'prompts' && <Prompts />}
          {current.id === 'evals' && <Evaluations />}
          {current.id === 'experiments' && <Experiments />}
          {current.id === 'agent' && <Agent providers={data.providers} />}
        </>}
      </main>
    </div>
  </div>
}
function App() {
  const [login, requireLogin] = useState(false)
  function logout() { sessionStorage.removeItem(sessionKey); requireLogin(true) }
  useEffect(() => {
    window.addEventListener('tomato:auth', logout)
    return () => window.removeEventListener('tomato:auth', logout)
  }, [])
  return login ? <Login enter={() => requireLogin(false)} /> : <Console signOut={logout} />
}
createRoot(document.getElementById('root')!).render(<App />)

