<script lang="ts">
  import { app } from '../store.svelte'
  import { THEMES } from '../theme'
  import { pickFolder } from '../native'
  import Modal from './Modal.svelte'
  import Icon from './Icon.svelte'

  type Entry = { group: string; title: string; hint?: string; icon: string; run: () => void }
  let query = $state('')
  let index = $state(0)

  const entries = $derived.by(() => {
    const list: Entry[] = [
      { group: 'Действия', title: 'Новая сессия', hint: 'Ctrl N', icon: 'plus', run: () => app.newSession() },
      { group: 'Действия', title: 'Сменить модель', hint: 'Ctrl M', icon: 'cpu', run: () => (app.modal = 'models') },
      { group: 'Действия', title: 'Открыть папку проекта…', icon: 'folder-plus', run: async () => {
        const path = await pickFolder()
        if (path) app.openProject(path)
        else if (path === null) app.modal = 'project'
      } },
      { group: 'Действия', title: 'Настройки и темы', hint: 'Ctrl ,', icon: 'gear', run: () => (app.modal = 'settings') },
      { group: 'Действия', title: 'Вид: стекло', icon: 'layers', run: () => { app.prefs.look = 'glass'; app.savePrefs() } },
      { group: 'Действия', title: 'Вид: классика', icon: 'layers', run: () => { app.prefs.look = 'classic'; app.savePrefs() } },
      { group: 'Действия', title: 'Подсказки и клавиши', hint: 'Ctrl /', icon: 'list', run: () => (app.modal = 'help') },
      { group: 'Действия', title: 'Портрет: что агент понял обо мне', hint: 'Ctrl J', icon: 'brain', run: () => { app.learningTab = 'portrait'; app.modal = 'learning' } },
      { group: 'Действия', title: 'Журнал самообучения', icon: 'list', run: () => { app.learningTab = 'journal'; app.modal = 'learning' } },
      { group: 'Действия', title: 'Права: Спрашивать', icon: 'shield', run: () => app.setPermission('default') },
      { group: 'Действия', title: 'Права: YOLO', icon: 'bolt', run: () => app.setPermission('yolo') },
      { group: 'Действия', title: 'Права: YOLO+', icon: 'bolt', run: () => app.setPermission('yolo_plus') },
      { group: 'Действия', title: 'Права: План', icon: 'list', run: () => app.setPermission('plan') },
      { group: 'Действия', title: 'Режим: Workflow', icon: 'layers', run: () => app.setWork('multi') },
      { group: 'Действия', title: 'Режим: Pro', icon: 'layers', run: () => app.setWork('ultra') },
      { group: 'Действия', title: 'Режим: один агент', icon: 'chat', run: () => app.setWork('single') },
      { group: 'Действия', title: (app.prefs.sidebar ? 'Скрыть' : 'Показать') + ' боковую панель', hint: 'Ctrl B', icon: 'sidebar', run: () => { app.prefs.sidebar = !app.prefs.sidebar; app.savePrefs() } },
    ]
    for (const command of app.commands)
      if (!command.unavailable) list.push({ group: 'Команды [unicore]', title: command.name, hint: command.help, icon: 'command', run: () => (command.arguments ? (app.composer = command.name + ' ') : app.send(command.name)) })
    for (const session of app.sessions)
      list.push({ group: 'Сессии', title: session.title, hint: session.current ? 'открыта' : '', icon: 'chat', run: () => app.openSession(session.id) })
    for (const project of app.projects)
      list.push({ group: 'Проекты', title: project.name, hint: project.path, icon: 'folder', run: () => app.openProject(project.path) })
    for (const theme of THEMES)
      list.push({ group: 'Темы', title: theme.name, icon: 'palette', run: () => { app.prefs.theme = theme.key; app.savePrefs() } })
    const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
    const found = words.length ? list.filter((e) => words.every((w) => (e.title + ' ' + (e.hint || '') + ' ' + e.group).toLowerCase().includes(w))) : list.filter((e) => e.group !== 'Темы' && e.group !== 'Команды [unicore]')
    return found.slice(0, 80)
  })

  $effect(() => {
    query
    index = 0
  })

  function run(entry: Entry) {
    app.modal = ''
    entry.run()
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'ArrowDown') { event.preventDefault(); index = Math.min(index + 1, entries.length - 1); scroll() }
    if (event.key === 'ArrowUp') { event.preventDefault(); index = Math.max(index - 1, 0); scroll() }
    if (event.key === 'Enter' && entries[index]) { event.preventDefault(); run(entries[index]) }
  }
  function scroll() {
    requestAnimationFrame(() => document.querySelector('.list .entry.active')?.scrollIntoView({ block: 'nearest' }))
  }
</script>

<Modal onclose={() => (app.modal = '')} width={640} top>
  <div class="search">
    <Icon name="command" />
    <!-- svelte-ignore a11y_autofocus -->
    <input bind:value={query} placeholder="Команда, сессия, проект или тема…" onkeydown={keydown} autofocus />
  </div>
  <div class="list">
    {#each entries as entry, i (entry.group + i + entry.title)}
      {#if i === 0 || entries[i - 1].group !== entry.group}<div class="group">{entry.group}</div>{/if}
      <button class="entry" class:active={i === index} onmouseenter={() => (index = i)} onclick={() => run(entry)}>
        <Icon name={entry.icon} size={15} />
        <span class="title">{entry.title}</span>
        {#if entry.hint}<span class="hint"><bdi>{entry.hint}</bdi></span>{/if}
      </button>
    {:else}
      <div class="none">Ничего не найдено</div>
    {/each}
  </div>
</Modal>

<style>
  .search { display: flex; align-items: center; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border); color: var(--dim); }
  .search input { flex: 1; border: 0; outline: 0; background: transparent; color: var(--text); font: inherit; font-size: 1.02em; }
  .list { overflow-y: auto; padding: 6px; }
  .group { padding: 10px 10px 4px; font-size: 0.82em; font-weight: 600; color: var(--dim); }
  .entry { display: flex; align-items: center; gap: 10px; width: 100%; border: 0; background: transparent; color: var(--text-2); font: inherit; font-size: 0.93em; padding: 7px 10px; border-radius: 8px; cursor: pointer; text-align: left; }
  .entry.active { background: var(--accent-soft); color: var(--text); }
  .title { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .hint { color: var(--dim); font-size: 0.82em; max-width: 45%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; }
  .none { color: var(--dim); padding: 14px; text-align: center; }
  :global([data-look='glass']) .entry { border-radius: 12px; }
</style>
