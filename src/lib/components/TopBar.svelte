<script lang="ts">
  import { app } from '../store.svelte'
  import Icon from './Icon.svelte'
  import ContextMeter from './ContextMeter.svelte'

  const title = $derived(app.sessions.find((s) => s.current)?.title || 'Новая сессия')
  const provider = $derived.by(() => {
    const url = app.state?.base_url || ''
    if (/nvidia/.test(url)) return 'NVIDIA'
    if (/openai\.com/.test(url)) return 'OpenAI'
    if (/127\.0\.0\.1|localhost/.test(url)) return 'локально'
    try {
      return new URL(url).hostname
    } catch {
      return ''
    }
  })
</script>

<header class="bar glass regular">
  {#if app.phone}
    <button class="icon-btn" title="Сессии и проекты" onclick={() => (app.drawer = true)}><Icon name="sidebar" /></button>
  {:else if !app.prefs.sidebar}
    <button class="icon-btn" title="Показать панель (Ctrl+B)" onclick={() => { app.prefs.sidebar = true; app.savePrefs() }}><Icon name="sidebar" /></button>
  {/if}
  <div class="where">
    <span class="project">{app.state?.project_name || ''}</span>
    <span class="sep">/</span>
    <span class="title">{title}</span>
  </div>
  <div class="spacer"></div>
  <ContextMeter />
  {#if app.state?.model_chip}
    <button class="chip" title="Состояние модели: видеокарта, память, процессор, скорость" onclick={() => app.modelState()}>{app.state.model_chip}</button>
  {/if}
  <button class="model" title="Модель (Ctrl+M)" onclick={() => (app.modal = 'models')}>
    <span class="dot" class:busy={app.busy}></span>
    <span class="mname">{app.state?.model || '…'}</span>
    {#if provider}<span class="prov">{provider}</span>{/if}
    <Icon name="down" size={13} />
  </button>
  <button class="icon-btn" class:live={!!app.state?.workflow && app.busy} title="Workflow — что делают исполнители (Ctrl+O)" aria-label="Workflow" onclick={() => (app.workflowOpen = !app.workflowOpen)}><Icon name="layers" /></button>
  <button class="icon-btn" title="Всё сразу: команды, сессии, проекты, темы (Ctrl+K)" onclick={() => (app.modal = 'palette')}><Icon name="command" /></button>
  <button class="icon-btn help" title="Подсказки и горячие клавиши (Ctrl+/)" onclick={() => (app.modal = 'help')}>?</button>
</header>

<style>
  .bar { position: absolute; top: 0; left: 0; right: 0; z-index: 3; height: var(--bar-h); display: flex; align-items: center; gap: 10px;
    padding: 0 10px 0 16px; background: var(--bg); border-bottom: 1px solid var(--border); border-radius: var(--r-bar); -webkit-app-region: drag; }
  :global([data-look='glass']) .bar { padding-left: 18px; }
  :global([data-look='glass']) .model, :global([data-look='glass']) .chip { border-radius: 99px; background: rgb(var(--surface-rgb) / 0.5); border-color: var(--rim-side); }
  .help { font-weight: 700; font-size: 0.95em; }
  .bar button { -webkit-app-region: no-drag; }
  .where { display: flex; align-items: baseline; gap: 6px; min-width: 0; overflow: hidden; flex: 1 1 auto; }
  .project { color: var(--text-2); font-size: 0.9em; white-space: nowrap; }
  .sep { color: var(--dim); }
  .title { color: var(--text); font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .spacer { flex: 1; }
  .chip { border: 1px solid var(--border); background: transparent; color: var(--text-2); font: inherit; font-size: 0.8em; padding: 4px 10px; border-radius: 99px; cursor: pointer; white-space: nowrap; font-variant-numeric: tabular-nums; }
  .chip:hover { border-color: var(--accent-line); color: var(--text); }
  
  .model { display: flex; align-items: center; gap: 7px; border: 1px solid var(--border); background: var(--surface); color: var(--text); font: inherit; font-size: 0.86em; padding: 5px 10px; border-radius: 9px; cursor: pointer; max-width: 380px; }
  .model:hover { border-color: var(--accent-line); }
  .mname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: var(--mono); font-size: 0.95em; }
  .prov { color: var(--dim); font-size: 0.9em; white-space: nowrap; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); flex: none; }
  .dot.busy { background: var(--accent); animation: glow 1.2s ease-in-out infinite; }
  @keyframes glow { 50% { opacity: 0.35; } }
  .icon-btn { border: 0; background: transparent; color: var(--dim); width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center; cursor: pointer; }
  .icon-btn:hover { background: var(--hover); color: var(--text); }
  /* a phone: the session's name, the context bar and the model — the rest is in the palette (⌘) */
  :global([data-phone='yes']) .bar { gap: 6px; padding: 0 6px 0 8px; }
  :global([data-phone='yes']) .project, :global([data-phone='yes']) .sep, :global([data-phone='yes']) .prov,
  :global([data-phone='yes']) .help, :global([data-phone='yes']) .chip { display: none; }
  :global([data-phone='yes']) .model { max-width: 34vw; padding: 5px 8px; }
  :global([data-phone='yes']) .icon-btn { width: 36px; height: 36px; }
  .icon-btn.live { color: var(--accent); position: relative; }
  .icon-btn.live::after { content: ''; position: absolute; top: 5px; right: 5px; width: 7px; height: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 0 2px var(--bg); animation: blip 1.4s ease-in-out infinite; }
  @keyframes blip { 50% { transform: scale(0.6); opacity: 0.5; } }
</style>
