<script lang="ts">
  import { app, type ModelRow } from '../store.svelte'
  import { post } from '../api'
  import Modal from './Modal.svelte'
  import Icon from './Icon.svelte'
  import { onMount } from 'svelte'

  let query = $state('')
  let index = $state(0)
  let keyFor = $state<ModelRow | null>(null)
  let keyValue = $state('')
  let busy = $state(false)
  let addServer = $state(false)
  let server = $state({ title: '', url: '', key: '' })

  onMount(() => {
    app.loadModels()
  })

  // Groups stay with their models; a search keeps a group's header when any of its models match.
  const rows = $derived.by(() => {
    const words = query.trim().toLowerCase()
    if (!words) return app.models.filter((r) => r.kind !== 'note')
    const out: ModelRow[] = []
    let group: ModelRow | null = null
    for (const row of app.models) {
      if (row.kind === 'group') { group = row; continue }
      if (row.kind === 'note') continue
      if ((row.title + ' ' + row.note + ' ' + row.badges.join(' ')).toLowerCase().includes(words)) {
        if (group) { out.push(group); group = null }
        out.push(row)
      }
    }
    return out
  })
  // a model of this computer's Ollama goes from the disk in two clicks: the bin, then «Удалить?»
  let removing = $state(-1)
  let busyRemove = $state(false)
  async function remove(row: ModelRow) {
    if (removing !== row.index) { removing = row.index; return }
    busyRemove = true
    const result = await app.guard(() => post<{ ok: boolean; removed: string[]; freed: number; problem: string; rows: ModelRow[] }>('/api/models/remove', { index: row.index }))
    busyRemove = false
    removing = -1
    if (!result) return
    app.models = result.rows
    const freed = result.freed ? ' · освобождено ~' + (result.freed / 1e9).toFixed(1) + ' ГБ' : ''
    app.toast(result.problem ? result.problem : 'Удалено: ' + result.removed.join(', ') + freed, result.problem ? 'error' : 'ok', 5)
  }
  const selectable = $derived(rows.filter((r) => r.kind === 'model' || r.kind === 'action' || r.kind === 'readonly'))

  $effect(() => {
    query
    index = 0
  })


  async function choose(row: ModelRow) {
    if (row.kind === 'action') {
      if (row.action === 'setup:custom') { addServer = true; return }
      if (row.action.startsWith('refresh:')) return refresh(row.action.slice(8))
      if (row.action.startsWith('key:') || row.action === 'setup:openai') {
        const provider = row.action === 'setup:openai' ? 'openai' : row.action.slice(4)
        keyFor = { ...row, key_env: provider === 'openai' ? 'UNICORE_OPENAI_KEY' : provider === 'nvidia' ? 'UNICORE_NVIDIA_KEY' : row.key_env }
        return
      }
      app.modal = ''
      await app.useModel(row)
      return
    }
    if (row.current) return app.toast('Эта модель уже отвечает в этой сессии.', 'info', 2.5)
    if (row.needs_key) { keyFor = row; return }
    busy = true
    const result = await app.useModel(row)
    busy = false
    if (result === 'key') keyFor = row
    else if (result) app.modal = ''
  }

  async function saveKey() {
    if (!keyFor || !keyValue.trim()) return
    busy = true
    if (keyFor.kind === 'model') {
      const result = await app.useModel(keyFor, keyValue.trim())
      busy = false
      if (result === true) app.modal = ''
      return
    }
    const saved = await app.guard(() => post('/api/models/key', { env: keyFor!.key_env, key: keyValue.trim() }))
    busy = false
    if (saved !== undefined) {
      app.toast('Ключ сохранён', 'ok')
      keyFor = null
      keyValue = ''
      app.loadModels()
    }
  }

  async function refresh(provider: string) {
    busy = true
    const result = await app.guard(() => post<{ ok: boolean; error?: string; count?: number }>('/api/models/refresh', { provider }))
    busy = false
    if (result?.ok) app.toast('Моделей: ' + result.count, 'ok')
    else if (result?.error) app.toast(result.error, 'error', 5)
    app.loadModels()
  }

  async function saveServer() {
    busy = true
    const result = await app.guard(() => post('/api/models/server', server))
    busy = false
    if (result !== undefined) {
      addServer = false
      server = { title: '', url: '', key: '' }
      app.loadModels()
    }
  }

  function keydown(event: KeyboardEvent) {
    if (keyFor || addServer) return
    if (event.key === 'ArrowDown') { event.preventDefault(); index = Math.min(index + 1, selectable.length - 1); scroll() }
    if (event.key === 'ArrowUp') { event.preventDefault(); index = Math.max(index - 1, 0); scroll() }
    if (event.key === 'Enter' && selectable[index]) { event.preventDefault(); choose(selectable[index]) }
  }
  function scroll() {
    requestAnimationFrame(() => document.querySelector('.models .row.active')?.scrollIntoView({ block: 'nearest' }))
  }
  function close() {
    if (keyFor) keyFor = null
    else if (addServer) addServer = false
    else app.modal = ''
  }
  const k = (n: number) => (n >= 1000 ? Math.round(n / 1024) + 'K' : String(n))
</script>

<Modal onclose={close} width={720} top>
  {#if keyFor}
    <div class="form">
      <h3><Icon name="key" /> Ключ для {keyFor.provider === 'nvidia' ? 'NVIDIA NIM' : keyFor.provider === 'openai' ? 'OpenAI' : keyFor.provider}</h3>
      <p class="hint">Ключ сохранится в хранилище ключей этого компьютера и не покажется в окне.</p>
      <!-- svelte-ignore a11y_autofocus -->
      <input type="password" placeholder={keyFor.provider === 'nvidia' ? 'nvapi-…' : 'sk-…'} bind:value={keyValue} autofocus onkeydown={(e) => e.key === 'Enter' && saveKey()} />
      <div class="actions">
        <button onclick={() => (keyFor = null)}>Назад</button>
        <button class="primary" disabled={busy || !keyValue.trim()} onclick={saveKey}>{keyFor.kind === 'model' ? 'Сохранить и переключить' : 'Сохранить'}</button>
      </div>
    </div>
  {:else if addServer}
    <div class="form">
      <h3><Icon name="server" /> Свой сервер (OpenAI-совместимый)</h3>
      <input placeholder="Название (необязательно)" bind:value={server.title} />
      <input placeholder="Адрес, например http://192.168.1.20:8000/v1" bind:value={server.url} />
      <input type="password" placeholder="Ключ (если сервер его требует)" bind:value={server.key} />
      <div class="actions">
        <button onclick={() => (addServer = false)}>Назад</button>
        <button class="primary" disabled={busy || !server.url.trim()} onclick={saveServer}>Добавить</button>
      </div>
    </div>
  {:else}
    <div class="search">
      <Icon name="search" />
      <!-- svelte-ignore a11y_autofocus -->
      <input bind:value={query} placeholder="Модель или поставщик…" onkeydown={keydown} autofocus />
      {#if busy}<span class="spin"></span>{/if}
    </div>
    <div class="models">
      {#each rows as row (row.index)}
        {#if row.kind === 'group'}
          <div class="group">
            <span>{row.title}</span>
            {#each row.badges as badge}<span class="badge">{badge}</span>{/each}
            {#if row.note}<span class="gnote">{row.note}</span>{/if}
          </div>
        {:else if row.kind === 'note'}
          <div class="note">{row.title}</div>
        {:else}
          {@const position = selectable.indexOf(row)}
          <div class="line" class:removable={row.removable && !row.current}>
            <button class="row" class:active={position === index} class:current={row.current} class:action={row.kind === 'action'}
              onmouseenter={() => (index = position)} onclick={() => choose(row)}>
              <span class="name">{#if row.kind === 'action'}<Icon name="plus" size={13} />{/if}{row.title}</span>
              {#each row.badges.filter((b) => b !== 'текущая') as badge}<span class="badge" class:warn={badge === 'нужен ключ'}>{badge}</span>{/each}
              {#if row.context}<span class="ctx">{k(row.context)}</span>{/if}
              {#if row.current}<span class="cur"><Icon name="check" size={14} /></span>{/if}
            </button>
            {#if row.removable && !row.current}
              <button class="trash" class:ask={removing === row.index} disabled={busyRemove}
                title={removing === row.index ? 'Нажмите ещё раз — модель и её двойники …ctx удалятся с диска' : 'Удалить с этого компьютера'}
                onclick={() => remove(row)} onmouseleave={() => removing === row.index && !busyRemove && (removing = -1)}>
                <Icon name="trash" size={14} />{#if removing === row.index}<span>{busyRemove ? 'Удаляю…' : 'Удалить?'}</span>{/if}
              </button>
            {/if}
          </div>
        {/if}
      {:else}
        <div class="note">{app.models.length ? 'Ничего не найдено' : 'Загружаю список…'}</div>
      {/each}
    </div>
    <div class="foot"><kbd>↑↓</kbd> выбрать <kbd>↵</kbd> переключить <kbd>Esc</kbd> закрыть · смена модели продолжает разговор в новой сессии</div>
  {/if}
</Modal>

<style>
  .tabs { display: flex; gap: 4px; padding: 8px 10px 0; }
  .tabs button { display: inline-flex; align-items: center; gap: 6px; border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.86em; padding: 6px 12px; border-radius: 9px; cursor: pointer; position: relative; }
  .tabs button:hover { color: var(--text); }
  .tabs button.on { background: var(--surface-2); color: var(--text); }
  :global([data-look='glass']) .tabs button { border-radius: 99px; }
  .tabs .htab { color: #ff6b6b; font-weight: 600; letter-spacing: 0.06em; }
  .tabs .htab.on { background: rgb(255 42 42 / 0.16); color: #ff4d4d; box-shadow: inset 0 0 0 1px rgb(255 42 42 / 0.35); }
  .hmark { display: inline-grid; place-items: center; width: 18px; height: 18px; border-radius: 5px; background: linear-gradient(160deg, #ff4d4d, #8b0000);
    color: #fff6d6; font-size: 0.78em; font-weight: 800; letter-spacing: 0; }
  .ping { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); animation: ping 1.2s ease-in-out infinite; }
  @keyframes ping { 50% { opacity: 0.3; } }
  .search { display: flex; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); color: var(--dim); }
  .search input { flex: 1; border: 0; outline: 0; background: transparent; color: var(--text); font: inherit; font-size: 1.02em; }
  .spin { width: 14px; height: 14px; border: 2px solid var(--accent-soft); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .models { overflow-y: auto; padding: 6px; flex: 1; }
  .group { display: flex; align-items: center; gap: 8px; padding: 12px 10px 4px; font-size: 0.82em; font-weight: 600; color: var(--dim); }
  .gnote { text-transform: none; letter-spacing: 0; margin-left: auto; font-size: 1.1em; }
  .row { display: flex; align-items: center; gap: 8px; width: 100%; border: 0; background: transparent; color: var(--text); font: inherit; font-size: 0.92em; padding: 7px 10px; border-radius: 8px; cursor: pointer; text-align: left; }
  .row.active { background: var(--hover); }
  .line { position: relative; }
  .line.removable .row { padding-right: 44px; }
  .trash { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); display: flex; align-items: center; gap: 6px; height: 28px; min-width: 28px; justify-content: center;
    padding: 0 8px; border: 0; border-radius: 8px; background: transparent; color: var(--dim); font: inherit; font-size: 0.82em; cursor: pointer; opacity: 0; transition: opacity 0.12s, background 0.12s; }
  .line:hover .trash, .trash:focus-visible, .trash.ask { opacity: 1; }
  .trash:hover { background: var(--red-soft); color: var(--red); }
  .trash.ask { background: var(--red-soft); color: var(--red); font-weight: 600; }
  @media (hover: none) { .trash { opacity: 0.7; } }
  .row.current { background: var(--accent-soft); }
  .row.action { color: var(--text-2); }
  .name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: flex; align-items: center; gap: 6px; }
  .row:not(.action) .name { font-family: var(--mono); font-size: 0.95em; }
  .badge { font-size: 0.72em; padding: 1px 7px; border-radius: 99px; background: var(--surface-2); color: var(--text-2); white-space: nowrap; text-transform: none; letter-spacing: 0; }
  .badge.warn { background: var(--amber-soft); color: var(--amber); }
  .ctx { font-family: var(--mono); font-size: 0.78em; color: var(--dim); min-width: 4ch; text-align: right; }
  .cur { color: var(--accent); display: flex; }
  .note { color: var(--dim); font-size: 0.86em; padding: 8px 10px; }
  .foot { border-top: 1px solid var(--border); padding: 8px 14px; color: var(--dim); font-size: 0.78em; }
  kbd { font-family: var(--mono); background: var(--surface-2); padding: 0 5px; border-radius: 4px; margin: 0 3px 0 6px; }
  .form { padding: 18px 20px; display: flex; flex-direction: column; gap: 10px; }
  h3 { margin: 0 0 4px; display: flex; align-items: center; gap: 8px; font-size: 1.05em; }
  .hint { margin: 0; color: var(--dim); font-size: 0.88em; }
  .form input { border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); font: inherit; padding: 9px 12px; border-radius: 9px; outline: 0; }
  .form input:focus { border-color: var(--accent-line); }
  .actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 6px; }
  .actions button { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; padding: 7px 14px; border-radius: 9px; cursor: pointer; }
  .actions .primary { background: var(--accent); color: var(--on-accent); border-color: transparent; font-weight: 600; }
  .actions button:disabled { opacity: 0.5; cursor: default; }
  :global([data-look='glass']) .row { border-radius: 12px; }
  :global([data-look='glass']) .form input { border-radius: 14px; background: rgb(var(--deep-rgb) / 0.5); }
  :global([data-look='glass']) .actions button { border-radius: 99px; }
</style>
