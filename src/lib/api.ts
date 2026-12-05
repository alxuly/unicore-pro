// The link to the [unicore] backend (unicore/web_shell.py): HTTP + Server-Sent Events on 127.0.0.1.
// In the app the Rust side starts the backend and tells the window its port and token; in a browser
// (unicore chat --serve, UNICORE_SERVE_WEB) they come from the address: #token=… on the same origin.

export type Backend = { base: string; token: string }

// Inside the app's own page only: on the phone the app also opens a computer's window (http://100.x:8765),
// and Tauri's scripts are there too, but that page talks to its computer like any browser.
const ownPage = typeof location !== 'undefined' &&
  (location.protocol === 'tauri:' || location.hostname === 'tauri.localhost' || location.hostname === 'localhost')
export const inTauri = typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window && ownPage

export const inPhoneApp = false
export const phoneHome = ''
export function toComputers() {}
export function toOther(port: number): string | null { return null }

/** The desktop app: it starts its own [unicore], chooses folders, updates itself. The phone app is Tauri too, but
 *  its [unicore] is a computer's (or the one inside the app), reached over the network. */
export const deskApp = inTauri && !inPhoneApp

/** What the window is connected to, when that is a computer's [unicore] (the phone app): its flavor. */
export const link = { flavor: '' }

let backend: Backend | null = null

export function setBackend(value: Backend | null) {
  backend = value
}

export function current(): Backend | null {
  return backend
}

export function fromLocation(): Backend | null {
  const hash = new URLSearchParams(location.hash.slice(1))
  const query = new URLSearchParams(location.search)
  const token = hash.get('token') || query.get('token')
  if (!token) return null
  const port = hash.get('port') || query.get('port')
  const base = port ? `http://127.0.0.1:${port}` : location.origin
  return { base, token }
}

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function request<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T> {
  if (!backend) throw new ApiError(0, 'нет связи с [unicore]')
  let response: Response
  try {
    response = await fetch(backend.base + path, {
      method,
      headers: { 'X-Unicore-Token': backend.token, ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}) },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    })
  } catch {
    throw new ApiError(0, 'нет связи с [unicore]')
  }
  let data: any = {}
  try {
    data = await response.json()
  } catch {
    /* empty */
  }
  if (response.status === 401 && !inTauri) {
    // this device's key was revoked on the computer (unicore remote revoke): back to the pairing screen
    try {
      if (localStorage.getItem('unicore-pro.device')) { localStorage.removeItem('unicore-pro.device'); location.reload() }
    } catch { /* private mode */ }
  }
  if (!response.ok) throw new ApiError(response.status, data?.error || response.statusText)
  return data as T
}

export const get = <T = any>(path: string) => request<T>('GET', path)
export const post = <T = any>(path: string, body: unknown = {}) => request<T>('POST', path, body)

/** Events of the session; reconnects by itself. Returns a function that closes it. */
export function listen(onEvent: (event: any) => void, onStatus: (online: boolean) => void): () => void {
  let source: EventSource | null = null
  let closed = false
  let retry: number | undefined
  const open = () => {
    if (closed || !backend) return
    source = new EventSource(`${backend.base}/api/events?token=${encodeURIComponent(backend.token)}`)
    source.onopen = () => onStatus(true)
    source.onmessage = (message) => {
      try {
        onEvent(JSON.parse(message.data))
      } catch (error) {
        console.error('event', error)
      }
    }
    source.onerror = () => {
      onStatus(false)
      source?.close()
      source = null
      retry = window.setTimeout(open, 800)
    }
  }
  open()
  return () => {
    closed = true
    window.clearTimeout(retry)
    source?.close()
  }
}

// ---------------------------------------------------------------- attachments (unicore/attachments.py)
export type Attachment = { path: string; name: string; size: number; image: boolean; folder?: string }

/** One file's bytes to the project's attachments/ (the agent reads it there). */
export async function upload(file: Blob, name: string, batch: string): Promise<Attachment> {
  if (!backend) throw new ApiError(0, 'нет связи с [unicore]')
  let response: Response
  try {
    response = await fetch(`${backend.base}/api/attach?name=${encodeURIComponent(name)}&batch=${encodeURIComponent(batch)}`, {
      method: 'POST', headers: { 'X-Unicore-Token': backend.token, 'Content-Type': 'application/octet-stream' }, body: file,
    })
  } catch {
    throw new ApiError(0, 'нет связи с [unicore]')
  }
  let data: any = {}
  try { data = await response.json() } catch { /* empty */ }
  if (!response.ok) throw new ApiError(response.status, data?.error || response.statusText)
  return data as Attachment
}

/** A project file by its path: a picture in the conversation (inline) or «Скачать». */
export function fileUrl(path: string, inline = false): string {
  if (!backend) return ''
  return `${backend.base}/api/file?path=${encodeURIComponent(path)}&token=${encodeURIComponent(backend.token)}${inline ? '&inline=1' : ''}`
}
