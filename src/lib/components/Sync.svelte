<script lang="ts">
  // «Синхронизация»: sessions, memory and skills between this [unicore] and another device of the person's
  // (Tailscale, sync.py). Pair once with the code the other device shows; then «Проверить» shows what goes where,
  // conversations continued on both sides get a choice — two copies (named after the device) or one merged.
  import { onMount } from 'svelte'
  import { app } from '../store.svelte'
  import { get, post } from '../api'

  type Peer = { id: string; name: string; kind: string; address: string; paired: number; synced: number }
  type Item = { id: string; title: string; project: string; count: number; updated: string; common?: number; here?: number; there?: number; there_title?: string }
  type Plan = { push: Item[]; pull: Item[]; replace_there: Item[]; replace_here: Item[]; conflict: Item[]; same: Item[]; busy: Item[]; peer: Peer }
  type Side = { added?: number; replaced?: number; copied?: number; merged?: number; memory?: number; skills?: number }

  let me = $state<{ name: string; kind: string } | null>(null)
  let peers = $state<Peer[]>([])
  let adding = $state(false)
  let address = $state('')
  let code = $state('')
  let busy = $state('')
  let error = $state('')
  let plan = $state<Plan | null>(null)
  let choices = $state<Record<string, 'copy' | 'merge' | 'skip'>>({})
  let done = $state('')

  const kinds: Record<string, string> = { pro: 'unicore pro', phone: 'телефон' }
  const when = (seconds: number) => new Date(seconds * 1000).toLocaleString('ru', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })
  const message = (problem: any) => problem?.message || String(problem)

  async function load() {
    try {
      const view = await get<{ device: { name: string; kind: string }; peers: Peer[] }>('/api/sync/peers')
      me = view.device
      peers = view.peers
    } catch (problem) { error = message(problem) }
  }
  onMount(load)

  async function pair() {
    busy = 'pair'; error = ''
    try {
      const view = await post<{ peers: Peer[] }>('/api/sync/pair', { address, code })
      peers = view.peers
      adding = false; address = ''; code = ''
      app.toast('Соединено. Теперь «Проверить».', 'info', 3)
    } catch (problem) { error = message(problem) }
    busy = ''
  }

  async function check(peer: Peer) {
    busy = 'plan:' + peer.id; error = ''; done = ''
    try {
      plan = await post<Plan>('/api/sync/plan', { id: peer.id })
      choices = Object.fromEntries(plan.conflict.map((item) => [item.id, 'copy' as const]))
    } catch (problem) { error = message(problem); plan = null }
    busy = ''
  }

  function all(choice: 'copy' | 'merge' | 'skip') {
    if (plan) choices = Object.fromEntries(plan.conflict.map((item) => [item.id, choice]))
  }

  function said(side: Side | undefined) {
    if (!side) return ''
    const bits: string[] = []
    if (side.added) bits.push(`новых ${side.added}`)
    if (side.replaced) bits.push(`обновлено ${side.replaced}`)
    if (side.copied) bits.push(`копий ${side.copied}`)
    if (side.merged) bits.push(`слито ${side.merged}`)
    if (side.memory) bits.push(`память +${side.memory}`)
    if (side.skills) bits.push(`навыков +${side.skills}`)
    return bits.join(', ')
  }

  async function run() {
    if (!plan) return
    busy = 'run'; error = ''
    try {
      const report = await post<{ here?: Side; there?: Side }>('/api/sync/run', { id: plan.peer.id, choices, default: 'copy' })
      const here = said(report.here), there = said(report.there)
      done = [here && 'сюда: ' + here, there && 'туда: ' + there].filter(Boolean).join(' · ') || 'Всё уже одинаково.'
      plan = null
      app.toast('Синхронизировано', 'info', 3)
      await load()
      app.refreshLists()
    } catch (problem) { error = message(problem) }
    busy = ''
  }

  async function forget(peer: Peer) {
    try { peers = (await post<{ peers: Peer[] }>('/api/sync/forget', { id: peer.id })).peers; if (plan?.peer.id === peer.id) plan = null }
    catch (problem) { app.toast(message(problem), 'error', 5) }
  }

  const total = (p: Plan) => p.push.length + p.pull.length + p.replace_here.length + p.replace_there.length + p.conflict.length
</script>

<h4>Синхронизация с другим устройством</h4>
<div class="line info"><span><small>Сессии, память и навыки — между этим устройством{me ? ' (' + (kinds[me.kind] || me.kind) + ')' : ''} и вашим другим компьютером или телефоном по Tailscale. На другом устройстве включите «Открыть своим устройствам» — там будут адрес и код.</small></span></div>

{#each peers as peer (peer.id)}
  <div class="line">
    <span>{peer.name} <i class="kind">{kinds[peer.kind] || peer.kind}</i>
      <small>{peer.address}{peer.synced ? ' · синхронизировано ' + when(peer.synced) : ' · ещё не синхронизировалось'}</small></span>
    <button class="open primary" disabled={!!busy} onclick={() => check(peer)}>{busy === 'plan:' + peer.id ? 'Сверяю…' : 'Проверить'}</button>
    <button class="open" disabled={!!busy} onclick={() => forget(peer)}>Забыть</button>
  </div>
{/each}

{#if adding}
  <div class="add">
    <label>Адрес в Tailscale<input placeholder="macbook или 100.64.0.2:8765" bind:value={address} /></label>
    <label>Код<input class="mono" placeholder="123 456" inputmode="numeric" bind:value={code} /></label>
    <div class="row">
      <button class="open primary" disabled={!address.trim() || code.replace(/\D/g, '').length !== 6 || busy === 'pair'} onclick={pair}>{busy === 'pair' ? 'Соединяю…' : 'Соединить'}</button>
      <button class="open" onclick={() => { adding = false; error = '' }}>Отмена</button>
    </div>
  </div>
{:else}
  <div class="line"><span></span><button class="open" onclick={() => (adding = true)}>+ Устройство</button></div>
{/if}

{#if error}<pre class="problem">{error}</pre>{/if}
{#if done}<div class="done">✓ {done}</div>{/if}

{#if plan}
  <div class="plan">
    <div class="what">С {plan.peer.name}: {total(plan) ? 'что изменится' : 'всё уже одинаково'}</div>
    {#if plan.pull.length || plan.replace_here.length}<div class="row-line"><b>↓ {plan.pull.length + plan.replace_here.length}</b> придут сюда{' '}{#if plan.replace_here.length} (обновятся: {plan.replace_here.length}){/if}</div>{/if}
    {#if plan.push.length || plan.replace_there.length}<div class="row-line"><b>↑ {plan.push.length + plan.replace_there.length}</b> уйдут туда{' '}{#if plan.replace_there.length} (обновятся: {plan.replace_there.length}){/if}</div>{/if}
    {#if plan.same.length}<div class="row-line dim">= {plan.same.length} одинаковых</div>{/if}
    {#if plan.busy.length}<div class="row-line dim">«{plan.busy[0].title}» открыта сейчас и изменилась на обоих устройствах — её не трогаю. Откройте другую сессию (или новую) и проверьте снова.</div>{/if}
    {#if plan.conflict.length}
      <div class="conflicts">
        <div class="head"><span>Продолжены на обоих устройствах: {plan.conflict.length}</span>
          <span class="all">для всех: <button onclick={() => all('copy')}>копией</button><button onclick={() => all('merge')}>слить</button><button onclick={() => all('skip')}>пропустить</button></span></div>
        {#each plan.conflict as item (item.id)}
          <div class="conflict">
            <div class="name">{item.title}<small>общее начало {item.common} · здесь ещё {item.here} · там ещё {item.there}</small></div>
            <div class="seg">
              {#each [['copy', 'Копией'], ['merge', 'Слить'], ['skip', 'Пропустить']] as [value, label] (value)}
                <button class:on={choices[item.id] === value} onclick={() => (choices[item.id] = value as any)}>{label}</button>
              {/each}
            </div>
          </div>
        {/each}
        <small>«Копией» — обе версии останутся на обоих устройствах, пришедшая с пометкой «· {plan.peer.kind}». «Слить» — общее начало, затем продолжение отсюда и оттуда; одна сессия на обоих.</small>
      </div>
    {/if}
    <div class="row">
      <button class="open primary" disabled={busy === 'run'} onclick={run}>{busy === 'run' ? 'Синхронизирую…' : total(plan) ? 'Синхронизировать' : 'Обменяться памятью и навыками'}</button>
      <button class="open" onclick={() => (plan = null)}>Закрыть</button>
    </div>
  </div>
{/if}

<style>
  h4 { margin: 22px 0 2px; font-size: 0.82em; color: var(--dim); font-weight: 600; }
  .line { display: flex; align-items: center; gap: 10px; padding: 9px 0; border-bottom: 1px solid var(--border); }
  .line > span:first-child { flex: 1; min-width: 0; }
  small { display: block; color: var(--dim); font-size: 0.82em; margin-top: 2px; line-height: 1.4; }
  .info span { color: var(--text-2); }
  .kind { font-style: normal; font-size: 0.75em; padding: 1px 7px; margin-left: 4px; border-radius: 99px; background: var(--surface-2); color: var(--text-2); border: 1px solid var(--border); }
  .open { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.88em; padding: 5px 12px; border-radius: 8px; cursor: pointer; white-space: nowrap; transition: background .15s, border-color .15s; }
  .open:hover:not(:disabled) { border-color: var(--accent-line); }
  .open:disabled { opacity: .55; cursor: default; }
  .open.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent, #fff); }
  .add { display: grid; grid-template-columns: 1fr 150px; gap: 10px; padding: 12px 0; border-bottom: 1px solid var(--border); }
  .add label { display: flex; flex-direction: column; gap: 4px; font-size: 0.82em; color: var(--dim); }
  .add input { font: inherit; font-size: 1.1em; color: var(--text); background: var(--bg-deep); border: 1px solid var(--border-strong); border-radius: 8px; padding: 7px 10px; }
  .add input:focus { outline: none; border-color: var(--accent); }
  .mono { font-family: var(--mono) !important; letter-spacing: .08em; }
  .row { display: flex; gap: 8px; grid-column: 1 / -1; margin-top: 4px; }
  .plan { margin: 12px 0 4px; padding: 14px; border: 1px solid var(--accent-line); border-radius: 12px; background: var(--bg-deep); box-shadow: 0 6px 22px rgba(0,0,0,.12); animation: rise .18s ease-out; }
  @keyframes rise { from { opacity: 0; transform: translateY(4px) } to { opacity: 1; transform: none } }
  .what { font-weight: 600; margin-bottom: 8px; }
  .row-line { padding: 3px 0; color: var(--text-2); }
  .row-line b { color: var(--accent); font-family: var(--mono); margin-right: 4px; }
  .dim { color: var(--dim); }
  .conflicts { margin: 10px 0; padding-top: 8px; border-top: 1px solid var(--border); }
  .head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-weight: 600; margin-bottom: 6px; }
  .all { font-weight: 400; font-size: 0.85em; color: var(--dim); }
  .all button { border: 0; background: none; color: var(--accent); font: inherit; cursor: pointer; padding: 0 4px; }
  .conflict { display: flex; align-items: center; gap: 10px; padding: 7px 0; border-bottom: 1px dashed var(--border); }
  .name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
  .seg { display: inline-flex; border: 1px solid var(--border-strong); border-radius: 8px; overflow: hidden; flex-shrink: 0; }
  .seg button { border: 0; background: transparent; color: var(--text-2); font: inherit; font-size: 0.82em; padding: 4px 10px; cursor: pointer; transition: background .15s, color .15s; }
  .seg button + button { border-left: 1px solid var(--border); }
  .seg button.on { background: var(--accent); color: var(--on-accent, #fff); }
  .done { margin: 10px 0; padding: 9px 12px; border-radius: 10px; background: var(--surface-2); color: var(--text-2); }
  .problem { margin: 8px 0; padding: 10px 12px; border-radius: 10px; background: var(--bg-deep); border: 1px solid var(--border-strong); color: var(--text-2); font-family: var(--mono); font-size: 0.82em; white-space: pre-wrap; }
</style>
