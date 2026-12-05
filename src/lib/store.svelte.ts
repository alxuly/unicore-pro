// The window's state: the session transcript built from backend events, the lists of the sidebar and the
// person's preferences. One module, Svelte 5 runes.
import { get, post, listen, ApiError } from './api'
import * as attach from './attach'
import { apply } from './theme'

export type Diff = { path: string; text: string; added: number; removed: number; new_file?: boolean; truncated?: boolean }
export type Approval = { id: string; name: string; summary: string; diff: Diff | null; args: any; sessionChoice: boolean; status: 'pending' | 'allowed' | 'denied' }
export type Item =
  | { kind: 'user'; id: number; text: string }
  | { kind: 'assistant'; id: number; text: string; streaming: boolean }
  | { kind: 'thought'; id: number; text: string; done: boolean; started: number; ended?: number }
  | { kind: 'step'; id: number; callId: string; name: string; label: string; short: string; args: any; diff: Diff | null; status: 'running' | 'ok' | 'fail'; mark: string; output: string; approval: Approval | null; started: number; ended?: number }
  | { kind: 'notice'; id: number; text: string; tone: 'info' | 'error' | 'ok' }

export type Session = { id: string; title: string; updated_at: string; created_at: string; messages: number; current: boolean; available: boolean; reason: string }
export type Project = { path: string; name: string; who: string; current: boolean }
export type ModelRow = { index: number; kind: string; provider: string; title: string; badges: string[]; context: number; note: string; action: string; needs_key: boolean; key_env: string; current: boolean; removable?: boolean }
export type State = {
  attached: boolean; connected: boolean; model: string; base_url: string; project: string; project_name: string; session_id: string; busy: boolean
  queued: { text: string; asap: boolean }[]; plan?: { status: string; text: string }[]; phase?: string
  running?: { lines: string[]; total: number; elapsed: number } | null; expanded?: boolean; secure_pro?: boolean; permission: string; work: string; ultra: boolean; context: { tokens: number | null; window: number; percent: number | null; threshold: number }
  speed: number | null; approvals: string[]; version: string
  background?: { index: number; kind: string; label: string; status: string }[]; model_chip?: string; live_step?: boolean; dialog?: boolean
  extreme?: boolean; secure?: boolean; rage?: boolean; ragegoal?: string; workflow?: string
  remote?: { flavor: string; computer: string; others?: { flavor: string; port: number }[] }
}
export type Command = { name: string; aliases: string[]; help: string; arguments: boolean; suggestions: string[]; unavailable: string }

const PREFS_KEY = 'unicore-pro.prefs'
export type Prefs = { design?: number; look: 'system' | 'glass' | 'classic'; transparency: 'normal' | 'less'; theme: string; fontSize: number; density: 'compact' | 'cozy'; sidebar: boolean; sidebarWidth: number; send: 'enter' | 'mod'; thoughts: boolean; thoughtsOpen: boolean; autoUpdate: boolean; motion: boolean; width: 'narrow' | 'wide' }
const DEFAULT_PREFS: Prefs = { design: 2, look: 'system', transparency: 'normal', theme: 'system', fontSize: 14, density: 'cozy', sidebar: true, sidebarWidth: 272, send: 'enter', thoughts: true, thoughtsOpen: false, autoUpdate: true, motion: true, width: 'narrow' }

function loadPrefs(): Prefs {
  try {
    const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || '{}')
    // 0.3.3: the system look became the default; a window still on the old defaults (glass + unicore) moves to it once,
    // a look or theme chosen by hand stays
    if (!saved.design) {
      if ((saved.look ?? 'glass') === 'glass' && (saved.theme ?? 'unicore') === 'unicore') Object.assign(saved, { look: 'system', theme: 'system' })
      saved.design = 2
    }
    return { ...DEFAULT_PREFS, ...saved }
  } catch {
    return { ...DEFAULT_PREFS }
  }
}

let counter = 0
const next = () => ++counter

class App {
  online = $state(false)
  state = $state<State | null>(null)
  items = $state<Item[]>([])
  sessions = $state<Session[]>([])
  projects = $state<Project[]>([])
  models = $state<ModelRow[]>([])
  // A phone (or a narrow window): the sidebar is a drawer over the conversation, windows take the whole screen
  phone = $state(typeof window !== 'undefined' && window.matchMedia('(max-width: 700px)').matches)
  drawer = $state(false)
  prefs = $state<Prefs>(loadPrefs())
  toasts = $state<{ id: number; text: string; tone: string }[]>([])
  switching = $state('')                 // «Открываю сессию…» while the backend changes windows
  modal = $state<'' | 'models' | 'settings' | 'palette' | 'project' | 'help' | 'learning'>('')
  learningTab = $state<'portrait' | 'journal'>('portrait')
  settingsTab = $state<'look' | 'work' | 'devices' | 'updates'>('look')
  updateBadge = $state(false)
  search = $state('')
  composer = $state('')
  status = $state('')                      // a long-running job's line (/bench progress): one line, replaced
  dialog = $state<any>(null)               // the open window of [unicore] (web_tui.serialize)
  commands = $state<Command[]>([])
  modelsTab = $state<'models'>('models')
  private stop: (() => void) | null = null
  private statusTimer: number | undefined
  private sessionId = ''

  get busy() {
    return !!this.state?.busy
  }

  get pending(): Approval | null {
    for (let i = this.items.length - 1; i >= 0; i--) {
      const item = this.items[i]
      if (item.kind === 'step' && item.approval?.status === 'pending') return item.approval
    }
    return null
  }

  savePrefs() {
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(this.prefs))
    } catch {
      /* private mode */
    }
    apply(this.prefs.theme)
    const root = document.documentElement
    root.style.setProperty('--font-size', this.prefs.fontSize + 'px')
    root.dataset.density = this.prefs.density
    root.dataset.motion = this.prefs.motion ? '' : 'off'
    root.dataset.width = this.prefs.width
    root.dataset.look = this.prefs.look
    root.dataset.transparency = this.prefs.transparency
  }


  toast(text: string, tone: 'info' | 'error' | 'ok' = 'info', seconds = 3.5) {
    const id = next()
    this.toasts.push({ id, text, tone })
    setTimeout(() => (this.toasts = this.toasts.filter((item) => item.id !== id)), seconds * 1000)
  }

  async guard<T>(work: () => Promise<T>): Promise<T | undefined> {
    try {
      return await work()
    } catch (error) {
      this.toast(error instanceof ApiError ? error.message : String(error), 'error', 5)
      return undefined
    }
  }

  // ---------------------------------------------------------------- connection
  start() {
    this.stop?.()
    this.stop = listen(
      (event) => this.onEvent(event),
      (online) => (this.online = online),
    )
  }

  close() {
    this.stop?.()
    this.stop = null
  }

  private loading = false
  private skipBacklog = 0
  private held: any[] = []

  private async reload(backlog: number, busy: boolean) {
    this.loading = true
    this.held = []
    const history = await this.guard(() => get<{ messages: any[] }>('/api/history'))
    let messages = history?.messages || []
    if (busy && backlog > 0) {
      // The replayed turn starts with its own message: drop the saved copy and what followed it.
      const last = messages.map((m) => m.role).lastIndexOf('user')
      if (last >= 0) messages = messages.slice(0, last)
    }
    this.items = fromHistory(messages)
    this.loading = false
    const held = this.held
    this.held = []
    for (const event of held) this.onEvent(event)
    this.refreshLists()
  }

  async loadCommands() {
    const data = await this.guard(() => get<{ commands: Command[] }>('/api/commands'))
    if (data) this.commands = data.commands
  }

  /** An action on the open [unicore] window. */
  ui(action: string, id: string, extra: Record<string, unknown> = {}) {
    this.guard(() => post('/api/ui', { action, id, ...extra }))
  }

  key(name: string) {
    this.guard(() => post('/api/key', { key: name }))
  }

  openBackground(index: number) {
    this.guard(() => post('/api/background/open', { index }))
  }

  toBackground() {
    this.guard(() => post('/api/live/background'))
  }

  modelState() {
    this.guard(() => post('/api/model-state'))
  }

  refreshLists() {
    this.loadCommands()
    this.guard(async () => (this.sessions = (await get<{ sessions: Session[] }>('/api/sessions')).sessions))
    this.guard(async () => (this.projects = (await get<{ projects: Project[] }>('/api/projects')).projects))
  }

  async loadModels() {
    const data = await this.guard(() => get<{ rows: ModelRow[] }>('/api/models'))
    if (data) this.models = data.rows
  }

  // ---------------------------------------------------------------- events
  onEvent(event: any) {
    if (this.skipBacklog > 0) {
      // A finished turn replayed to a window that connects later: /api/history already has it (it was shown twice).
      this.skipBacklog--
      if (!['hello', 'shell', 'state', 'toast', 'dialog', 'clipboard'].includes(event.type)) return
    }
    if (this.loading && !['hello', 'shell', 'state', 'toast', 'dialog', 'clipboard'].includes(event.type)) {
      this.held.push(event)
      return
    }
    switch (event.type) {
      case 'hello': {
        const fresh = event.state?.session_id !== this.sessionId
        this.state = event.state
        this.sessionId = event.state?.session_id || ''
        this.switching = ''
        if (!event.state?.attached) return          // [unicore] is still starting: its 'shell' event follows
        if (event.state?.connected === false && !this.modal) this.modal = 'models'
        this.skipBacklog = event.state?.busy ? 0 : event.backlog || 0
        if (fresh || !this.items.length || event.backlog) {
          this.items = []
          this.reload(event.backlog, !!event.state?.busy)
        }
        return
      }
      case 'shell':
        this.state = event.state
        this.sessionId = event.state?.session_id || ''
        this.switching = ''
        this.items = []
        if (event.state?.connected === false && !this.modal) this.modal = 'models'
        this.reload(0, false)
        return
      case 'state':
        this.state = event.state
        return
      case 'toast':
        // The terminal shows one toast line that each new toast replaces; long ones (progress of /bench and
        // the like) become the window's status line instead of a pile of pop-ups.
        window.clearTimeout(this.statusTimer)
        if ((event.seconds || 3) >= 10) {
          this.status = event.text
          this.statusTimer = window.setTimeout(() => (this.status = ''), (event.seconds || 10) * 1000)
        } else {
          this.status = ''
          this.toast(event.text, 'info', event.seconds || 3)
        }
        return
      case 'dialog':
        this.dialog = event.tree
        return
      case 'draft':
        // what the terminal would put into its input: a queued message taken back, the text of a rewound message
        this.composer = [this.composer.trim(), String(event.text || '')].filter(Boolean).join('\n\n')
        return
      case 'clear':
        this.items = []          // /clear: the screen only; the history and the model's context stay
        return
      case 'clipboard':
        navigator.clipboard?.writeText(event.text).catch(() => {})
        return
      case 'notice':
        this.push({ kind: 'notice', id: next(), text: event.text, tone: 'info' })
        return
      case 'turn':
        if (event.phase === 'start') {
          this.closeStreams()
          this.push({ kind: 'user', id: next(), text: event.text })
          // a new conversation is stored with its first message: show it in the list during the first turn
          if (!this.sessions.some((session) => session.current)) setTimeout(() => this.refreshLists(), 1200)
        } else {
          this.closeStreams()
          for (const item of this.items) if (item.kind === 'step' && item.status === 'running') item.status = 'fail'
          if (event.error) this.push({ kind: 'notice', id: next(), text: event.error, tone: 'error' })
          this.refreshLists()
        }
        return
      case 'approval':
        return this.onApproval(event)
      case 'approval.closed': {
        for (const item of this.items)
          if (item.kind === 'step' && item.approval && item.approval.id === event.id && item.approval.status === 'pending')
            item.approval.status = event.allowed ? 'allowed' : 'denied'
        return
      }
      case 'agent':
        return this.onAgent(event.kind, event.payload || {}, event)
    }
  }

  private push(item: Item) {
    this.items.push(item)
  }

  private last(): Item | undefined {
    return this.items[this.items.length - 1]
  }

  private closeStreams() {
    const now = Date.now()
    for (const item of this.items) {
      if (item.kind === 'assistant') item.streaming = false
      if (item.kind === 'thought' && !item.done) {
        item.done = true
        item.ended = now
      }
    }
  }

  private onAgent(kind: string, payload: any, event: any) {
    if (kind === 'text') {
      const text = String(payload.text || '')
      const last = this.last()
      if (last && last.kind === 'thought' && !last.done) {
        last.done = true
        last.ended = Date.now()
      }
      const tail = this.last()
      if (tail && tail.kind === 'assistant' && tail.streaming) tail.text += text
      else this.push({ kind: 'assistant', id: next(), text, streaming: true })
      return
    }
    if (kind === 'thought') {
      const tail = this.last()
      if (tail && tail.kind === 'thought' && !tail.done) tail.text += String(payload.text || '')
      else this.push({ kind: 'thought', id: next(), text: String(payload.text || ''), done: false, started: Date.now() })
      return
    }
    if (kind === 'tool_intent') {
      if (payload.session_id) return             // an executor's own step: shown in Workflow, not here
      this.closeStreams()
      this.push({
        kind: 'step', id: next(), callId: String(payload.id || ''), name: String(payload.name || ''),
        label: event.label || payload.name, short: event.short || payload.name, args: payload.arguments || {},
        diff: event.diff || null, status: 'running', mark: '', output: '', approval: null, started: Date.now(),
      })
      return
    }
    if (kind === 'tool_result') {
      if (payload.session_id) return
      const step = this.findStep(String(payload.id || ''), String(payload.name || ''))
      if (step) {
        const mark = String(event.mark || '')
        step.mark = mark.replace(/^[✓✗]\s*[·:]?\s*/, '')
        step.status = mark.startsWith('✗') ? 'fail' : 'ok'
        step.output = typeof payload.result === 'string' ? payload.result : JSON.stringify(payload.result, null, 2)
        step.ended = Date.now()
        if (step.approval?.status === 'denied') step.status = 'fail'
      }
      return
    }
    if (kind === 'failed' && payload.error && !payload.session_id) {
      // the turn's end reports it once
      return
    }
  }

  private findStep(callId: string, name: string) {
    for (let i = this.items.length - 1; i >= 0; i--) {
      const item = this.items[i]
      if (item.kind === 'step' && (item.callId === callId || (!callId && item.name === name && item.status === 'running'))) return item
    }
    return undefined
  }

  private onApproval(event: any) {
    const approval: Approval = {
      id: event.id, name: event.name, summary: event.summary || '', diff: event.diff || null, args: event.arguments || {},
      sessionChoice: !!event.session_choice, status: 'pending',
    }
    for (let i = this.items.length - 1; i >= 0; i--) {
      const item = this.items[i]
      if (item.kind === 'step' && item.status === 'running' && item.name === event.name && !item.approval) {
        item.approval = approval
        if (!item.diff && approval.diff) item.diff = approval.diff
        return
      }
    }
    // a question outside a step (a hook, an MCP tool asked before its intent): a step of its own
    this.push({
      kind: 'step', id: next(), callId: '', name: event.name, label: event.summary?.split('\n')[0] || event.name, short: event.name,
      args: event.arguments || {}, diff: event.diff || null, status: 'running', mark: '', output: '', approval, started: Date.now(),
    })
  }

  // ---------------------------------------------------------------- actions
  // ---------------------------------------------------------------- attachments of the next message
  attachments = $state<attach.Pending[]>([])
  attachBatch = ''
  dropping = $state(false)
  // the Workflow panel (Workflow.svelte) and the executor followed in it
  workflowOpen = $state(false)
  workflowAgent = $state('')
  // the model has no eyes: send the pictures as files (their paths) or cancel — the window asks, this waits
  visionAsk = $state<null | { model: string; reason: string; resolve: (choice: 'file' | 'cancel') => void }>(null)

  async attach(picked: attach.Picked[]) {
    if (!picked.length) return
    if (!this.attachBatch) this.attachBatch = new Date().toTimeString().slice(0, 8).replace(/:/g, '') + '-' + Math.random().toString(36).slice(2, 6)
    const batch = this.attachBatch
    const jobs: [attach.Pending, File][] = []
    for (const one of picked.slice(0, 400 - this.attachments.length)) {
      this.attachments.push(attach.pending(one))
      jobs.push([this.attachments[this.attachments.length - 1], one.file])     // the reactive copy, not the plain one
    }
    if (picked.length > jobs.length) this.toast('Прикреплено не больше 400 файлов за раз', 'info', 4)
    let index = 0
    const worker = async () => {
      while (index < jobs.length) {
        const [item, file] = jobs[index++]
        await attach.send(item, file, batch)
        if (item.status === 'error') this.toast(item.name + ': ' + item.error, 'error', 5)
      }
    }
    await Promise.all([worker(), worker(), worker()])
  }

  removeAttachment(key: number) {
    const item = this.attachments.find((one) => one.key === key)
    if (item?.preview) URL.revokeObjectURL(item.preview)
    this.attachments = this.attachments.filter((one) => one.key !== key)
    if (!this.attachments.length) this.attachBatch = ''
  }

  async send(text: string) {
    text = text.trim()
    const ready = this.attachments.filter((one) => one.status === 'ready' && one.att)
    const withFiles = ready.length > 0 && !text.startsWith('/')
    if (!text && !withFiles) return false
    if (withFiles && this.attachments.some((one) => one.status === 'uploading')) {
      this.toast('Вложения ещё загружаются — секунду', 'info', 3)
      return false
    }
    let asFiles = false
    if (withFiles && ready.some((one) => one.image)) {
      const vision = await get<{ supported: boolean; reason: string; model: string }>('/api/vision').catch(() => null)
      if (vision && !vision.supported) {
        const choice = await new Promise<'file' | 'cancel'>((resolve) => { this.visionAsk = { model: vision.model, reason: vision.reason, resolve } })
        this.visionAsk = null
        if (choice === 'cancel') return false
        asFiles = true
      }
    }
    const body: any = { text }
    if (withFiles) Object.assign(body, { attachments: ready.map((one) => ({ path: one.att!.path, image: one.att!.image })), as_files: asFiles })
    const done = await this.guard(() => post('/api/send', body))
    if (done !== undefined && withFiles) {
      for (const one of this.attachments) if (one.preview) URL.revokeObjectURL(one.preview)
      this.attachments = []
      this.attachBatch = ''
    }
    return done !== undefined
  }

  stopTurn() {
    this.guard(() => post('/api/stop'))
  }

  answer(approval: Approval, allow: boolean, always = false) {
    approval.status = allow ? 'allowed' : 'denied'
    this.guard(() => post('/api/approve', { id: approval.id, allow, always }))
  }

  async queue(action: 'edit' | 'asap' | 'now' | 'remove', index: number) {
    await this.guard(() => post('/api/queue', { action, index }))
  }
  cyclePermission() {
    const order = ['default', 'yolo', 'yolo_plus', 'plan']
    const now = order.indexOf(this.state?.permission || 'default')
    this.setPermission(order[(now + 1) % order.length])
  }
  async setPermission(mode: string) {
    const data = await this.guard(() => post<{ notice: string }>('/api/mode', { permission: mode }))
    if (data?.notice) this.toast(data.notice, 'ok', 2.5)
  }

  async setWork(mode: string) {
    const data = await this.guard(() => post<{ notice: string }>('/api/mode', { work: mode }))
    if (data?.notice) this.toast(data.notice, 'ok', 2.5)
  }

  async openSession(id: string) {
    this.drawer = false
    if (id === this.state?.session_id) return
    this.switching = 'Открываю сессию…'
    const done = await this.guard(() => post<any>('/api/sessions/open', { id }))
    // refused (a toast says why), or continued here through the import preview (a window opens): no restart comes
    if (done === undefined || done?.continued || done?.same) this.switching = ''
  }

  async newSession() {
    this.drawer = false
    this.switching = 'Новая сессия…'
    const done = await this.guard(() => post('/api/sessions/new'))
    if (done === undefined) this.switching = ''
  }

  async openProject(path: string) {
    this.drawer = false
    this.switching = 'Открываю проект…'
    const done = await this.guard(() => post('/api/projects/open', { path }))
    if (done === undefined) this.switching = ''
  }

  async useModel(row: ModelRow, key?: string) {
    if (key && row.key_env) {
      const saved = await this.guard(() => post('/api/models/key', { env: row.key_env, key }))
      if (saved === undefined) return false
    }
    const data = await this.guard(() => post<{ ok: boolean; need_key?: string; window?: boolean }>('/api/models/use', { index: row.index }))
    if (!data) return false
    if (data.need_key) return 'key'
    if (data.window) return true          // an action row: [unicore] opens its own window
    this.switching = 'Переключаю модель…'
    return true
  }
}

function fromHistory(messages: any[]): Item[] {
  const items: Item[] = []
  const steps = new Map<string, Extract<Item, { kind: 'step' }>>()
  for (const message of messages) {
    if (message.role === 'user') {
      const text = String(message.content || '')
      if (text) items.push({ kind: 'user', id: next(), text })
    } else if (message.role === 'assistant') {
      if (message.content) items.push({ kind: 'assistant', id: next(), text: String(message.content), streaming: false })
      for (const tool of message.tools || []) {
        const step: Extract<Item, { kind: 'step' }> = {
          kind: 'step', id: next(), callId: tool.id || '', name: tool.name, label: tool.label || tool.name, short: tool.name,
          args: tool.arguments || {}, diff: null, status: 'ok', mark: '', output: '', approval: null, started: 0,
        }
        items.push(step)
        if (tool.id) steps.set(tool.id, step)
      }
    } else if (message.role === 'tool') {
      const step = steps.get(message.tool_call_id)
      if (step) {
        const mark = String(message.mark || '')
        step.status = mark.startsWith('✗') ? 'fail' : 'ok'
        step.mark = mark.replace(/^[✓✗]\s*[·:]?\s*/, '')
        step.output = String(message.content || '')
      }
    }
  }
  return items
}

export const app = new App()
