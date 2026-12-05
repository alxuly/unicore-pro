<script lang="ts">
  import { app, type Item } from '../store.svelte'
  import { render } from '../markdown'
  import Step from './Step.svelte'
  import Icon from './Icon.svelte'
  import { tick } from 'svelte'
  import { fileUrl } from '../api'
  import { download, parseMessage } from '../attach'

  // a picture of a message, the whole window; «Скачать» beside it
  let viewing = $state<string | null>(null)
  async function save(path: string) {
    try {
      const where = await download(path)
      if (where) app.toast('Сохранено: ' + where, 'ok', 3)
    } catch (error: any) {
      app.toast('Не скачалось: ' + (error?.message || error), 'error', 5)
    }
  }
  $effect(() => {
    if (!viewing) return
    const key = (event: KeyboardEvent) => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); viewing = null } }
    window.addEventListener('keydown', key, true)
    return () => window.removeEventListener('keydown', key, true)
  })

  type StepItem = Extract<Item, { kind: 'step' }>
  type Block = { kind: 'item'; item: Item } | { kind: 'group'; id: number; steps: StepItem[] }

  // Runs of finished steps fold into one line: «Выполнено 6 шагов · 2 файла изменено».
  const blocks = $derived.by(() => {
    const out: Block[] = []
    let run: StepItem[] = []
    const flush = () => {
      if (run.length >= 3 && run.every((s) => s.status !== 'running')) out.push({ kind: 'group', id: run[0].id, steps: run })
      else for (const step of run) out.push({ kind: 'item', item: step })
      run = []
    }
    for (const item of app.items) {
      if (item.kind === 'step') run.push(item)
      else {
        flush()
        out.push({ kind: 'item', item })
      }
    }
    flush()
    return out
  })

  let opened = $state<Record<number, boolean>>({})
  let thoughtsOpen = $state<Record<number, boolean>>({})
  // what the agent is doing, in the terminal's own words («Распределение задач», «Интеграция изменений»…)
  const phase = $derived.by(() => {
    const text = (app.state?.phase || '').trim()
    return text && !/^(Готов|Завершено|Остановлено)/.test(text) ? text.replace(/[….]+$/, '') : ''
  })
  // a live thought shows its seconds ticking; the clock runs only while one is live
  let now = $state(Date.now())
  const thinking = $derived(app.items.some((item: any) => item.kind === 'thought' && !item.done))
  $effect(() => {
    if (!thinking) return
    now = Date.now()
    const timer = setInterval(() => (now = Date.now()), 1000)
    return () => clearInterval(timer)
  })
  function seconds(item: any) {
    const end = item.done ? item.ended : now
    return item.started && end ? Math.max(1, Math.round((end - item.started) / 1000)) : 0
  }
  // the live tail starts at a line or sentence, not in the middle of a word
  function tail(text: string) {
    if (text.length <= 700) return text
    const cut = text.slice(-700)
    const at = cut.search(/\n|[.!?…]\s/)
    return at >= 0 && at < 300 ? cut.slice(at + 1).trimStart() : '…' + cut.slice(cut.indexOf(' ') + 1)
  }
  function preview(text: string) {
    const line = text.trim().split('\n').find((part) => part.trim()) || ''
    return line.length > 110 ? line.slice(0, 110).trimEnd() + '…' : line
  }
  // the live body follows the newest words
  function follow(node: HTMLElement, _text: string) {
    node.scrollTop = node.scrollHeight
    return { update() { node.scrollTop = node.scrollHeight } }
  }
  let scroller: HTMLDivElement
  let stick = true

  function onScroll() {
    stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80
  }

  $effect(() => {
    // any change of the transcript: follow it when the reader is at the bottom
    const tail = app.items.at(-1) as any
    void [app.items.length, tail?.text?.length, tail?.status, tail?.approval?.status, app.busy]
    if (stick) tick().then(() => scroller && (scroller.scrollTop = scroller.scrollHeight))
  })

  export function toBottom() {
    stick = true
    scroller.scrollTo({ top: scroller.scrollHeight, behavior: 'smooth' })
  }

  function groupLine(steps: StepItem[]) {
    const files = new Set(steps.filter((s) => s.diff).map((s) => s.diff!.path))
    const failed = steps.filter((s) => s.status === 'fail').length
    const parts = [`Выполнено шагов: ${steps.length}`]
    if (files.size) parts.push(`изменено файлов: ${files.size}`)
    if (failed) parts.push(`с ошибкой: ${failed}`)
    return parts.join(' · ')
  }

  function onClick(event: MouseEvent) {
    const button = (event.target as HTMLElement).closest('[data-copy]') as HTMLElement | null
    if (!button) return
    const code = button.closest('.code')?.querySelector('code')?.textContent || ''
    navigator.clipboard.writeText(code).then(() => {
      button.textContent = 'Скопировано'
      setTimeout(() => (button.textContent = 'Копировать'), 1400)
    })
  }

  function copy(text: string) {
    navigator.clipboard.writeText(text).then(() => app.toast('Скопировано', 'ok', 1.5))
  }

  const suggestions = [
    'Расскажи, как устроен этот проект',
    'Найди и исправь ошибки в тестах',
    'Что изменилось в последних коммитах?',
    'Предложи, что улучшить в коде',
  ]
</script>

<div class="scroller" bind:this={scroller} onscroll={onScroll} onclick={onClick} role="presentation">
  <div class="column">
    {#if !app.items.length && app.state}
      <div class="hero">
        <h1>Чем займёмся в «{app.state.project_name}»?</h1>
        <div class="where">Опишите задачу своими словами — [unicore] прочитает проект, предложит правки и спросит перед изменениями.</div>
        {#if app.state.connected === false}
          <div class="connect">
            <p>Модель ещё не выбрана. Подключите OpenAI, свой сервер или модель на этом компьютере.</p>
            <button onclick={() => { app.modelsTab = 'models'; app.modal = 'models' }}><Icon name="cpu" size={15} /> Выбрать модель</button>
          </div>
        {:else}
        <div class="ideas">
          {#each suggestions as idea}
            <button class="glass-tile" onclick={() => app.send(idea)}>{idea}</button>
          {/each}
        </div>
        <div class="keys">
          <span><kbd>/</kbd> все команды [unicore]</span>
          <span><kbd>Ctrl K</kbd> найти что угодно</span>
          <span><kbd>Ctrl M</kbd> сменить модель</span>
          <span><kbd>Ctrl /</kbd> подсказки</span>
        </div>
        {/if}
      </div>
    {/if}

    {#each blocks as block (block.kind === 'group' ? 'g' + block.id : block.item.id)}
      {#if block.kind === 'group'}
        <div class="group">
          <button class="group-line" onclick={() => (opened[block.id] = !opened[block.id])}>
            <span class="chev" class:turned={opened[block.id]}><Icon name="chevron" size={13} /></span>
            {groupLine(block.steps)}
          </button>
          {#if opened[block.id]}
            <div class="group-body">{#each block.steps as step (step.id)}<Step {step} />{/each}</div>
          {/if}
        </div>
      {:else if block.item.kind === 'user'}
        {@const parsed = parseMessage(block.item.text)}
        <div class="user">
          {#if parsed.images.length}
            <div class="shots" class:many={parsed.images.length > 1}>
              {#each parsed.images as path (path)}
                <button class="shot" title={path.split('/').pop()} onclick={() => (viewing = path)}><img src={fileUrl(path, true)} alt={path.split('/').pop()} loading="lazy" /></button>
              {/each}
            </div>
          {/if}
          {#if parsed.files.length}
            <div class="atts">
              {#each parsed.files as path (path)}
                <button class="att" title={'Скачать ' + path} onclick={() => save(path)}>
                  <span class="att-icon"><Icon name="file" size={15} /></span>
                  <span class="att-name">{path.split('/').pop()}</span>
                  <span class="att-dl"><Icon name="download" size={14} /></span>
                </button>
              {/each}
            </div>
          {/if}
          {#if parsed.text}<div class="bubble glass-tile">{parsed.text}</div>{/if}
        </div>
      {:else if block.item.kind === 'assistant'}
        {@const item = block.item}
        <div class="assistant" class:streaming={item.streaming}>
          <div class="md">{@html render(item.text, item.streaming)}</div>
          {#if !item.streaming && item.text}
            <div class="tools"><button title="Скопировать ответ" onclick={() => copy(item.text)}><Icon name="copy" size={14} /></button></div>
          {/if}
        </div>
      {:else if block.item.kind === 'thought'}
        {@const item = block.item}
        {#if app.prefs.thoughts}
          {@const open = thoughtsOpen[item.id] ?? (app.prefs.thoughtsOpen || !!app.state?.expanded)}
          <div class="thought" class:live={!item.done} class:open={open || !item.done}>
            <button class="thought-head" aria-expanded={open || !item.done} onclick={() => (thoughtsOpen[item.id] = !open)}>
              <span class="mark"><Icon name="brain" size={14} /></span>
              {#if item.done}
                <span class="title">Размышления</span>
                {#if seconds(item)}<span class="time">{seconds(item)} с</span>{/if}
                {#if !open && item.text}<span class="peek">{preview(item.text)}</span>{/if}
              {:else}
                <span class="title shimmer">Думает</span>
                {#if seconds(item)}<span class="time">{seconds(item)} с</span>{/if}
              {/if}
              <span class="chev" class:turned={open || !item.done}><Icon name="chevron" size={12} /></span>
            </button>
            {#if open || !item.done}
              {@const text = item.done ? item.text : tail(item.text)}
              <div class="thought-body" use:follow={item.done ? '' : text}>{text}</div>
            {/if}
          </div>
        {/if}
      {:else if block.item.kind === 'step'}
        <Step step={block.item} />
      {:else if block.item.kind === 'notice'}
        <div class="notice glass-tile {block.item.tone}">{block.item.text}</div>
      {/if}
    {/each}

    {#if app.busy && !(app.items.at(-1)?.kind === 'assistant' && (app.items.at(-1) as any).streaming) && !app.pending
      && !(app.prefs.thoughts && app.items.at(-1)?.kind === 'thought' && !(app.items.at(-1) as any).done)}
      <div class="working"><span class="dots"><i></i><i></i><i></i></span> {phase || (app.items.at(-1)?.kind === 'step' ? 'Выполняет шаг' : 'Работает')}…</div>
    {/if}
    <div class="pad"></div>
  </div>
</div>

{#if viewing}
  {@const path = viewing}
  <div class="lightbox" role="dialog" aria-modal="true" aria-label={path.split('/').pop()} tabindex="-1" onclick={() => (viewing = null)} onkeydown={() => {}}>
    <img src={fileUrl(path, true)} alt={path.split('/').pop()} />
    <div class="lightbox-bar" role="toolbar" tabindex="-1" onclick={(event) => event.stopPropagation()} onkeydown={() => {}}>
      <span>{path.split('/').pop()}</span>
      <button onclick={() => save(path)}><Icon name="download" size={15} />Скачать</button>
      <button onclick={() => (viewing = null)} aria-label="Закрыть"><Icon name="x" size={15} /></button>
    </div>
  </div>
{/if}

<style>
  /* the whole height of main: the conversation passes under the floating top bar and input */
  .scroller { position: absolute; inset: 0; overflow-y: auto; overflow-x: hidden; scroll-behavior: auto;
    padding-top: calc(var(--bar-h) + 12px); padding-bottom: var(--composer-h, 150px); border-radius: var(--r-pane); }
  .column { max-width: var(--column); margin: 0 auto; padding: 12px 28px 0; }
  :global([data-phone='yes']) .column { padding: 8px 10px 0; }
  :global([data-phone='yes']) .ideas { grid-template-columns: 1fr; }
  :global([data-phone='yes']) .keys { display: none; }
  :global([data-phone='yes']) .bubble { max-width: 92%; }
  :global([data-phone='yes']) .hero { padding-top: 5vh; }
  @media (hover: none) { .assistant .tools { opacity: 0.7; } }
  .pad { height: 12px; }
  .hero { padding: 10vh 0 24px; text-align: center; }
  h1 { font-size: 1.9em; font-weight: 650; letter-spacing: -0.02em; margin: 0; color: var(--text); text-wrap: balance; }
  .keys { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px 18px; margin-top: 26px; color: var(--dim); font-size: 0.84em; }
  .keys kbd { font-family: var(--mono); font-size: 0.92em; padding: 1px 6px; border-radius: 6px; background: rgb(var(--text-rgb, 255 255 255) / 0.08); border: 1px solid var(--border); color: var(--text-2); margin-right: 4px; }
  .where { color: var(--text-2); margin: 12px auto 28px; max-width: 520px; text-wrap: balance; }
  :global([data-look='glass']) .bubble { background: rgb(var(--accent-rgb) / 0.16); border-color: rgb(var(--accent-rgb) / 0.28); border-radius: 18px 18px 6px 18px; }
  :global([data-look='glass']) .ideas button { border-radius: 16px; }
  .ideas { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; max-width: 620px; margin: 0 auto; }
  .ideas button { text-align: left; padding: 12px 14px; border-radius: 12px; border: 1px solid var(--border); background: var(--surface); color: var(--text-2); cursor: pointer; font: inherit; transition: all 0.15s; }
  .ideas button:hover { border-color: var(--accent-line); color: var(--text); transform: translateY(-1px); }
  .connect { max-width: 480px; margin: 0 auto; display: flex; flex-direction: column; align-items: center; gap: 14px; color: var(--text-2); }
  .connect p { margin: 0; }
  .connect button.second { background: var(--surface-2); color: var(--text); font-weight: 500; }
  .connect button { display: flex; align-items: center; gap: 8px; border: 0; background: var(--accent); color: var(--on-accent); font: inherit; font-weight: 600; padding: 10px 18px; border-radius: 11px; cursor: pointer; }
  .user { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; margin: 22px 0 14px; }
  .shots { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px; max-width: 82%; }
  .shot { padding: 0; border: 1px solid var(--border); border-radius: 14px; overflow: hidden; cursor: zoom-in; background: var(--surface-2); line-height: 0;
    transition: transform 0.18s cubic-bezier(.2,.9,.3,1.2), box-shadow 0.18s; }
  .shot:hover { transform: scale(1.015); box-shadow: var(--shadow); }
  .shot img { max-width: min(360px, 100%); max-height: 300px; width: auto; height: auto; display: block; }
  .shots.many .shot img { width: 150px; height: 150px; max-width: none; object-fit: cover; }
  .atts { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px; max-width: 82%; }
  .att { display: inline-flex; align-items: center; gap: 8px; max-width: 280px; padding: 6px 8px 6px 6px; border: 1px solid var(--border); border-radius: 12px;
    background: var(--surface); color: var(--text); font: inherit; font-size: 0.85em; cursor: pointer; transition: border-color 0.15s, background 0.15s; }
  .att:hover { border-color: var(--accent-line); background: var(--surface-2); }
  .att-icon { width: 26px; height: 26px; border-radius: 7px; display: grid; place-items: center; background: var(--accent-soft); color: var(--accent); flex: none; }
  .att-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .att-dl { color: var(--dim); display: flex; }
  .att:hover .att-dl { color: var(--accent); }
  .lightbox { position: fixed; inset: 0; z-index: 80; display: grid; place-items: center; padding: 48px 24px 76px; background: rgb(0 0 0 / 0.78);
    -webkit-backdrop-filter: blur(8px); backdrop-filter: blur(8px); cursor: zoom-out; animation: lb 0.18s ease-out; }
  .lightbox img { max-width: 100%; max-height: 100%; border-radius: 10px; box-shadow: 0 30px 90px rgb(0 0 0 / 0.5); }
  .lightbox-bar { position: absolute; bottom: 20px; left: 50%; transform: translateX(-50%); display: flex; align-items: center; gap: 8px; padding: 6px 6px 6px 14px;
    border-radius: 14px; background: rgb(30 30 32 / 0.85); color: #fff; font-size: 0.88em; cursor: default; }
  .lightbox-bar span { max-width: 40vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; opacity: 0.85; }
  .lightbox-bar button { display: inline-flex; align-items: center; gap: 6px; border: 0; border-radius: 9px; padding: 6px 10px; background: rgb(255 255 255 / 0.12); color: #fff; font: inherit; cursor: pointer; }
  .lightbox-bar button:hover { background: rgb(255 255 255 / 0.22); }
  @keyframes lb { from { opacity: 0; } to { opacity: 1; } }
  .bubble { max-width: 82%; background: var(--surface-2); border: 1px solid var(--border); padding: 10px 14px; border-radius: 14px 14px 4px 14px; white-space: pre-wrap; word-break: break-word; color: var(--text); }
  .assistant { margin: 8px 0; position: relative; }
  .assistant .tools { opacity: 0; transition: opacity 0.15s; display: flex; gap: 4px; margin-top: 2px; }
  .assistant:hover .tools { opacity: 1; }
  .tools button { border: 0; background: transparent; color: var(--dim); padding: 4px; border-radius: 6px; cursor: pointer; display: flex; }
  .tools button:hover { background: var(--hover); color: var(--text); }
  .streaming .md :global(> :last-child)::after { content: ''; display: inline-block; width: 7px; height: 1.05em; margin-left: 2px; vertical-align: text-bottom; background: var(--accent); border-radius: 1px; animation: blink 1s steps(2) infinite; }
  @keyframes blink { 50% { opacity: 0; } }
  .thought { margin: 8px 0 10px; border-radius: 14px; border: 1px solid transparent; transition: background 0.2s, border-color 0.2s; max-width: 100%; }
  .thought.open { background: rgb(var(--surface-rgb, 40 40 46) / 0.42); border-color: var(--border); }
  .thought.live { border-color: rgb(var(--accent-rgb) / 0.28); background: linear-gradient(180deg, rgb(var(--accent-rgb) / 0.07), rgb(var(--surface-rgb, 40 40 46) / 0.30) 70%); }
  .thought-head { display: flex; align-items: center; gap: 9px; width: 100%; min-width: 0; border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.9em; padding: 7px 12px; border-radius: 14px; cursor: pointer; text-align: left; }
  .thought:not(.open) .thought-head { width: auto; max-width: 100%; margin-left: -12px; }
  .thought-head:hover { color: var(--text); }
  .thought:not(.open) .thought-head:hover { background: var(--hover); }
  .thought-head:focus-visible { outline: 2px solid var(--accent-line); outline-offset: 1px; }
  .mark { display: grid; place-items: center; width: 24px; height: 24px; flex: none; border-radius: 8px; background: var(--hover); color: var(--dim); }
  .live .mark { background: rgb(var(--accent-rgb) / 0.16); color: var(--accent); animation: breathe 2.4s ease-in-out infinite; }
  @keyframes breathe { 50% { box-shadow: 0 0 0 5px rgb(var(--accent-rgb) / 0.10); } }
  .title { flex: none; font-weight: 550; color: var(--text-2, var(--text)); }
  .time { flex: none; font-variant-numeric: tabular-nums; font-size: 0.86em; padding: 1px 7px; border-radius: 99px; background: var(--hover); color: var(--dim); }
  .peek { min-width: 0; flex: 1 1 auto; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; color: var(--dim); opacity: 0.75; font-size: 0.95em; }
  .thought-head .chev { margin-left: auto; flex: none; opacity: 0.7; }
  .thought-body { margin: 0 12px 10px 45px; padding: 2px 6px 4px 0; color: var(--dim); font-size: 0.88em; line-height: 1.6; white-space: pre-wrap; overflow-wrap: anywhere; max-height: 320px; overflow: auto; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
  .thought-body::-webkit-scrollbar { width: 6px; }
  .thought-body::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 6px; }
  .thought-body::-webkit-scrollbar-track { background: transparent; }
  .live .thought-body { max-height: 7.2em; overflow: hidden; -webkit-mask-image: linear-gradient(to bottom, transparent, black 2.6em); mask-image: linear-gradient(to bottom, transparent, black 2.6em); }
  .group-line { display: inline-flex; align-items: center; gap: 7px; border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.9em; padding: 4px 6px; margin-left: -6px; border-radius: 6px; cursor: pointer; }
  .group-line:hover { color: var(--text); background: var(--hover); }
  @media (prefers-reduced-motion: reduce) { .live .mark, .shimmer { animation: none; } }
  .shimmer { background: linear-gradient(90deg, var(--dim), var(--text), var(--dim)); background-size: 200% 100%; -webkit-background-clip: text; background-clip: text; color: transparent; animation: shimmer 1.6s linear infinite; }
  @keyframes shimmer { to { background-position: -200% 0; } }
  .chev { display: inline-flex; transition: transform 0.15s; }
  .chev.turned { transform: rotate(90deg); }
  .group { margin: 6px 0; }
  .group-body { padding-left: 4px; }
  .notice { margin: 10px 0; padding: 8px 12px; border-radius: 8px; font-size: 0.84em; font-family: var(--mono); overflow-x: auto; white-space: pre-wrap; background: var(--surface); color: var(--text-2); border: 1px solid var(--border); }
  .notice.error { background: var(--red-soft); color: var(--red); border-color: transparent; }
  .notice.ok { background: var(--green-soft); color: var(--green); border-color: transparent; }
  .working { display: flex; align-items: center; gap: 10px; color: var(--dim); font-size: 0.9em; margin: 12px 0; }
  .dots { display: inline-flex; gap: 4px; }
  .dots i { width: 6px; height: 6px; border-radius: 50%; background: var(--accent); animation: pulse 1.2s ease-in-out infinite; }
  .dots i:nth-child(2) { animation-delay: 0.15s; }
  .dots i:nth-child(3) { animation-delay: 0.3s; }
  @keyframes pulse { 0%, 80%, 100% { opacity: 0.25; transform: scale(0.8); } 40% { opacity: 1; transform: scale(1); } }
</style>
