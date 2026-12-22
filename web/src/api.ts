import { useEffect, useState } from 'react'

export const sessionKey = 'tomato_console_session'

export async function api<T>(url: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const headers = new Headers()
  const token = sessionStorage.getItem(sessionKey)
  if (token) headers.set('Authorization', 'Bearer ' + token)
  if (body !== undefined) headers.set('Content-Type', 'application/json')
  const res = await fetch('/api/' + url, {
    method, headers, signal, cache: 'no-store', body: JSON.stringify(body)
  })
  if (res.status === 401 && token === sessionStorage.getItem(sessionKey)) {
    sessionStorage.removeItem(sessionKey)
    window.dispatchEvent(new Event('tomato:auth'))
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    const detail = err.detail || err.error?.message
    if (Array.isArray(detail)) {
      throw new Error(detail.map(d => [d.loc?.at(-1), d.msg].filter(Boolean).join(' — ')).join('. '))
    }
    throw new Error(typeof detail === 'string' ? detail : 'Request failed (' + res.status + ')')
  }
  return res.status === 204 ? undefined as T : await res.json()
}

export function useData<T>(url: string, interval = 0) {
  const [state, setState] = useState<{ path?: string; data?: T; error?: string; at?: Date }>({})
  const [refresh, setRefresh] = useState(0)
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>
    const controller = new AbortController()
    const signal = controller.signal
    async function load() {
      try {
        const data = await api<T>(url, 'GET', undefined, signal)
        if (!signal.aborted) setState({ path: url, data, at: new Date() })
      } catch (e) {
        if (!signal.aborted) setState(s => ({ ...s, path: url, data: s.path === url ? s.data : undefined, error: errorOf(e) }))
      }
      if (interval && !signal.aborted) timer = setTimeout(load, interval)
    }
    const sync = () => setRefresh(v => v + 1)
    window.addEventListener('tomato:refresh', sync)
    void load()
    return () => {
      controller.abort()
      clearTimeout(timer)
      window.removeEventListener('tomato:refresh', sync)
    }
  }, [url, interval, refresh])
  const reload = () => setRefresh(v => v + 1)
  return { ...state.path === url ? state : {}, reload }
}

export const refreshAll = () => window.dispatchEvent(new Event('tomato:refresh'))
export const errorOf = (error: unknown) => error instanceof Error ? error.message : 'Request failed'
export const integer = (value: number) => value?.toLocaleString('en-IN') ?? '—'
export const currency = (value: number | null) => {
  if (value == null) return '—'
  if (value > 0 && value < 0.000001) return '<₹0.000001'
  const maximumFractionDigits = value && value < 0.01 ? 6 : value < 1 ? 4 : 2
  return '₹' + value.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits })
}
export const elapsed = (ms: number | null) => ms == null ? '—'
  : ms >= 1000 ? (ms / 1000).toFixed(2) + ' s' : integer(Math.round(ms)) + ' ms'
export const percent = (n: number | null) => n == null ? '—' : Number((100 * n).toFixed(1)) + '%'
export const clock = (date: Date) => date.toLocaleTimeString('en-GB', { hour12: false })
export const stamp = (seconds: number) => new Date(seconds * 1000).toLocaleString('en-GB', {day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})
export const pretty = (s: string) => (s || '').replaceAll('_', ' ')
export const word = (v: unknown) => typeof v === 'string' ? v : JSON.stringify(v)
export const encode = encodeURIComponent

