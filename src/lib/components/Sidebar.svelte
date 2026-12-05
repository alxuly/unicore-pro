<script lang="ts">
  import { app, type Session } from '../store.svelte'
  import { pickFolder } from '../native'
  import { phoneHome, toComputers, toOther, inPhoneApp } from '../api'
  import { EDITION, flavorName } from '../edition'
  import Icon from './Icon.svelte'

  let filter = $state('')
  let showAll = $state(false)

  const groups = $derived.by(() => {
    const words = filter.trim().toLowerCase()
    const list = app.sessions.filter((s) => !words || s.title.toLowerCase().includes(words))
    const now = new Date()
    const day = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
    const named: [string, Session[]][] = [['Сегодня', []], ['Вчера', []], ['Эта неделя', []], ['Раньше', []]]
    for (const session of list) {
      const time = Date.parse(session.updated_at || session.created_at) || 0
      const index = time >= day ? 0 : time >= day - 864e5 ? 1 : time >= day - 6 * 864e5 ? 2 : 3
      named[index][1].push(session)
    }
    return named.filter(([, items]) => items.length)
  })

  const others = $derived(app.projects.filter((p) => !p.current))
  const shownOthers = $derived(showAll ? others : others.slice(0, 6))

  async function addProject() {
    const path = await pickFolder()
    if (path) app.openProject(path)
    else if (path === null) app.modal = 'project'
  }

  function ago(value: string) {
    const time = Date.parse(value)
    if (!time) return ''
    const minutes = Math.round((Date.now() - time) / 60000)
    if (minutes < 1) return 'сейчас'
    if (minutes < 60) return minutes + ' мин'
    const hours = Math.round(minutes / 60)
    if (hours < 24) return hours + ' ч'
    const days = Math.round(hours / 24)
    return days + ' д'
  }
  // «mac.tail1234.ts.net» → «mac»; an address stays whole
  const short = (computer: string) => (new RegExp('^[0-9.]+$').test(computer) ? computer : computer.split('.')[0])
</script>

<aside class="side glass">
  <div class="top">
    <!-- led from another device (`unicore remote`): which [unicore] of which computer this is -->
    <div class="brand">[unicore]{#if app.state?.remote?.flavor !== 'unicore'}<span>{EDITION.mark}</span>{/if}
      {#if app.state?.remote}<small title="Этот [unicore] работает на компьютере {app.state.remote.computer}">{short(app.state.remote.computer)}</small>{/if}</div>
    <button class="icon-btn" title="Скрыть панель (Ctrl+B)" onclick={() => { if (app.phone) app.drawer = false; else { app.prefs.sidebar = false; app.savePrefs() } }}><Icon name="sidebar" /></button>
  </div>

  <button class="new" onclick={() => app.newSession()}><Icon name="plus" size={15} /> Новая сессия <kbd>Ctrl N</kbd></button>

  <div class="search">
    <Icon name="search" size={14} />
    <input placeholder="Найти сессию" bind:value={filter} />
  </div>

  <div class="scroll">
    {#if app.state}
      <div class="project current">
        <div class="project-line" title={app.state.project}>
          <Icon name="folder" size={15} /><span class="pname">{app.state.project_name}</span>
        </div>
        {#each groups as [title, sessions] (title)}
          <div class="when">{title}</div>
          {#each sessions as session (session.id)}
            <button class="session" class:on={session.current} disabled={!session.available && !session.current}
              title={session.available || session.current ? session.title : session.reason}
              onclick={() => app.openSession(session.id)}>
              <span class="stitle">{session.title}</span>
              <span class="sago">{ago(session.updated_at)}</span>
            </button>
          {/each}
        {:else}
          <div class="empty">{filter ? 'Ничего не найдено' : 'Сессий пока нет'}</div>
        {/each}
      </div>
    {/if}

    <div class="section">
      <span>Другие проекты</span>
      <button class="icon-btn small" title="Добавить папку проекта" onclick={addProject}><Icon name="folder-plus" size={15} /></button>
    </div>
    {#each shownOthers as project (project.path)}
      <button class="project-row" title={project.path} onclick={() => app.openProject(project.path)}>
        <Icon name="folder" size={14} /><span class="pname">{project.name}</span>
      </button>
    {/each}
    {#if others.length > 6}
      <button class="more" onclick={() => (showAll = !showAll)}>{showAll ? 'Свернуть' : `Ещё ${others.length - 6}`}</button>
    {/if}
    <button class="project-row add" onclick={addProject}><Icon name="plus" size={14} /> Добавить папку проекта</button>
  </div>

  {#each app.state?.remote?.others || [] as item (item.port)}
    <!-- the other [unicore] of the same computer is open to this device too: one tap away, with its own key and look -->
    <a class="other" href={`${location.protocol}//${location.hostname}:${item.port}/` + (phoneHome ? '#home=' + encodeURIComponent(phoneHome) : '')}
       onclick={(event) => { if (toOther(item.port)) event.preventDefault() }}><Icon name="server" size={14} /> {flavorName(item.flavor)} этого компьютера</a>
  {/each}
  <div class="foot">
    {#if phoneHome || inPhoneApp}<button class="foot-btn" title="Список компьютеров" onclick={toComputers}><Icon name="server" size={15} /> Компьютеры</button>{/if}
    <button class="foot-btn" onclick={() => (app.modal = 'settings')}><Icon name="gear" size={15} /> Настройки</button>
    <button class="foot-btn" title="Портрет и журнал самообучения (Ctrl+J)" onclick={() => { app.learningTab = 'portrait'; app.modal = 'learning' }}><Icon name="brain" size={15} /> Обучение</button>
    <span class="status" class:off={!app.online} title={(app.online ? 'Связь с [unicore] есть' : 'Нет связи с [unicore]') + (app.state?.version ? ' · R' + app.state.version : '')}></span>
    {#if app.prefs.sidebarWidth >= 300}<span class="ver">{app.state?.version ? 'R' + app.state.version : ''}</span>{/if}
  </div>
</aside>

<style>
  .side { height: 100%; display: flex; flex-direction: column; background: var(--bg-deep); border-right: 1px solid var(--border); min-width: 0; border-radius: var(--r-pane); overflow: hidden; }
  :global([data-look='glass']) .side { background: rgb(var(--deep-rgb) / var(--glass-alpha)); }
  :global([data-look='glass']) .new { border-radius: 14px; background: rgb(var(--surface-rgb) / 0.55); border-color: var(--rim-side); box-shadow: inset 0 1px 0 var(--rim-top); }
  :global([data-look='glass']) .search { border-radius: 12px; }
  :global([data-look='glass']) .session, :global([data-look='glass']) .project-row { border-radius: 10px; }
  :global([data-look='glass']) .session.on { background: rgb(var(--accent-rgb) / 0.18); box-shadow: inset 0 1px 0 var(--rim-top); }
  :global([data-look='glass']) .foot { border-top-color: var(--rim-side); }
  .top { display: flex; align-items: center; justify-content: space-between; padding: 14px 12px 10px 16px; -webkit-app-region: drag; }
  .brand { font-family: var(--mono); font-weight: 700; color: var(--accent); font-size: 1.05em; }
  .other { display: flex; align-items: center; gap: 8px; margin: 0 10px 8px; padding: 8px 10px; border: 1px solid var(--border); border-radius: 10px; color: var(--text-2); font-size: 0.86em; text-decoration: none; }
  .other:hover { color: var(--text); border-color: var(--accent-line); }
  .brand small { font-family: var(--sans); font-weight: 500; font-size: 0.72em; color: var(--dim); margin-left: 8px; }
  .brand span { font-family: var(--sans); font-size: 0.62em; margin-left: 6px; padding: 1px 6px; border-radius: 99px; background: var(--accent-soft); text-transform: uppercase; letter-spacing: 0.05em; vertical-align: 2px; }
  .icon-btn { border: 0; background: transparent; color: var(--dim); width: 28px; height: 28px; border-radius: 7px; display: grid; place-items: center; cursor: pointer; -webkit-app-region: no-drag; }
  .icon-btn:hover { background: var(--hover); color: var(--text); }
  .icon-btn.small { width: 24px; height: 24px; }
  .new { margin: 4px 10px 8px; display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 9px; border: 1px solid var(--border-strong); background: var(--surface); color: var(--text); font: inherit; cursor: pointer; }
  .new:hover { border-color: var(--accent-line); }
  .new kbd { margin-left: auto; font-size: 0.75em; color: var(--dim); font-family: var(--mono); }
  .search { margin: 0 10px 8px; display: flex; align-items: center; gap: 7px; padding: 6px 9px; border-radius: 8px; background: var(--hover); color: var(--dim); }
  .search input { flex: 1; min-width: 0; border: 0; outline: 0; background: transparent; color: var(--text); font: inherit; font-size: 0.9em; }
  .scroll { flex: 1; overflow-y: auto; padding: 0 6px 10px; }
  .project-line { display: flex; align-items: center; gap: 8px; padding: 8px 10px 4px; color: var(--text); font-weight: 600; }
  .pname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .when { font-size: 0.8em; font-weight: 600; color: var(--dim); padding: 10px 10px 3px 32px; }
  .session { display: flex; align-items: center; gap: 8px; width: 100%; border: 0; background: transparent; color: var(--text-2); font: inherit; font-size: 0.9em; text-align: left; padding: 6px 10px 6px 32px; border-radius: 7px; cursor: pointer; }
  .session:hover { background: var(--hover); color: var(--text); }
  .session.on { background: var(--accent-soft); color: var(--text); }
  .session:disabled { opacity: 0.45; cursor: default; }
  .stitle { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sago { color: var(--dim); font-size: 0.82em; flex: none; }
  .empty { color: var(--dim); font-size: 0.88em; padding: 6px 10px 6px 32px; }
  .section { display: flex; align-items: center; justify-content: space-between; padding: 16px 6px 4px 10px; font-size: 0.8em; font-weight: 600; color: var(--dim); }
  .project-row { display: flex; align-items: center; gap: 8px; width: 100%; border: 0; background: transparent; color: var(--text-2); font: inherit; font-size: 0.9em; text-align: left; padding: 6px 10px; border-radius: 7px; cursor: pointer; }
  .project-row:hover { background: var(--hover); color: var(--text); }
  .project-row.add { color: var(--dim); }
  .who { margin-left: auto; font-size: 0.7em; color: var(--accent); }
  .more { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.85em; padding: 4px 10px 4px 32px; cursor: pointer; }
  .more:hover { color: var(--text); }
  .foot { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; padding: 8px 10px; border-top: 1px solid var(--border); }
  .foot-btn { display: flex; align-items: center; gap: 7px; border: 0; background: transparent; color: var(--text-2); font: inherit; font-size: 0.9em; padding: 6px 8px; border-radius: 7px; cursor: pointer; }
  .foot-btn:hover { background: var(--hover); color: var(--text); }
  .status { width: 8px; height: 8px; border-radius: 50%; background: var(--green); margin-left: auto; }
  .status.off { background: var(--red); }
  .ver { font-size: 0.75em; color: var(--dim); font-family: var(--mono); }
</style>
