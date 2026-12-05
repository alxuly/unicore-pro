<script lang="ts">
  // Workflow (5.12): the executors of the office in this turn — who does what right now; tap one to follow its
  // steps live, its task and its report. A sheet from the right on a computer, from the bottom on a phone.
  import { app } from '../store.svelte'
  import { get } from '../api'
  import { render } from '../markdown'
  import Icon from './Icon.svelte'

  type Lane = { id: string; number: number; role: string; role_label: string; lane: string; tone: string; state: string; status: string; steps: number; seconds: number; goal: string; who: string }
  type Flow = { active: boolean; running?: number; head: string; lanes: Lane[] }
  type Agent = { id: string; status: string; tone: string; steps: { mark: string; text: string }[]; count: number; running: string; report: string }

  let flow = $state<Flow | null>(null)
  let agent = $state<Agent | null>(null)
  let error = $state('')
  const chosen = $derived(app.workflowAgent ? flow?.lanes.find((lane) => lane.id === app.workflowAgent) || null : null)

  async function load() {
    try {
      flow = await get<Flow>('/api/workflow')
      error = ''
      if (app.workflowAgent) {
        if (flow.lanes.some((lane) => lane.id === app.workflowAgent)) agent = await get<Agent>('/api/workflow/agent?id=' + encodeURIComponent(app.workflowAgent))
        else { app.workflowAgent = ''; agent = null }
      }
    } catch (failure: any) {
      error = failure?.message || String(failure)
    }
  }
  // fresh while open: every second while anyone works, every five otherwise
  $effect(() => {
    app.workflowAgent
    load()
    let stopped = false
    let timer: number
    const tick = () => {
      if (stopped) return
      timer = window.setTimeout(async () => { await load(); tick() }, flow?.running || app.busy ? 1000 : 5000)
    }
    tick()
    return () => { stopped = true; window.clearTimeout(timer) }
  })
  $effect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault(); event.stopPropagation()
      if (app.workflowAgent) { app.workflowAgent = ''; agent = null } else app.workflowOpen = false
    }
    window.addEventListener('keydown', key, true)
    return () => window.removeEventListener('keydown', key, true)
  })

  const clock = (seconds: number) => {
    const s = Math.max(0, Math.round(seconds))
    return s < 60 ? s + ' с' : Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0')
  }
  const steps = (count: number) => count + ' ' + (count % 10 === 1 && count % 100 !== 11 ? 'шаг' : [2, 3, 4].includes(count % 10) && ![12, 13, 14].includes(count % 100) ? 'шага' : 'шагов')
  const toneLabel: Record<string, string> = { run: 'работает', ok: 'готово', done: 'готово', bad: 'сбой', stop: 'остановлен' }
  function open(lane: Lane) { app.workflowAgent = lane.id; agent = null; load() }
  function back() { app.workflowAgent = ''; agent = null }
  function close() { app.workflowOpen = false; app.workflowAgent = ''; agent = null }
</script>

<div class="veil" role="presentation" onclick={close}></div>
<aside class="sheet glass thick" aria-label="Workflow" class:phone={app.phone}>
  <header>
    {#if chosen}
      <button class="icon" title="Ко всем исполнителям (Esc)" aria-label="Назад" onclick={back}><Icon name="chevron" size={15} /></button>
      <div class="title"><b>{chosen.number} · {chosen.role_label}</b><span>{chosen.lane || 'исполнитель'}</span></div>
    {:else}
      <span class="logo"><Icon name="layers" size={17} /></span>
      <div class="title"><b>Workflow</b><span>{flow?.active ? flow.head.replace(/^[◆✓]\s*Workflow\s*·\s*/, '') : 'исполнители этой задачи'}</span></div>
    {/if}
    <button class="icon" title="Закрыть (Esc)" aria-label="Закрыть" onclick={close}><Icon name="x" size={15} /></button>
  </header>

  <div class="body">
    {#if error && !flow}
      <div class="empty"><p>Не удалось получить исполнителей: {error}</p></div>
    {:else if !flow}
      <div class="empty"><span class="spin"></span></div>
    {:else if chosen}
      <!-- one executor: live steps, its task, its report -->
      <div class="agent">
        <div class="now tone-{chosen.tone}">
          <span class="dot"></span>
          <span class="now-text">{agent?.status || chosen.status}</span>
          <span class="now-meta">{steps(agent?.count ?? chosen.steps)} · {clock(chosen.seconds)}</span>
        </div>
        {#if chosen.goal}
          <details class="goal"><summary>Задача</summary><p>{chosen.goal}</p></details>
        {/if}
        <ol class="steps">
          {#each agent?.steps || [] as step, index (index)}
            <li class="mark-{step.mark === '✓' ? 'ok' : step.mark === '✗' ? 'bad' : 'run'}">
              <span class="m">{#if step.mark === '◐'}<span class="spin small"></span>{:else if step.mark === '✓'}<Icon name="check" size={12} />{:else}<Icon name="x" size={12} />{/if}</span>
              <span class="t">{step.text}</span>
            </li>
          {:else}
            <li class="none">{chosen.tone === 'run' ? 'Знакомится с задачей…' : 'Шагов не было.'}</li>
          {/each}
        </ol>
        {#if agent?.report}
          <div class="report"><div class="report-head">Отчёт исполнителя</div><div class="md">{@html render(agent.report, false)}</div></div>
        {/if}
      </div>
    {:else if !flow.active}
      <div class="empty">
        <span class="big"><Icon name="layers" size={28} /></span>
        <h3>Исполнителей сейчас нет</h3>
        <p>Workflow — команда агентов на одной модели: главный раздаёт части задачи, исполнители работают параллельно, проверяющий смотрит результат. Здесь видно каждого — нажмите, чтобы следить за его шагами.</p>
        <div class="how">
          <button onclick={() => { app.setWork('multi'); close() }}><b>Workflow</b><span>команда на каждую задачу</span></button>
          <button onclick={() => { app.setWork('ultra'); close() }}><b>Pro</b><span>агент сам зовёт исполнителей</span></button>
        </div>
      </div>
    {:else}
      <ul class="lanes">
        {#each flow.lanes as lane (lane.id)}
          <li>
            <button class="lane tone-{lane.tone}" onclick={() => open(lane)}>
              <span class="num">{lane.number}</span>
              <span class="lane-main">
                <span class="lane-top"><b>{lane.role_label}</b>{#if lane.lane}<span class="lane-name">{lane.lane}</span>{/if}</span>
                <span class="lane-status">{#if lane.tone === 'run'}<span class="spin small"></span>{/if}{lane.status}</span>
                <span class="lane-meta">{toneLabel[lane.tone] || lane.state} · {steps(lane.steps)} · {clock(lane.seconds)}{lane.who ? ' · ' + lane.who : ''}</span>
              </span>
              <span class="go"><Icon name="chevron" size={14} /></span>
            </button>
          </li>
        {/each}
      </ul>
    {/if}
  </div>
</aside>

<style>
  .veil { position: fixed; inset: 0; z-index: 40; background: rgb(0 0 0 / 0.18); animation: fade 0.18s ease-out; }
  .sheet { position: fixed; z-index: 41; top: 10px; right: 10px; bottom: 10px; width: min(440px, calc(100vw - 20px)); display: flex; flex-direction: column;
    border: 1px solid var(--border-strong); border-radius: 18px; background: var(--surface); box-shadow: 0 24px 80px rgb(0 0 0 / 0.28); overflow: hidden;
    animation: slide 0.26s cubic-bezier(.2, .9, .25, 1); }
  .sheet.phone { top: auto; left: 0; right: 0; bottom: 0; width: auto; height: 86vh; border-radius: 18px 18px 0 0; animation: up 0.28s cubic-bezier(.2, .9, .25, 1); }
  @keyframes slide { from { transform: translateX(24px); opacity: 0; } to { transform: none; opacity: 1; } }
  @keyframes up { from { transform: translateY(40px); opacity: 0; } to { transform: none; opacity: 1; } }
  @keyframes fade { from { opacity: 0; } to { opacity: 1; } }
  header { display: flex; align-items: center; gap: 10px; padding: 14px 12px 12px 16px; border-bottom: 1px solid var(--border); }
  .logo { width: 32px; height: 32px; border-radius: 10px; display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); flex: none; }
  .title { flex: 1; min-width: 0; display: flex; flex-direction: column; line-height: 1.25; }
  .title b { font-size: 1em; }
  .title span { color: var(--dim); font-size: 0.82em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .icon { width: 30px; height: 30px; border: 0; border-radius: 9px; background: transparent; color: var(--dim); display: grid; place-items: center; cursor: pointer; flex: none; }
  .icon:hover { background: var(--hover); color: var(--text); }
  header .icon:first-child :global(svg) { transform: rotate(180deg); }
  .body { flex: 1; overflow-y: auto; padding: 12px; overscroll-behavior: contain; }
  .lanes { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
  .lane { width: 100%; display: flex; align-items: center; gap: 12px; padding: 12px; border: 1px solid var(--border); border-radius: 14px; background: var(--surface-2);
    color: var(--text); font: inherit; text-align: left; cursor: pointer; transition: border-color 0.15s, transform 0.15s, box-shadow 0.15s; animation: in 0.25s ease-out both; }
  .lane:hover { border-color: var(--accent-line); transform: translateY(-1px); box-shadow: var(--shadow); }
  @keyframes in { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
  .num { width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; font-weight: 700; font-size: 0.9em; flex: none;
    background: var(--bg-deep); color: var(--text-2); position: relative; }
  .tone-run .num { background: var(--accent-soft); color: var(--accent); }
  .tone-run .num::after { content: ''; position: absolute; inset: -3px; border-radius: 50%; border: 2px solid transparent; border-top-color: var(--accent); animation: spin 1s linear infinite; }
  .tone-ok .num, .tone-done .num { background: rgb(52 199 89 / 0.16); color: #2a9d4b; }
  .tone-bad .num { background: var(--red-soft); color: var(--red); }
  .lane-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
  .lane-top { display: flex; gap: 8px; align-items: baseline; min-width: 0; }
  .lane-name { color: var(--dim); font-size: 0.86em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .lane-status { display: flex; align-items: center; gap: 6px; font-size: 0.88em; color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .lane-meta { font-size: 0.76em; color: var(--dim); }
  .go { color: var(--dim); display: flex; }
  .agent { display: flex; flex-direction: column; gap: 12px; }
  .now { display: flex; align-items: center; gap: 10px; padding: 12px 14px; border-radius: 14px; background: var(--surface-2); border: 1px solid var(--border); }
  .now .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--dim); flex: none; }
  .now.tone-run .dot { background: var(--accent); animation: pulse 1.2s ease-in-out infinite; }
  .now.tone-ok .dot, .now.tone-done .dot { background: #34c759; }
  .now.tone-bad .dot { background: var(--red); }
  @keyframes pulse { 50% { opacity: 0.35; transform: scale(0.8); } }
  .now-text { flex: 1; font-size: 0.92em; }
  .now-meta { color: var(--dim); font-size: 0.78em; white-space: nowrap; }
  .goal { border: 1px solid var(--border); border-radius: 12px; padding: 8px 12px; background: var(--surface); }
  .goal summary { cursor: pointer; color: var(--text-2); font-size: 0.86em; font-weight: 600; }
  .goal p { margin: 8px 0 2px; color: var(--text-2); font-size: 0.86em; line-height: 1.45; white-space: pre-wrap; }
  .steps { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
  .steps li { display: flex; gap: 10px; align-items: flex-start; padding: 6px 4px; border-bottom: 1px solid var(--border); font-size: 0.86em; animation: in 0.2s ease-out both; }
  .steps li:last-child { border-bottom: 0; }
  .steps .m { width: 18px; height: 18px; border-radius: 50%; display: grid; place-items: center; flex: none; margin-top: 1px; }
  .mark-ok .m { background: rgb(52 199 89 / 0.16); color: #2a9d4b; }
  .mark-bad .m { background: var(--red-soft); color: var(--red); }
  .mark-bad .t { color: var(--red); }
  .steps .t { flex: 1; min-width: 0; word-break: break-word; color: var(--text-2); }
  .mark-run .t { color: var(--text); font-weight: 550; }
  .steps .none { color: var(--dim); }
  .report { border: 1px solid var(--border); border-radius: 14px; overflow: hidden; }
  .report-head { padding: 8px 12px; font-size: 0.8em; font-weight: 650; color: var(--text-2); background: var(--surface-2); border-bottom: 1px solid var(--border); }
  .report .md { padding: 4px 14px; font-size: 0.9em; }
  .empty { display: flex; flex-direction: column; align-items: center; text-align: center; padding: 40px 18px; color: var(--text-2); }
  .empty .big { width: 58px; height: 58px; border-radius: 18px; display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); margin-bottom: 14px; }
  .empty h3 { margin: 0 0 8px; color: var(--text); }
  .empty p { margin: 0; font-size: 0.9em; line-height: 1.5; max-width: 340px; }
  .how { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 20px; width: 100%; max-width: 360px; }
  .how button { display: flex; flex-direction: column; gap: 2px; padding: 12px; border: 1px solid var(--border); border-radius: 14px; background: var(--surface-2); color: var(--text); font: inherit; cursor: pointer; text-align: left; transition: border-color 0.15s; }
  .how button:hover { border-color: var(--accent-line); }
  .how span { font-size: 0.78em; color: var(--dim); }
  .spin { width: 18px; height: 18px; border-radius: 50%; border: 2px solid rgb(var(--accent-rgb) / 0.25); border-top-color: var(--accent); animation: spin 0.8s linear infinite; display: inline-block; flex: none; }
  .spin.small { width: 11px; height: 11px; border-width: 1.5px; }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
