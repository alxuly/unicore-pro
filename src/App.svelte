<script lang="ts">
  import { onMount, untrack } from 'svelte'
  import { app } from './lib/store.svelte'
  import { inTauri, deskApp, fromLocation, setBackend } from './lib/api'
  import { EDITION } from './lib/edition'
  import { backendInfo, checkUpdates, onBackend, pickFolder, startBackend, type BackendInfo } from './lib/native'
  import Sidebar from './lib/components/Sidebar.svelte'
  import TopBar from './lib/components/TopBar.svelte'
  import Transcript from './lib/components/Transcript.svelte'
  import Composer from './lib/components/Composer.svelte'
  import ModelPicker from './lib/components/ModelPicker.svelte'
  import Settings from './lib/components/Settings.svelte'
  import Palette from './lib/components/Palette.svelte'
  import ProjectPath from './lib/components/ProjectPath.svelte'
  import Welcome from './lib/components/Welcome.svelte'
  import UiDialog from './lib/components/UiDialog.svelte'
  import Help from './lib/components/Help.svelte'
  import Learning from './lib/components/Learning.svelte'
  import Workflow from './lib/components/Workflow.svelte'
  import Pair from './lib/components/Pair.svelte'

  const RECENT_KEY = 'unicore-pro.recent'
  let info = $state<BackendInfo>({ phase: 'idle' })
  let recent = $state<string[]>(readRecent())
  let composer: Composer | undefined = $state()
  let dragging = $state(false)

  function readRecent(): string[] {
    try {
      return JSON.parse(localStorage.getItem(RECENT_KEY) || '[]')
    } catch {
      return []
    }
  }

  function remember(path: string) {
    recent = [path, ...recent.filter((p) => p !== path)].slice(0, 12)
    try {
      localStorage.setItem(RECENT_KEY, JSON.stringify(recent))
    } catch {
      /* private mode */
    }
  }

  function connect(next: BackendInfo) {
    info = next
    if (next.phase === 'ready' && next.port && next.token) {
      setBackend({ base: `http://127.0.0.1:${next.port}`, token: next.token })
      app.start()
    } else if (next.phase !== 'ready') {
      app.close()
      setBackend(null)
      app.state = null
    }
  }

  async function begin(project: string) {
    remember(project)
    connect(await startBackend(project))
  }

  async function pick() {
    const path = await pickFolder()
    if (path) begin(path)
  }

  // The update channel, quietly, once the backend answers: at most every 6 hours; a new version is a hint, not a popup.
  // A browser on a phone or another computer, opened at `unicore remote`'s address: this device's own key (from
  // an earlier pairing), else the pairing screen.
  const DEVICE_KEY = 'unicore-pro.device'
  let pairing = $state<{ computer: string; flavor: string; version: string } | null>(null)
  async function remoteStart() {
    let token = ''
    try { token = localStorage.getItem(DEVICE_KEY) || '' } catch { /* private mode */ }
    try {
      const response = await fetch('/api/pair', { headers: token ? { 'X-Unicore-Token': token } : {} })
      const data = await response.json()
      if (!response.ok || !data.remote) throw new Error('not remote')
      if (data.paired && token) return paired(token)
      pairing = data
    } catch {
      info = { phase: 'error', message: 'Откройте окно из приложения ' + EDITION.short + ' или по адресу, который показывает «unicore remote» на компьютере.' }
    }
  }
  function paired(token: string) {
    try { localStorage.setItem(DEVICE_KEY, token) } catch { /* private mode: asks again next time */ }
    pairing = null
    setBackend({ base: location.origin, token })
    info = { phase: 'ready' }
    app.start()
  }


  let updatesAsked = false
  $effect(() => {
    const version = app.state?.version
    if (!deskApp || !version || updatesAsked || !app.prefs.autoUpdate) return
    updatesAsked = true
    const KEY = 'unicore-pro.updates-checked'
    if (Date.now() - Number(localStorage.getItem(KEY) || 0) < 6 * 3600 * 1000) return
    untrack(() => checkUpdates(version).then((status) => {
      localStorage.setItem(KEY, String(Date.now()))
      if (status && (status.app_newer || status.core_newer)) {
        app.updateBadge = true
        const what = status.app_newer ? 'приложение ' + status.app_latest : 'движок [unicore] ' + status.core_latest
        app.toast('Есть обновление: ' + what + ' — Настройки → Обновления', 'info', 10)
      }
    }).catch(() => {}))
  })

  onMount(() => {
    app.savePrefs()
    let unlisten: (() => void) | undefined
    if (inTauri) {
      onBackend(connect).then((stop) => (unlisten = stop))
      backendInfo().then((current) => {
        if (current.phase === 'idle' && recent[0]) begin(recent[0])
        else connect(current)
      })
    } else {
      const backend = fromLocation()
      if (backend) {
        setBackend(backend)
        info = { phase: 'ready' }
        app.start()
      } else if (location.protocol.startsWith('http')) remoteStart()
      else info = { phase: 'error', message: 'Откройте окно из приложения ' + EDITION.short + ' или по ссылке, которую печатает unicore chat --serve.' }
    }
    return () => {
      unlisten?.()
      app.close()
    }
  })

  // The project of the session goes to «Недавние» of the start screen.
  $effect(() => {
    const project = app.state?.project
    if (project) untrack(() => remember(project))
  })

  // phone or narrow window: follow the width
  $effect(() => {
    const query = window.matchMedia('(max-width: 700px)')
    const update = () => { app.phone = query.matches; document.documentElement.dataset.phone = query.matches ? 'yes' : ''; if (!query.matches) app.drawer = false }
    update()
    query.addEventListener('change', update)
    return () => query.removeEventListener('change', update)
  })
  const sideShown = $derived(app.phone ? app.drawer : app.prefs.sidebar)
  let lastEscape = 0
  function keydown(event: KeyboardEvent) {
    const mod = event.ctrlKey || event.metaKey
    const key = event.key.toLowerCase()
    if (mod && key === 'k') { event.preventDefault(); app.modal = app.modal === 'palette' ? '' : 'palette'; return }
    if (mod && key === '/') { event.preventDefault(); app.modal = app.modal === 'help' ? '' : 'help'; return }
    if (!app.state) return
    if (mod && key === 'n') { event.preventDefault(); app.newSession(); return }
    if (mod && key === 'm') { event.preventDefault(); app.modal = 'models'; return }
    if (mod && key === ',') { event.preventDefault(); app.modal = 'settings'; return }
    if (mod && key === 'j') { event.preventDefault(); app.learningTab = 'portrait'; app.modal = 'learning'; return }
    if (mod && key === 'o') { event.preventDefault(); app.workflowOpen = !app.workflowOpen; return }      // as Ctrl+O in the terminal
    if (mod && key === 'b') { event.preventDefault(); if (app.phone) app.drawer = !app.drawer; else { app.prefs.sidebar = !app.prefs.sidebar; app.savePrefs() } return }
    if (mod && key === 'l') { event.preventDefault(); composer?.focus(); return }
    // The terminal's own keys: Shift+Tab — rights round; F4 — models; F7 — thoughts; Esc Esc — rewind
    const typingInWindow = !!app.modal || !!app.dialog
    if (event.key === 'Tab' && event.shiftKey && !typingInWindow) { event.preventDefault(); app.cyclePermission(); return }
    if (event.key === 'F4') { event.preventDefault(); app.modal = 'models'; return }
    if (event.key === 'F7' && !typingInWindow) { event.preventDefault(); app.send('/thoughts'); return }
    if (event.key === 'Escape' && !typingInWindow && !app.busy && !app.pending && !app.composer) {
      const now = Date.now()
      if (now - lastEscape < 600) { lastEscape = 0; event.preventDefault(); app.send('/rewind'); return }
      lastEscape = now
    }
    // A question of the agent: Enter allows, Esc refuses — unless the person is typing.
    const pending = app.pending
    if (pending && !app.modal && !app.dialog && !app.composer.trim()) {
      if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); app.answer(pending, true) }
      else if (event.key === 'Escape') { event.preventDefault(); app.answer(pending, false) }
    }
  }

  function startDrag(event: PointerEvent) {
    dragging = true
    const startX = event.clientX
    const startWidth = app.prefs.sidebarWidth
    const move = (e: PointerEvent) => {
      app.prefs.sidebarWidth = Math.max(200, Math.min(460, startWidth + e.clientX - startX))
    }
    const up = () => {
      dragging = false
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
      app.savePrefs()
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
  }
</script>

<svelte:window onkeydown={keydown} />

{#if pairing}
  <Pair info={pairing} onpaired={paired} />
{:else if app.state?.attached}
  <div class="shell" class:dragging class:phone={app.phone} class:no-side={app.phone || !app.prefs.sidebar}
    style="--side: {!app.phone && app.prefs.sidebar ? app.prefs.sidebarWidth : 0}px">
    {#if sideShown}
      {#if app.phone}<button class="scrim" aria-label="Закрыть панель" onclick={() => (app.drawer = false)}></button>{/if}
      <div class="side"><Sidebar /></div>
      {#if !app.phone}<div class="grip" role="separator" aria-orientation="vertical" onpointerdown={startDrag}></div>{/if}
    {/if}
    <main>
      <TopBar />
      <Transcript />
      <Composer bind:this={composer} />
      {#if app.switching}
        <div class="switching"><div class="switch-card glass thick"><span class="spin"></span>{app.switching}</div></div>
      {/if}
      {#if !app.online}
        <div class="offline glass">Нет связи с [unicore] — переподключаюсь…</div>
      {/if}
    </main>
  </div>
{:else if info.phase === 'ready'}
  <div class="loading"><span class="spin"></span></div>
{:else}
  <Welcome {info} {recent} onopen={begin} onpick={pick} />
{/if}

<UiDialog />
{#if app.modal === 'models'}<ModelPicker />{/if}
{#if app.modal === 'settings'}<Settings />{/if}
{#if app.modal === 'palette'}<Palette />{/if}
{#if app.modal === 'project'}<ProjectPath />{/if}
{#if app.modal === 'help'}<Help />{/if}
{#if app.modal === 'learning'}<Learning />{/if}
{#if app.workflowOpen}<Workflow />{/if}

<div class="toasts">
  {#each app.toasts as toast (toast.id)}
    <div class="toast glass thick {toast.tone}">{toast.text}</div>
  {/each}
</div>

<style>
  /* A phone: the conversation takes the screen, the sidebar slides over it, the notch and the home bar keep clear */
  /* the phone app, while it reaches a computer */
  .shell.phone { height: 100dvh; padding: max(6px, env(safe-area-inset-top)) max(6px, env(safe-area-inset-right)) max(6px, env(safe-area-inset-bottom)) max(6px, env(safe-area-inset-left)); }
  .shell.phone main { height: calc(100dvh - max(6px, env(safe-area-inset-top)) - max(6px, env(safe-area-inset-bottom))); }
  .shell.phone .side { position: fixed; z-index: 40; top: max(6px, env(safe-area-inset-top)); bottom: max(6px, env(safe-area-inset-bottom)); left: max(6px, env(safe-area-inset-left));
    width: min(86vw, 330px); animation: drawer 0.18s ease-out; }
  @keyframes drawer { from { transform: translateX(-24px); opacity: 0; } }
  .scrim { position: fixed; inset: 0; z-index: 39; border: 0; background: rgb(0 0 0 / 0.5); }
  :global([data-phone='yes']) .toasts { left: 12px; right: 12px; bottom: auto; top: calc(env(safe-area-inset-top) + 62px); align-items: stretch; }
  :global([data-phone='yes']) .toast { max-width: none; }
  .shell { height: 100vh; display: grid; grid-template-columns: var(--side) auto 1fr; overflow: hidden; padding: var(--gap); }
  .shell.dragging { cursor: col-resize; user-select: none; }
  .side { min-width: 0; overflow: hidden; }
  .grip { width: max(4px, var(--gap)); margin: 0 -2px; cursor: col-resize; z-index: 2; border-radius: 4px; }
  /* the sidebar's edge resizes it: no bar of its own (it looked like a scrollbar), only the cursor says so */
  /* the conversation fills all of main and scrolls under the top bar and the input (Liquid Glass); the bars float */
  main { grid-column: 3; position: relative; min-width: 0; min-height: 0; height: calc(100vh - 2 * var(--gap)); }
  .switching { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; background: color-mix(in srgb, var(--bg) 45%, transparent); z-index: 4; }
  .switch-card { display: flex; align-items: center; gap: 10px; padding: 12px 18px; border-radius: 16px; color: var(--text-2); background: var(--surface); border: 1px solid var(--border); }
  .offline { position: absolute; top: calc(var(--bar-h) + 2 * var(--gap) + 8px); left: 50%; transform: translateX(-50%); background: var(--amber-soft); color: var(--amber); padding: 6px 14px; border-radius: 99px; font-size: 0.85em; z-index: 4; }
  .loading { height: 100vh; display: grid; place-items: center; }
  .spin { width: 18px; height: 18px; border: 2px solid var(--accent-soft); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .toasts { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 60; pointer-events: none; }
  .toast { background: var(--surface-2); color: var(--text); border: 1px solid var(--border-strong); padding: 9px 14px; border-radius: max(10px, var(--r-bar)); box-shadow: var(--shadow); font-size: 0.9em; max-width: 420px; animation: in 0.16s ease-out; }
  .toast.error { border-color: var(--red); color: var(--red); }
  .toast.ok { border-color: var(--green); }
  @keyframes in { from { transform: translateY(6px); opacity: 0; } }
</style>
