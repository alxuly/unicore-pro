<script lang="ts">
  import type { Item } from '../store.svelte'
  import { app } from '../store.svelte'
  import DiffView from './DiffView.svelte'
  import Icon from './Icon.svelte'
  import { download } from '../attach'

  type Step = Extract<Item, { kind: 'step' }>
  let { step }: { step: Step } = $props()

  const asking = $derived(step.approval?.status === 'pending')
  let open = $state<boolean | null>(null)
  const expanded = $derived(open ?? (asking || (step.status === 'running' && !!step.diff)))

  const icon = $derived.by(() => {
    const name = step.name
    if (/edit|write|patch/.test(name)) return 'edit'
    if (/command|shell|bash|job/.test(name)) return 'terminal'
    if (/search|grep|find|glob|list/.test(name)) return 'search'
    if (/web|fetch|http/.test(name)) return 'globe'
    if (/read|file|view/.test(name)) return 'file'
    if (/delegate|child|agent|expert|office/.test(name)) return 'layers'
    return 'spark'
  })

  // ask_user: what the person answered, right in the step's line (the core's summary)
  const answered = $derived.by(() => {
    if (step.name !== 'ask_user' || !step.output) return ''
    try {
      const data = JSON.parse(step.output)
      if (!data?.answered) return data && 'answered' in data ? 'без ответа' : ''
      return (data.answers || []).map((item: any) => item.skipped ? '—'
        : [...(item.chosen || []), ...(item.own_answer ? [item.own_answer] : [])].join(', ')).join('; ')
    } catch { return '' }
  })
  const seconds = $derived(step.ended && step.started ? ((step.ended - step.started) / 1000) : 0)
  const command = $derived(Array.isArray(step.args?.argv) ? step.args.argv.join(' ') : '')
  const output = $derived.by(() => {
    const text = step.output || ''
    try {
      const data = JSON.parse(text)
      if (data && typeof data === 'object') {
        if (typeof data.stdout === 'string' || typeof data.stderr === 'string')
          return [data.stdout, data.stderr].filter(Boolean).join('\n') || (data.exit_code !== undefined ? `exit ${data.exit_code}` : '')
        if (typeof data.content === 'string') return data.content
        if (data.error) return typeof data.error === 'string' ? data.error : data.error.message || JSON.stringify(data.error)
      }
      return JSON.stringify(data, null, 2)
    } catch {
      return text
    }
  })

  // A command: while it runs — its time and last lines, as in the terminal; when it ends — the end of its
  // output stays in view under the step (the result is at the end), the whole of it opens with a click
  const isCommand = $derived(/command/.test(step.name))
  const live = $derived(step.status === 'running' && isCommand && !asking ? app.state?.running || null : null)
  const ending = $derived.by(() => {
    if (!isCommand || step.status === 'running' || !output) return [] as string[]
    return output.replace(/\s+$/, '').split('\n').slice(-3)
  })
  const hidden = $derived(isCommand && output ? Math.max(0, output.replace(/\s+$/, '').split('\n').length - 3) : 0)
  $effect(() => { if (app.state?.expanded !== undefined && step.status !== 'running' && !asking) open = app.state.expanded ? true : null })

  // a file written whole (no diff came with it): its text, not the JSON of the call
  const written = $derived(!step.diff && step.name === 'write_file' && typeof step.args?.content === 'string' ? step.args.content as string : null)
  const writtenLines = $derived(written === null ? [] : written.replace(/\n$/, '').split('\n'))
  // a file tool that went through says so in the row («без ошибок»): its JSON receipt is noise under it
  const quietOutput = $derived.by(() => {
    if (!/^(write_file|edit_file|multi_edit|update_plan|ask_user|memory|load_tools)$/.test(step.name) || step.status !== 'ok') return false
    try { const data = JSON.parse(step.output || ''); return !!data && typeof data === 'object' && data.ok !== false && !data.error } catch { return false }
  })

  // a file the agent made or changed: «Скачать» on its step
  const madeFile = $derived(step.status === 'ok' && /^(write_file|edit_file|multi_edit)$/.test(step.name) && typeof step.args?.path === 'string' ? step.args.path as string : '')
  async function save(event: MouseEvent) {
    event.stopPropagation()
    try {
      const where = await download(madeFile)
      if (where) app.toast('Сохранено: ' + where, 'ok', 3)
    } catch (error: any) {
      app.toast('Не скачалось: ' + (error?.message || error), 'error', 5)
    }
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      open = !expanded
    }
  }
</script>

<div class="step glass-tile" class:asking class:fail={step.status === 'fail'} class:running={step.status === 'running'}>
  <div class="row" role="button" tabindex="0" onclick={() => (open = !expanded)} onkeydown={keydown}>
    <span class="icon"><Icon name={icon} size={15} /></span>
    <span class="label">{step.label}{#if answered}<span class="answer">{" → " + answered}</span>{/if}</span>
    {#if step.diff}<span class="stat"><span class="plus">+{step.diff.added}</span><span class="minus">−{step.diff.removed}</span></span>{/if}
    <span class="state">
      {#if asking}<span class="badge ask">ждёт решения</span>
      {:else if step.status === 'running'}<span class="spinner"></span>
      {:else if step.status === 'ok'}<span class="ok"><Icon name="check" size={14} /></span>{#if step.mark}<span class="mark">{step.mark}</span>{/if}
      {:else}<span class="bad"><Icon name="x" size={14} /></span>{#if step.mark}<span class="mark bad-text">{step.mark}</span>{/if}{/if}
      {#if live && live.elapsed >= 1}<span class="time">идёт {live.elapsed} с</span>{/if}
      {#if seconds >= 1}<span class="time">{seconds.toFixed(seconds < 10 ? 1 : 0)} с</span>{/if}
    </span>
    {#if madeFile}<button class="dl" title={'Скачать ' + madeFile} aria-label={'Скачать ' + madeFile} onclick={save}><Icon name="download" size={14} /></button>{/if}
    <span class="chev" class:turned={expanded}><Icon name="chevron" size={13} /></span>
  </div>

  {#if live && live.lines.length}
    <!-- the running command's last lines; «в фон» sends it to the background -->
    <div class="tail live">
      <pre>{(expanded ? live.lines : live.lines.slice(-3)).join('\n')}</pre>
      <div class="tail-foot">
        {#if live.total > 3 && !expanded}<button onclick={() => (open = true)}>▸ весь вывод · {live.total} строк</button>{/if}
        {#if app.state?.live_step}<button onclick={() => app.toBackground()}>↓ в фон</button>{/if}
      </div>
    </div>
  {:else if ending.length && !expanded}
    <div class="tail" class:err={step.status === 'fail'}>
      <pre>{ending.join('\n')}</pre>
      {#if hidden}<div class="tail-foot"><button onclick={() => (open = true)}>▸ ещё {hidden} строк вывода выше</button></div>{/if}
    </div>
  {/if}

  {#if expanded}
    <div class="detail">
      {#if command}<pre class="cmd"><span class="prompt">$</span> {command}</pre>{/if}
      {#if step.status === 'running' && !asking && /command/.test(step.name) && app.state?.live_step}
        <button class="to-bg" onclick={() => app.toBackground()}>↓ Отправить в фон — агент продолжит, команда будет идти дальше</button>
      {/if}
      {#if step.diff}
        <DiffView diff={step.diff} />
      {:else if written !== null}
        <div class="written">
          <div class="written-head"><span>{step.args.path}</span><span>{writtenLines.length} {writtenLines.length % 10 === 1 && writtenLines.length % 100 !== 11 ? 'строка' : [2, 3, 4].includes(writtenLines.length % 10) && ![12, 13, 14].includes(writtenLines.length % 100) ? 'строки' : 'строк'}</span></div>
          <pre>{#each writtenLines.slice(0, 400) as line, index (index)}<span class="ln">{index + 1}</span>{line}{'\n'}{/each}{writtenLines.length > 400 ? '…' : ''}</pre>
        </div>
      {:else if !command && Object.keys(step.args || {}).length}
        <pre class="args">{JSON.stringify(step.args, null, 2)}</pre>
      {/if}
      {#if step.approval && asking}
        <div class="ask-card">
          {#if step.approval.summary}<div class="summary">{step.approval.summary.split('\n─')[0]}</div>{/if}
          <div class="buttons">
            <button class="primary" onclick={() => app.answer(step.approval!, true)}>Разрешить <kbd>↵</kbd></button>
            {#if step.approval.sessionChoice}
              <button onclick={() => app.answer(step.approval!, true, true)}>Разрешать в этой сессии</button>
            {/if}
            <button class="deny" onclick={() => app.answer(step.approval!, false)}>Отклонить <kbd>Esc</kbd></button>
          </div>
        </div>
      {:else if step.approval?.status === 'denied'}
        <div class="denied">Отклонено.</div>
      {/if}
      {#if output && step.status !== 'running' && !quietOutput}
        <pre class="out" class:err={step.status === 'fail'}>{output.length > 30000 ? output.slice(0, 30000) + '\n…' : output}</pre>
      {/if}
    </div>
  {/if}
</div>

<style>
  .step { border: 1px solid var(--border); border-radius: 10px; background: var(--surface); margin: 6px 0; overflow: hidden; transition: border-color 0.15s; }
  :global([data-look='glass']) .step.asking { border-color: rgb(var(--accent-rgb) / 0.6); box-shadow: inset 0 1px 0 var(--rim-top), 0 0 0 4px rgb(var(--accent-rgb) / 0.14), 0 8px 30px rgb(var(--accent-rgb) / 0.18); }
  :global([data-look='glass']) .cmd, :global([data-look='glass']) .out, :global([data-look='glass']) .args { background: rgb(var(--deep-rgb) / 0.55); border-radius: 10px; }
  :global([data-look='glass']) .buttons button { border-radius: 99px; padding: 6px 14px; }
  .step.asking { border-color: var(--accent-line); box-shadow: 0 0 0 3px var(--accent-soft); }
  .row { display: flex; align-items: center; gap: 9px; padding: 7px 10px; cursor: pointer; user-select: none; min-height: 34px; }
  .row:hover { background: var(--hover); }
  .written { border: 1px solid var(--border); border-radius: 10px; overflow: hidden; margin: 2px 0 4px; }
  .written-head { display: flex; justify-content: space-between; gap: 10px; padding: 5px 10px; font: 0.78em var(--mono); color: var(--dim); background: var(--surface-2); border-bottom: 1px solid var(--border); }
  .written pre { margin: 0; padding: 8px 10px; max-height: 360px; overflow: auto; font: 0.84em/1.5 var(--mono); background: var(--bg-deep); color: var(--text); }
  .written .ln { display: inline-block; width: 3ch; margin-right: 12px; text-align: right; color: var(--dim); opacity: 0.6; user-select: none; }
  .dl { border: 0; background: transparent; color: var(--dim); width: 26px; height: 24px; border-radius: 7px; display: grid; place-items: center; cursor: pointer; opacity: 0; transition: opacity 0.15s, background 0.15s; }
  .row:hover .dl, .dl:focus-visible { opacity: 1; }
  .dl:hover { background: var(--accent-soft); color: var(--accent); }
  @media (hover: none) { .dl { opacity: 0.8; } }
  .icon { color: var(--dim); display: flex; }
  .answer { color: var(--accent); font-weight: 500; white-space: pre; }
  .running .icon { color: var(--accent); }
  .label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); font-size: 0.93em; }
  .stat { font-family: var(--mono); font-size: 0.82em; display: flex; gap: 5px; }
  .plus { color: var(--green); }
  .minus { color: var(--red); }
  .state { display: flex; align-items: center; gap: 6px; font-size: 0.82em; color: var(--dim); white-space: nowrap; }
  .ok { color: var(--green); display: flex; }
  .bad { color: var(--red); display: flex; }
  .mark { max-width: 260px; overflow: hidden; text-overflow: ellipsis; }
  .bad-text { color: var(--red); }
  .badge.ask { color: var(--accent); background: var(--accent-soft); padding: 2px 8px; border-radius: 99px; font-weight: 600; }
  .time { opacity: 0.8; }
  .chev { color: var(--dim); display: flex; transition: transform 0.15s; }
  .chev.turned { transform: rotate(90deg); }
  .spinner { width: 12px; height: 12px; border: 2px solid var(--accent-soft); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .detail { padding: 0 10px 10px; display: flex; flex-direction: column; gap: 8px; }
  pre { margin: 0; font-family: var(--mono); font-size: 0.84em; white-space: pre-wrap; word-break: break-word; }
  .cmd { background: var(--bg-deep); border: 1px solid var(--border); border-radius: 8px; padding: 7px 10px; color: var(--text); }
  .prompt { color: var(--accent); user-select: none; }
  .args { background: var(--bg-deep); border-radius: 8px; padding: 8px 10px; color: var(--text-2); max-height: 260px; overflow: auto; }
  .out { background: var(--bg-deep); border-radius: 8px; padding: 8px 10px; color: var(--text-2); max-height: 340px; overflow: auto; }
  .out.err { color: var(--red); }
  .ask-card { display: flex; flex-direction: column; gap: 10px; padding: 10px 12px; border-radius: 8px; background: var(--accent-soft); }
  .summary { white-space: pre-wrap; color: var(--text); font-size: 0.93em; }
  .buttons { display: flex; flex-wrap: wrap; gap: 8px; }
  .buttons button { border: 1px solid var(--border-strong); background: var(--surface); color: var(--text); padding: 6px 12px; border-radius: 8px; cursor: pointer; font: inherit; font-size: 0.9em; display: flex; align-items: center; gap: 6px; }
  .buttons button:hover { background: var(--hover); }
  .buttons .primary { background: var(--accent); color: var(--on-accent); border-color: transparent; font-weight: 600; }
  .buttons .primary:hover { filter: brightness(1.08); background: var(--accent); }
  .buttons .deny:hover { color: var(--red); border-color: var(--red); }
  kbd { font-family: var(--mono); font-size: 0.8em; opacity: 0.7; }
  :global([data-phone='yes']) .tail { margin-left: 12px; }
  :global([data-phone='yes']) .mark { max-width: 90px; }
  .tail { margin: 0 10px 9px 34px; padding: 6px 10px; border-left: 2px solid var(--border-strong); color: var(--dim); }
  .tail pre { font-size: 0.8em; line-height: 1.5; max-height: 16em; overflow: hidden; }
  .tail.live { border-left-color: var(--accent-line); }
  .tail.err pre { color: var(--red); }
  .tail-foot { display: flex; gap: 12px; margin-top: 4px; }
  .tail-foot button { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.8em; padding: 0; cursor: pointer; }
  .tail-foot button:hover { color: var(--text); }
  .ok { color: color-mix(in srgb, var(--green) 62%, var(--dim)); }      /* a pale, smoky green tick, as in the terminal */
  .to-bg { align-self: flex-start; border: 1px dashed var(--border-strong); background: transparent; color: var(--text-2); font: inherit; font-size: 0.85em; padding: 5px 10px; border-radius: 8px; cursor: pointer; }
  .to-bg:hover { border-color: var(--accent-line); color: var(--text); }
  .denied { color: var(--red); font-size: 0.9em; }
</style>
