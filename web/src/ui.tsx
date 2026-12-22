import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { AlertCircle, Check, Copy, Inbox, RefreshCw, X } from 'lucide-react'
import { errorOf } from './api'

export function Notice({ message, retry }: { message?: string; retry?: () => void }) {
  return message ? <div className="notice" role="alert">
    <AlertCircle size={17} /><span>{message}</span>
    {retry && <button onClick={retry}><RefreshCw size={14} />Retry</button>}
  </div> : null
}
export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty" role="status"><Inbox size={22} />{children}</div>
}
export function Loading() {
  return <div role="status" aria-label="Loading data" className="skeleton"><i /><i /><i /></div>
}
export function Dialog({ title, close, children }: { title: string; close: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null)
  const id = useId()
  useEffect(() => {
    const element = ref.current!
    element.showModal()
    return () => element.close()
  }, [])
  return <dialog ref={ref} aria-labelledby={id} onCancel={e => { e.preventDefault(); close() }}>
    <header className="pane-head"><h2 id={id}>{title}</h2>
      <button className="icon subtle" aria-label="Close" onClick={close}><X size={18} /></button>
    </header>
    <div className="dialog-body">{children}</div>
  </dialog>
}
export function CopyButton({ value, label = 'Copy' }: { value: string; label?: string }) {
  const [status, set] = useState('')
  useEffect(() => {
    if (status) {
      const timer = setTimeout(() => set(''), 2500)
      return () => clearTimeout(timer)
    }
  }, [status])
  return <button type="button" className="small" onClick={async () => {
    try {
      await navigator.clipboard.writeText(value)
      set('Copied')
    } catch { set('Select and copy manually') }
  }}>{status === 'Copied' ? <Check size={14} /> : <Copy size={14} />} {status || label}</button>
}
export function useAction() {
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError('')
    try { await action() } catch (e) { setError(errorOf(e)) } finally { setBusy(false) }
  }
  return { error, busy, run, clearError: () => setError('') }
}
export function Title({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="title-row"><h1>{title}</h1>{children}</div>
}
export function Badge({ children, tone = '' }: { children: ReactNode; tone?: string }) {
  return <span className={'badge ' + tone}>{children}</span>
}
