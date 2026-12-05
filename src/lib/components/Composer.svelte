<script lang="ts">
  import { app } from '../store.svelte'
  import Icon from './Icon.svelte'
  import { get } from '../api'
  import { THEMES } from '../theme'
  import { fromDataTransfer, fromInput, size } from '../attach'

  let area: HTMLTextAreaElement
  let menuIndex = $state(0)

  const PERMISSIONS = [
    { key: 'default', label: 'Спрашивать', hint: 'Спрашивает перед каждой правкой файла и командой' },
    { key: 'yolo', label: 'YOLO', hint: 'Правит файлы сам, перед командами спрашивает' },
    { key: 'yolo_plus', label: 'YOLO+', hint: 'Правит файлы и запускает команды сам; веб — с вопросом' },
    { key: 'plan', label: 'План', hint: 'Только читает проект и предлагает план, ничего не меняет' },
  ]
  const WORK = [
    { key: 'single', label: 'Один', hint: 'Один агент делает всё сам' },
    { key: 'multi', label: 'Workflow', hint: 'Команда исполнителей работает параллельно — для больших задач' },
    { key: 'ultra', label: 'Pro', hint: 'Агент сам решает, когда позвать исполнителей' },
  ]
  const work = $derived(app.state?.ultra ? 'ultra' : app.state?.work === 'multi' ? 'multi' : 'single')
  const caption = $derived(
    app.composer === '' && !app.busy ? 'Enter — отправить · Shift+Enter — новая строка · ↑ — прошлое сообщение · @ — файл · / — команды' :
    (PERMISSIONS.find((m) => m.key === app.state?.permission)?.hint || '') +
    (work !== 'single' ? ' · ' + WORK.find((m) => m.key === work)!.hint.toLowerCase() : ''))

  // The input floats over the conversation: the conversation leaves room for it (--composer-h)
  let wrap: HTMLDivElement
  $effect(() => {
    if (!wrap) return
    const observer = new ResizeObserver(() =>
      document.documentElement.style.setProperty('--composer-h', wrap.offsetHeight + 12 + 'px'))
    observer.observe(wrap)
    return () => observer.disconnect()
  })

  // The window's own: what the terminal draws as its own screens, the app has as windows — /models (the model
  // picker), its own tab of the private edition, /theme, /fonts and /settings (the app's settings). Everything else is
  // [unicore]'s own code, run as it is.
  const settings = (tab: 'look' | 'work') => () => { app.settingsTab = tab; app.modal = 'settings' }
  const NATIVE: Record<string, () => void> = {
    '/models': () => { app.modelsTab = 'models'; app.modal = 'models' },
    '/theme': settings('look'), '/themes': settings('look'), '/fonts': settings('look'), '/font': settings('look'),
    '/settings': settings('work'),
    // the terminal's «Где работаем?» screen is the app's sidebar: the projects and «Добавить папку проекта»
    '/projects': () => { if (app.phone) app.drawer = true; else { app.prefs.sidebar = true; app.savePrefs() } app.toast('Проекты — слева: выберите папку или «Добавить папку проекта»', 'info', 5) },
  }
  // «/theme matrix»: the app's theme, by the terminal's own names
  function themeCommand(text: string) {
    const match = /^\/themes?\s+(\S+)$/i.exec(text)
    if (!match) return false
    const key = match[1].toLowerCase()
    if (!THEMES.some((theme) => theme.key === key)) { app.toast('Нет темы «' + key + '». Все темы — Настройки → Вид', 'error', 5); return true }
    app.prefs.theme = key
    app.savePrefs()
    app.toast('Тема: ' + (THEMES.find((theme) => theme.key === key)?.name || key), 'ok')
    return true
  }
  type Entry = { name: string; hint: string; insert: string; off: string; file?: boolean }
  const query = $derived(app.composer.startsWith('/') && !app.composer.includes('\n') ? app.composer : '')
  // «@» and a few letters: project files (the agent reads the path you name)
  const mention = $derived.by(() => {
    const match = /(^|\s)@([^\s@]*)$/.exec(app.composer)
    return match ? match[2] : null
  })
  let files = $state<string[]>([])
  let filesFor = ''
  $effect(() => {
    const word = mention
    if (word === null) { files = []; return }
    const timer = setTimeout(async () => {
      filesFor = word
      try {
        const answer = await get<{ files: string[] }>('/api/files?q=' + encodeURIComponent(word))
        if (filesFor === word) files = answer.files
      } catch { files = [] }
    }, 120)
    return () => clearTimeout(timer)
  })
  const matches = $derived.by((): Entry[] => {
    if (mention !== null) {
      const head = app.composer.slice(0, app.composer.length - mention.length - 1)
      return files.map((path) => ({ name: '@' + path, hint: '', insert: head + '@' + path + ' ', off: '', file: true }))
    }
    if (!query) return []
    const [word, ...rest] = query.split(' ')
    const lower = word.toLowerCase()
    if (rest.length) {
      // the command is typed: its suggestions (/compact now, /theme nord…)
      const command = app.commands.find((c) => c.name === lower || c.aliases.includes(lower))
      const typed = rest.join(' ').toLowerCase()
      return (command?.suggestions || []).filter((s) => s.toLowerCase().startsWith(typed) && s !== typed)
        .slice(0, 12).map((s) => ({ name: command!.name + ' ' + s, hint: '', insert: command!.name + ' ' + s, off: '' }))
    }
    return app.commands
      .filter((c) => c.name.startsWith(lower) || c.aliases.some((a) => a.startsWith(lower)) || (lower.length > 2 && c.help.toLowerCase().includes(lower.slice(1))))
      // the command typed by its name first, then names that start so, then those that only mention the word
      // (a command + Enter once ran «/models», whose description mentioned that word and which stood first)
      .map((c, index) => ({ c, rank: c.name === lower || c.aliases.includes(lower) ? 0 : c.name.startsWith(lower) ? 1 : c.aliases.some((a) => a.startsWith(lower)) ? 2 : 3, index }))
      .sort((x, y) => x.rank - y.rank || x.index - y.index)
      .map((entry) => entry.c)
      .slice(0, 60)
      .map((c) => ({ name: c.name, hint: c.help, insert: c.name + (c.arguments ? ' ' : ''), off: c.unavailable }))
  })

  // The input grows with the text up to ~40% of the window, then scrolls inside with its own scrollbar; the place
  // you are reading or typing stays put while it grows (no jump to the top on every key)
  let overflowing = $state(false)
  $effect(() => {
    app.composer
    if (!area) return
    const limit = Math.max(120, Math.min(420, Math.round(window.innerHeight * 0.4)))
    const top = area.scrollTop
    const atEnd = area.selectionStart >= area.value.length
    area.style.height = 'auto'
    const full = area.scrollHeight
    area.style.height = Math.min(full, limit) + 'px'
    overflowing = full > limit
    area.scrollTop = atEnd ? area.scrollHeight : top
  })
  $effect(() => {
    matches.length
    menuIndex = 0
  })
  // what can run now changes with the session (busy, a model, a goal): fresh each time «/» opens the menu
  let lastSlash = false
  $effect(() => {
    const slash = app.composer === '/'
    if (slash && !lastSlash) app.loadCommands()
    lastSlash = slash
  })

  let walking = -1                         // which earlier message ↑ shows (-1: none)

  function start(char: string) {
    app.composer = (app.composer && !app.composer.endsWith(' ') ? app.composer + ' ' : app.composer) + char
    area?.focus()
  }

  export function focus() {
    area?.focus()
  }

  // ---------------------------------------------------------------- attachments: pick, paste, drag in
  let fileInput: HTMLInputElement
  let folderInput: HTMLInputElement
  let attachMenu = $state(false)
  const hasFiles = $derived(app.attachments.length > 0)
  const uploading = $derived(app.attachments.some((one) => one.status === 'uploading'))

  function picked(input: HTMLInputElement) {
    app.attach(fromInput(input))
    input.value = ''
    attachMenu = false
    area?.focus()
  }
  function paste(event: ClipboardEvent) {
    const data = event.clipboardData
    if (!data || !data.files?.length) return
    // a picture or a file copied in Finder: attached; text keeps pasting as text
    if (data.getData('text/plain') && !Array.from(data.files).some((file) => file.type.startsWith('image/'))) return
    event.preventDefault()
    fromDataTransfer(data).then((files) => app.attach(files))
  }
  // the whole window takes a drop (a file or a folder from Finder, Explorer, Files on a tablet)
  $effect(() => {
    let depth = 0
    const carries = (event: DragEvent) => Array.from(event.dataTransfer?.types || []).includes('Files')
    const enter = (event: DragEvent) => { if (!carries(event)) return; event.preventDefault(); depth++; app.dropping = true }
    const over = (event: DragEvent) => { if (!carries(event)) return; event.preventDefault(); if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy' }
    const leave = (event: DragEvent) => { if (!carries(event)) return; depth = Math.max(0, depth - 1); if (!depth) app.dropping = false }
    const drop = (event: DragEvent) => {
      if (!carries(event)) return
      event.preventDefault(); depth = 0; app.dropping = false
      if (event.dataTransfer) fromDataTransfer(event.dataTransfer).then((files) => { app.attach(files); area?.focus() })
    }
    window.addEventListener('dragenter', enter); window.addEventListener('dragover', over)
    window.addEventListener('dragleave', leave); window.addEventListener('drop', drop)
    return () => {
      window.removeEventListener('dragenter', enter); window.removeEventListener('dragover', over)
      window.removeEventListener('dragleave', leave); window.removeEventListener('drop', drop)
    }
  })

  async function submit() {
    const text = app.composer.trim()
    if (!text && hasFiles) {
      if (await app.send('')) app.composer = ''
      return
    }
    if (!text) return
    const native = text.startsWith('/') && !text.includes(' ') ? NATIVE[text.toLowerCase()] : undefined
    if (native) {
      app.composer = ''
      native()
      return
    }
    if (themeCommand(text)) { app.composer = ''; return }
    const sent = await app.send(text)
    if (sent) app.composer = ''
  }

  function pick(entry: Entry) {
    if (entry.file || entry.insert.endsWith(' ') ) {
      app.composer = entry.insert
      area?.focus()
      return
    }
    app.composer = entry.insert
    submit()
  }

  $effect(() => {
    if (!app.visionAsk) return
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') { event.preventDefault(); app.visionAsk?.resolve('cancel') } }
    window.addEventListener('keydown', escape, true)
    return () => window.removeEventListener('keydown', escape, true)
  })

  function keydown(event: KeyboardEvent) {
    if (matches.length) {
      if (event.key === 'ArrowDown') { event.preventDefault(); menuIndex = (menuIndex + 1) % matches.length; return }
      if (event.key === 'ArrowUp') { event.preventDefault(); menuIndex = (menuIndex - 1 + matches.length) % matches.length; return }
      if (event.key === 'Tab') {
        event.preventDefault()
        app.composer = matches[menuIndex].insert
        return
      }
      if (event.key === 'Escape' && mention !== null) { event.preventDefault(); files = []; app.composer = app.composer + ' '; return }
      if (event.key === 'Enter' && !event.shiftKey && app.composer.trim() !== matches[menuIndex].insert.trim()) {
        event.preventDefault()
        pick(matches[menuIndex])
        return
      }
    }
    // ↑ in an empty input (or while walking): your earlier messages, as in the terminal; ↓ back
    if ((event.key === 'ArrowUp' || event.key === 'ArrowDown') && !event.shiftKey && (app.composer === '' || walking >= 0)
        && area && !area.value.slice(0, area.selectionStart).includes('\n')) {
      const sent = app.items.filter((item: any) => item.kind === 'user' && typeof item.text === 'string').map((item: any) => item.text)
      if (sent.length) {
        event.preventDefault()
        walking = event.key === 'ArrowUp' ? Math.min(sent.length - 1, walking + 1) : walking - 1
        app.composer = walking >= 0 ? sent[sent.length - 1 - walking] : ''
        return
      }
    }
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') walking = -1
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      const mod = event.metaKey || event.ctrlKey
      if (app.prefs.send === 'enter' || mod) {
        event.preventDefault()
        submit()
      }
    }
    // Esc stops the agent only when nothing else is open (a window takes its own Esc)
    if (event.key === 'Escape' && app.busy && !app.composer && !app.modal && !app.dialog && !app.pending) app.stopTurn()
  }

</script>

<div class="wrap" bind:this={wrap}>
  {#if app.state?.plan?.length}
    {@const plan = app.state.plan}
    <!-- the agent's plan, as the row above the terminal's input: done / current / to do -->
    <div class="plan" title={plan.map((step) => (step.status === 'done' ? '✓ ' : step.status === 'in_progress' ? '◐ ' : '○ ') + step.text).join('\n')}>
      <span class="plan-head">План {plan.filter((step) => step.status === 'done').length}/{plan.length}</span>
      {#each plan as step, index (index)}
        <span class="plan-step {step.status}">{step.status === 'done' ? '✓' : step.status === 'in_progress' ? '◐' : '○'} {step.text}</span>
      {/each}
    </div>
  {/if}
  {#if app.state?.queued?.length}
    <!-- messages typed while the agent works: each with the terminal's three buttons, and remove -->
    <div class="queue">
      {#each app.state.queued as item, index (index)}
        <div class="q" class:asap={item.asap}>
          <Icon name="clock" size={13} />
          <span class="q-text">{item.text}</span>
          <span class="q-when">{item.asap ? 'после текущего шага' : 'после ответа'}</span>
          <button title="Вернуть в поле ввода и поправить" onclick={() => app.queue('edit', index)}>✎</button>
          <button class:on={item.asap} title="Отдать агенту после текущего шага, не прерывая ответ (ещё раз — обратно)" onclick={() => app.queue('asap', index)}>▸</button>
          <button title="Сейчас: остановить ответ и отправить это" onclick={() => app.queue('now', index)}>↑</button>
          <button title="Убрать из очереди" onclick={() => app.queue('remove', index)}>✕</button>
        </div>
      {/each}
    </div>
  {/if}
  {#if app.status}
    <div class="status"><span class="pulse"></span>{app.status}</div>
  {/if}
  {#if app.state?.background?.length}
    <div class="bg">
      <span class="bg-note">в фоне</span>
      {#each app.state.background as item (item.index)}
        <button class="chip {item.kind} {item.status}" class:live={item.kind === 'workflow' && app.busy} title={item.kind === 'workflow' ? 'Что делают исполнители (Ctrl+O)' : 'Подробнее'}
          onclick={() => item.kind === 'workflow' ? (app.workflowOpen = true) : app.openBackground(item.index)}>{#if item.kind === 'workflow'}<Icon name="layers" size={12} />{/if}{item.kind === 'workflow' ? item.label.replace(/^[◆✓]\s*/, '') : item.label}</button>
      {/each}
    </div>
  {/if}
  <div class="box glass regular" class:busy={app.busy}>
    {#if mention !== null && !matches.length}
      <div class="menu glass thick"><div class="empty">{mention ? 'Нет файлов с «' + mention + '»' : 'Ищу файлы проекта…'}</div></div>
    {:else if matches.length}
      <div class="menu glass thick">
        {#each matches as entry, index (entry.name)}
          <button class:active={index === menuIndex} class:off={!!entry.off} title={entry.off || entry.hint} onmousedown={(e) => { e.preventDefault(); pick(entry) }}>
            {#if entry.file}
              {@const cut = entry.name.lastIndexOf('/')}
              <span class="name file"><span class="dir">{entry.name.slice(1, cut + 1)}</span>{entry.name.slice(cut + 1)}</span>
            {:else}
              <span class="name">{entry.name}</span><span class="hint">{entry.off || entry.hint}</span>
            {/if}
          </button>
        {/each}
      </div>
    {/if}
    {#if hasFiles}
      <div class="files" role="list" aria-label="Вложения">
        {#each app.attachments as one (one.key)}
          <div class="file" class:image={one.image && one.preview} class:error={one.status === 'error'} role="listitem" title={one.error || one.name}>
            {#if one.image && one.preview}
              <img src={one.preview} alt={one.name} />
            {:else}
              <span class="file-icon"><Icon name={one.image ? 'image' : one.name.includes('/') ? 'folder' : 'file'} size={16} /></span>
              <span class="file-text"><span class="file-name">{one.name.split('/').pop()}</span><span class="file-size">{one.status === 'error' ? 'не загрузилось' : one.name.includes('/') ? one.name.split('/')[0] + ' · ' + size(one.size) : size(one.size)}</span></span>
            {/if}
            {#if one.status === 'uploading'}<span class="spin" aria-label="загружается"></span>{/if}
            <button class="file-x" title="Убрать" aria-label={'Убрать ' + one.name} onclick={() => app.removeAttachment(one.key)}><Icon name="x" size={11} /></button>
          </div>
        {/each}
      </div>
    {/if}
    <textarea
      onpaste={paste}
      class:overflowing
      bind:this={area}
      bind:value={app.composer}
      onkeydown={keydown}
      rows="1"
      placeholder={app.phone ? (app.busy ? 'Добавить к задаче…' : 'Сообщение или «/»') : app.busy ? 'Добавить к задаче — уйдёт, когда агент закончит текущий шаг' : 'Опишите задачу или наберите «/» для команд'}
      spellcheck="false"
    ></textarea>
    <div class="bar">
      <div class="quick">
        <div class="attach">
          <button class="key" class:on={attachMenu} title="Прикрепить файлы, папку или фото — или перетащите их в окно, или вставьте (⌘V)" aria-label="Прикрепить"
            onclick={() => (attachMenu = !attachMenu)}><Icon name="clip" size={16} /></button>
          {#if attachMenu}
            <div class="attach-menu glass thick" role="menu">
              <button role="menuitem" onclick={() => fileInput.click()}><Icon name="file" size={15} />Файлы или фото…</button>
              {#if !app.phone}<button role="menuitem" onclick={() => folderInput.click()}><Icon name="folder" size={15} />Папку…</button>{/if}
            </div>
          {/if}
          <input bind:this={fileInput} type="file" multiple hidden onchange={() => picked(fileInput)} />
          <input bind:this={folderInput} type="file" hidden webkitdirectory onchange={() => picked(folderInput)} />
        </div>
        <button class="key" title="Команды — то же, что набрать «/»" onclick={() => start('/')}>/</button>
        <button class="key" title="Указать файл проекта — то же, что набрать «@»" onclick={() => start('@')}>@</button>
      </div>
      <div class="seg" role="radiogroup" aria-label="Права">
        {#each PERMISSIONS as mode (mode.key)}
          <button role="radio" aria-checked={app.state?.permission === mode.key} class:on={app.state?.permission === mode.key}
            class:warn={mode.key.startsWith('yolo')} title={mode.hint} onclick={() => app.setPermission(mode.key)}>{mode.label}</button>
        {/each}
      </div>
      <div class="seg" role="radiogroup" aria-label="Как работать">
        {#each WORK as mode (mode.key)}
          <button role="radio" aria-checked={work === mode.key} class:on={work === mode.key} title={mode.hint}
            onclick={() => app.setWork(mode.key)}>{mode.label}</button>
        {/each}
      </div>
      <div class="boost">
        <button class="pill secure" class:on={app.state?.secure} onclick={() => app.send('/secure')}
          title="SECURE — опасное агенту запрещено, установка и скачивание спрашивают даже в YOLO+, промпт-инъекции помечены. Клик — включить или выключить; Настройки → Работа — SECURE PRO">{app.state?.secure_pro ? 'SECURE PRO' : 'SECURE'}</button>
        <button class="pill extreme" class:on={app.state?.extreme} onclick={() => app.send('/extreme')}
          title="EXTREME — максимум от модели без раздувания: чистый контекст, раннее сжатие, память рядом, разбор каждого хода, экономная работа. Клик — включить или выключить">EXTREME</button>
        <button class="pill rage" class:on={app.state?.rage || !!app.state?.ragegoal} onclick={() => app.send('/rage')}
          title="RAGE — всё, что может модель: самые длинные ответы, долгое ожидание, до 120 шагов, строгая проверка. Клик — включить или выключить">{app.state?.ragegoal ? app.state.ragegoal.trim() : 'RAGE'}</button>
      </div>
      <div class="spacer"></div>
      <!-- one round button: stop while the agent works and nothing is typed, send otherwise -->
      {#if app.busy && !app.composer.trim()}
        <button class="stop" title="Остановить (Esc)" onclick={() => app.stopTurn()}><Icon name="stop" size={14} /></button>
      {:else}
        <button class="send" disabled={(!app.composer.trim() && !hasFiles) || uploading} title={uploading ? 'Вложения загружаются…' : app.busy ? 'Добавить к задаче (Enter)' : 'Отправить (Enter)'} onclick={submit}><Icon name="send" size={16} /></button>
      {/if}
    </div>
  </div>
  <div class="caption">{caption}
  </div>
</div>
{#if app.dropping}
  <div class="drop" aria-hidden="true"><div class="drop-card"><Icon name="clip" size={26} /><b>Отпустите, чтобы прикрепить</b><span>файлы, папки и фото — агент их увидит</span></div></div>
{/if}
{#if app.visionAsk}
  {@const ask = app.visionAsk}
  <div class="veil-v" role="presentation" onclick={() => ask.resolve('cancel')}></div>
  <div class="vision glass thick" role="alertdialog" aria-modal="true" aria-labelledby="vision-title">
    <div class="vision-icon"><Icon name="eye" size={22} /></div>
    <h3 id="vision-title">Модель не видит изображения</h3>
    <p>{ask.model ? '«' + ask.model + '» работает только с текстом.' : 'Эта модель работает только с текстом.'} {ask.reason ? ask.reason[0].toUpperCase() + ask.reason.slice(1) : ''}</p>
    <p class="dim">Можно отправить фото как файлы — агент получит пути к ним и сможет, например, прочитать их размер или передать другой программе, но не увидит, что на них.</p>
    <div class="vision-buttons">
      <button class="secondary" onclick={() => ask.resolve('cancel')}>Отменить отправку</button>
      <button class="primary" onclick={() => ask.resolve('file')}>Отправить как файлы</button>
    </div>
  </div>
{/if}

<style>
  .wrap { position: absolute; left: 0; right: 0; bottom: 0; z-index: 3; padding: 18px max(28px, calc((100% - var(--column)) / 2 + 28px)) 10px;
    background: linear-gradient(to bottom, transparent, var(--bg) 26px); }
  :global([data-look='glass']) .wrap { background: linear-gradient(to bottom, transparent 45%, rgb(var(--bg-rgb) / 0.96) 80%); padding-bottom: 4px; }
  .caption { text-align: center; color: var(--dim); font-size: 0.76em; padding-top: 7px; min-height: 1.4em; }
  :global([data-look='glass']) .box { border-radius: 26px; }
  :global([data-look='glass']) .box:focus-within { border-color: rgb(var(--accent-rgb) / 0.55);
    box-shadow: inset 0 1px 0 var(--rim-top), inset 0 -1px 0 var(--rim-bottom), var(--glass-shadow), 0 0 0 4px rgb(var(--accent-rgb) / 0.16), 0 10px 50px rgb(var(--accent-rgb) / 0.22); }
  :global([data-look='glass']) .seg { border-radius: 99px; background: rgb(var(--deep-rgb) / 0.45); }
  :global([data-look='glass']) .seg button { border-radius: 99px; padding: 4px 9px; }
  :global([data-look='glass']) .seg button.on { background: rgb(var(--surface-rgb) / 0.9); box-shadow: inset 0 1px 0 var(--rim-top), 0 1px 4px rgb(0 0 0 / 0.25); }
  :global([data-look='glass']) .send, :global([data-look='glass']) .stop { border-radius: 99px; width: 34px; height: 34px; }
  :global([data-look='glass']) .send:not(:disabled) { box-shadow: inset 0 1px 0 rgb(255 255 255 / 0.35), 0 4px 16px rgb(var(--accent-rgb) / 0.45); }
  :global([data-look='glass']) .menu { border-radius: 18px; bottom: calc(100% + 10px); }
  /* inside the glass input a nested blur does nothing, so the menu is solid: no text shows through it */
  :global(:root[data-look='glass']) .box .menu:global(.glass.thick) { background: rgb(var(--surface-rgb)); }
  :global([data-look='glass']) .chip { border-radius: 99px; background: rgb(var(--surface-rgb) / 0.55); -webkit-backdrop-filter: blur(16px); backdrop-filter: blur(16px); }
  .queue { display: flex; flex-direction: column; gap: 4px; padding: 0 2px 8px; }
  .q { display: flex; align-items: center; gap: 8px; padding: 5px 8px 5px 10px; border: 1px solid var(--border); border-radius: 10px; background: var(--surface); color: var(--dim); font-size: 0.86em; }
  :global([data-look='glass']) .q { background: rgb(var(--surface-rgb) / 0.6); -webkit-backdrop-filter: blur(16px); backdrop-filter: blur(16px); border-radius: 14px; }
  .q.asap { border-color: var(--accent-line); }
  .q-text { flex: 1; min-width: 0; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .q-when { flex: none; font-size: 0.9em; }
  .q button { flex: none; width: 26px; height: 24px; border: 0; border-radius: 7px; background: transparent; color: var(--dim); font: inherit; cursor: pointer; }
  .q button:hover, .q button.on { background: var(--hover); color: var(--text); }
  .q button.on { color: var(--accent); }
  .plan { display: flex; align-items: center; gap: 12px; padding: 0 8px 8px; font-size: 0.84em; color: var(--dim); white-space: nowrap; overflow: hidden; }
  .plan-head { flex: none; font-weight: 650; color: var(--text-2); }
  .plan-step { overflow: hidden; text-overflow: ellipsis; flex: 0 1 auto; min-width: 3em; }
  .plan-step.done { opacity: 0.6; }
  .plan-step.in_progress { color: var(--accent); flex: 0 0 auto; max-width: 60%; }
  .box { position: relative; border: 1px solid var(--border-strong); background: var(--surface); border-radius: 16px; box-shadow: var(--shadow); transition: border-color 0.15s, box-shadow 0.15s; }
  .box:focus-within { border-color: var(--accent-line); box-shadow: var(--shadow), 0 0 0 3px var(--accent-soft); }
  textarea { display: block; width: 100%; border: 0; outline: 0; resize: none; background: transparent; color: var(--text); font: inherit; line-height: 1.5; padding: 14px 16px 6px; max-height: min(420px, 40vh); overflow-y: hidden;
    scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; overscroll-behavior: contain; }
  textarea.overflowing { overflow-y: auto; padding-right: 10px;
    -webkit-mask-image: linear-gradient(to bottom, transparent 0, black 14px); mask-image: linear-gradient(to bottom, transparent 0, black 14px); }
  textarea::-webkit-scrollbar { width: 6px; }
  textarea::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 6px; border: 0; }
  textarea::placeholder { color: var(--dim); }
  /* A phone: the input from edge to edge, 16px text (a phone's browser zooms into smaller fields), the mode rows scroll sideways
     under the thumb instead of wrapping into four lines, the key hints go (there are no keys) */
  :global([data-phone='yes']) .wrap { padding: 12px 2px 2px; }
  :global([data-phone='yes']) textarea { font-size: 16px; padding: 12px 14px 4px; }
  :global([data-phone='yes']) .bar { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; padding: 6px 6px 8px; gap: 6px; -webkit-overflow-scrolling: touch; }
  :global([data-phone='yes']) .bar::-webkit-scrollbar { display: none; }
  :global([data-phone='yes']) .bar > * { flex: none; }
  :global([data-phone='yes']) .spacer { display: none; }
  :global([data-phone='yes']) .send, :global([data-phone='yes']) .stop { position: sticky; right: 0; width: 38px; height: 38px; margin-left: auto; box-shadow: -10px 0 14px 4px rgb(var(--surface-rgb) / 0.92); }
  :global([data-phone='yes']) .seg button { padding: 7px 11px; }
  :global([data-phone='yes']) .pill { padding-top: 6px; padding-bottom: 6px; }
  :global([data-phone='yes']) .caption { display: none; }
  :global([data-phone='yes']) .key { width: 34px; height: 34px; }
  :global([data-phone='yes']) .q-when { display: none; }
  :global([data-phone='yes']) .q button { width: 32px; height: 30px; }
  .quick { display: flex; gap: 2px; }
  .key { width: 26px; height: 28px; border: 0; border-radius: 9px; background: transparent; color: var(--dim); font: 600 0.95em var(--mono); cursor: pointer; }
  .key:hover { background: var(--hover); color: var(--text); }
  .key:focus-visible { outline: 2px solid var(--accent-line); }
  .menu .name.file { font-family: var(--mono); font-size: 0.92em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: ltr; }
  .menu .dir { color: var(--dim); }
  .menu .empty { padding: 10px 14px; color: var(--dim); font-size: 0.88em; }
  .bar { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; row-gap: 6px; padding: 6px 8px 8px 10px; }
  @media (max-width: 980px) { .wrap { padding-left: 14px; padding-right: 14px; } }
  .seg { display: flex; background: var(--bg-deep); border-radius: 9px; padding: 2px; gap: 2px; }
  .seg button { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.8em; padding: 4px 9px; border-radius: 7px; cursor: pointer; }
  .seg button:hover { color: var(--text); }
  .seg button.on { background: var(--surface-2); color: var(--text); box-shadow: 0 1px 2px rgb(0 0 0 / 0.2); }
  .seg button.on.warn { color: var(--amber); }
  .spacer { flex: 1; }
  .boost { display: flex; gap: 4px; }
  .pill { border: 1px solid var(--border); background: transparent; color: var(--dim); font: inherit; font-size: 0.7em; font-weight: 700;
    letter-spacing: 0.06em; padding: 3px 8px; border-radius: 99px; cursor: pointer; }
  .pill:hover { color: var(--text); border-color: var(--border-strong); }
  .pill.extreme.on { background: #5b2bd8; border-color: #5b2bd8; color: #fff; box-shadow: 0 0 12px rgb(91 43 216 / 0.45); }
  .pill.secure.on { background: #1f7a4d; border-color: #1f7a4d; color: #fff; box-shadow: 0 0 12px rgb(31 122 77 / 0.45); }
  .pill.rage.on { background: #b3261e; border-color: #b3261e; color: #fff; box-shadow: 0 0 12px rgb(179 38 30 / 0.45); }
  .send, .stop { width: 32px; height: 32px; border-radius: 10px; border: 0; display: grid; place-items: center; cursor: pointer; }
  .send { background: var(--accent); color: var(--on-accent); }
  .send:disabled { background: var(--surface-2); color: var(--dim); cursor: default; }
  .stop { background: var(--red-soft); color: var(--red); }
  .menu { position: absolute; bottom: calc(100% + 8px); left: 0; right: 0; background: var(--surface); border: 1px solid var(--border-strong); border-radius: 12px; box-shadow: var(--shadow); padding: 4px; max-height: 300px; overflow: auto; z-index: 5; }
  .menu button { display: flex; width: 100%; gap: 12px; align-items: baseline; border: 0; background: transparent; color: var(--text); font: inherit; padding: 7px 10px; border-radius: 8px; cursor: pointer; text-align: left; }
  .menu button.active, .menu button:hover { background: var(--accent-soft); }
  .name { font-family: var(--mono); font-size: 0.92em; flex: none; min-width: 9ch; }
  .hint { color: var(--dim); font-size: 0.88em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .menu button.off { opacity: 0.5; }
  .status { display: flex; align-items: center; gap: 8px; padding: 0 6px 8px; font-size: 0.85em; color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pulse { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); flex: none; animation: pulse 1.2s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: 0.3; } }
  .bg { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 4px 8px; }
  .chip { display: inline-flex; align-items: center; gap: 6px; border: 1px solid var(--border); background: var(--surface); color: var(--text-2); font: inherit; font-family: var(--mono); font-size: 0.78em; padding: 3px 10px; border-radius: 99px; cursor: pointer; max-width: 360px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chip:hover { border-color: var(--accent-line); color: var(--text); }
  .chip.workflow { color: var(--accent); font-family: inherit; }
  .chip.workflow.live :global(svg) { animation: breathe 1.6s ease-in-out infinite; }
  .chip.failed { color: var(--red); }
  .bg-note { font-size: 0.75em; color: var(--dim); align-self: center; }
  .wf { display: inline-flex; align-items: center; gap: 7px; margin: 0 0 8px 2px; padding: 5px 10px 5px 9px; border-radius: 99px; border: 1px solid var(--border);
    background: var(--surface); color: var(--text-2); font: inherit; font-size: 0.82em; cursor: pointer; box-shadow: var(--shadow); transition: border-color 0.15s; animation: rise 0.2s ease-out; }
  .wf:hover { border-color: var(--accent-line); color: var(--text); }
  .wf.live { color: var(--accent); border-color: var(--accent-line); }
  .wf.live :global(svg:first-child) { animation: breathe 1.6s ease-in-out infinite; }
  @keyframes breathe { 50% { opacity: 0.45; } }
  /* attachments */
  .files { display: flex; gap: 8px; padding: 10px 12px 0; overflow-x: auto; scrollbar-width: none; }
  .files::-webkit-scrollbar { display: none; }
  .file { position: relative; flex: none; display: flex; align-items: center; gap: 9px; height: 52px; max-width: 220px; padding: 0 30px 0 10px;
    border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2); animation: pop 0.22s cubic-bezier(.2,.9,.3,1.2); }
  .file.image { width: 52px; padding: 0; overflow: hidden; }
  .file.image img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .file.error { border-color: var(--red); }
  .file-icon { width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); flex: none; }
  .file-text { display: flex; flex-direction: column; min-width: 0; line-height: 1.25; }
  .file-name { font-size: 0.84em; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-size { font-size: 0.72em; color: var(--dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-x { position: absolute; top: 4px; right: 4px; width: 20px; height: 20px; border-radius: 50%; border: 0; display: grid; place-items: center;
    background: rgb(0 0 0 / 0.55); color: #fff; cursor: pointer; opacity: 0.85; transition: opacity 0.15s, transform 0.15s; }
  .file-x:hover { opacity: 1; transform: scale(1.08); }
  .spin { position: absolute; inset: 0; margin: auto; width: 18px; height: 18px; border-radius: 50%; border: 2px solid rgb(var(--accent-rgb) / 0.25); border-top-color: var(--accent); animation: spin 0.8s linear infinite; }
  .file:not(.image) .spin { inset: auto 30px auto auto; position: relative; margin: 0; }
  @keyframes spin { to { transform: rotate(360deg); } }
  @keyframes pop { from { transform: scale(0.85); opacity: 0; } to { transform: scale(1); opacity: 1; } }
  .attach { position: relative; }
  .key.on { background: var(--hover); color: var(--text); }
  .attach-menu { position: absolute; bottom: calc(100% + 10px); left: 0; min-width: 190px; padding: 4px; border: 1px solid var(--border-strong); border-radius: 12px; background: var(--surface); box-shadow: var(--shadow); z-index: 6;
    animation: rise 0.16s ease-out; }
  .attach-menu button { display: flex; align-items: center; gap: 10px; width: 100%; border: 0; background: transparent; color: var(--text); font: inherit; font-size: 0.9em; padding: 8px 10px; border-radius: 8px; cursor: pointer; text-align: left; }
  .attach-menu button:hover { background: var(--accent-soft); }
  @keyframes rise { from { transform: translateY(4px); opacity: 0; } to { transform: none; opacity: 1; } }
  .drop { position: fixed; inset: 0; z-index: 50; display: grid; place-items: center; background: rgb(var(--accent-rgb) / 0.08); border: 2px dashed rgb(var(--accent-rgb) / 0.55);
    border-radius: 14px; margin: 8px; pointer-events: none; animation: fade 0.15s ease-out; }
  .drop-card { display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 22px 30px; border-radius: 18px; background: var(--surface); box-shadow: var(--shadow); color: var(--text); }
  .drop-card :global(svg) { color: var(--accent); }
  .drop-card span { color: var(--dim); font-size: 0.86em; }
  @keyframes fade { from { opacity: 0; } to { opacity: 1; } }
  .veil-v { position: fixed; inset: 0; z-index: 60; background: rgb(0 0 0 / 0.32); animation: fade 0.15s ease-out; }
  .vision { position: fixed; z-index: 61; left: 50%; top: 50%; transform: translate(-50%, -50%); width: min(440px, calc(100vw - 32px)); padding: 22px 22px 18px;
    border-radius: 18px; border: 1px solid var(--border-strong); background: var(--surface); box-shadow: 0 24px 80px rgb(0 0 0 / 0.35); animation: zoom 0.2s cubic-bezier(.2,.9,.3,1.15); }
  @keyframes zoom { from { opacity: 0; transform: translate(-50%, -48%) scale(0.96); } to { opacity: 1; transform: translate(-50%, -50%) scale(1); } }
  .vision-icon { width: 42px; height: 42px; border-radius: 12px; display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); margin-bottom: 12px; }
  .vision h3 { margin: 0 0 8px; font-size: 1.05em; }
  .vision p { margin: 0 0 8px; color: var(--text-2); font-size: 0.9em; line-height: 1.45; }
  .vision p.dim { color: var(--dim); font-size: 0.84em; }
  .vision-buttons { display: flex; justify-content: flex-end; gap: 8px; margin-top: 16px; }
  .vision-buttons button { border-radius: 10px; padding: 8px 14px; font: inherit; font-size: 0.9em; cursor: pointer; border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); }
  .vision-buttons .primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
  :global([data-motion='off']) .file, :global([data-motion='off']) .vision, :global([data-motion='off']) .drop, :global([data-motion='off']) .attach-menu { animation: none; }
</style>
