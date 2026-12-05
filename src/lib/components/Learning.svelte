<script lang="ts">
  // What the agent learned: the person's portrait (measured style, inferred observations with their quotes, explicit
  // «запомни» entries) and the journal of every change to its memory (unicore/learning_log.py).
  import { app } from '../store.svelte'
  import { get, post } from '../api'
  import Modal from './Modal.svelte'
  import Icon from './Icon.svelte'
  import { onMount } from 'svelte'

  let tab = $state<'portrait' | 'journal'>(app.learningTab)
  let portrait = $state<any>(null)
  let journal = $state<any>(null)
  let error = $state('')
  let filter = $state<'all' | 'memory' | 'profile'>('all')

  async function load() {
    error = ''
    try {
      const [p, j] = await Promise.all([get<any>('/api/portrait'), get<any>('/api/learning')])
      portrait = p
      journal = j
    } catch (e: any) {
      error = e?.message || String(e)
    }
  }
  onMount(load)

  async function forget(id: string) {
    await app.guard(() => post('/api/portrait', { op: 'forget', id }))
    app.toast('Забыто: больше не выводится из тех же слов', 'ok')
    load()
  }
  async function remove(target: string, text: string) {
    await app.guard(() => post('/api/portrait', { op: 'remove', target, text }))
    app.toast('Удалено из памяти', 'ok')
    load()
  }

  const SOURCE: Record<string, string> = { agent: 'агент в ответе', review: 'разбор после ответа', person: 'вы', archive: 'вернул из архива' }
  const ACTION: Record<string, string> = { add: 'запомнил', patch: 'уточнил', remove: 'удалил', clear: 'очистил',
    confirm: 'подтвердил', contradict: 'усомнился', forget: 'забыл по вашей просьбе' }
  const when = (t: number) => {
    const d = new Date(t * 1000)
    const today = new Date()
    const same = d.toDateString() === today.toDateString()
    return (same ? '' : d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'short' }) + ' ') +
      d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  }
  const shown = $derived((journal?.entries || []).filter((e: any) => filter === 'all' || e.kind === filter))
  const bar = (v: number) => Math.round(Math.max(0, Math.min(1, v)) * 100)
</script>

<Modal onclose={() => (app.modal = '')} width={780} top>
  <div class="tabs">
    <button class:on={tab === 'portrait'} onclick={() => (tab = 'portrait')}><Icon name="brain" size={14} /> Портрет</button>
    <button class:on={tab === 'journal'} onclick={() => (tab = 'journal')}><Icon name="list" size={14} /> Журнал самообучения</button>
    <span class="spacer"></span>
    <button class="icon" title="Обновить" onclick={load}><Icon name="refresh" size={14} /></button>
  </div>
  <div class="body">
    {#if error}
      <div class="empty">{error}</div>
    {:else if !portrait}
      <div class="empty">Загружаю…</div>
    {:else if tab === 'portrait'}
      <section>
        <h4>Как вы пишете</h4>
        {#if portrait.style.length}
          <div class="chips">{#each portrait.style as trait}<span class="chip">{trait}</span>{/each}</div>
          <p class="sub">Посчитано без модели по {portrait.style_messages} вашим сообщениям; хранятся только числа.</p>
        {:else}
          <p class="sub">Профиль появится сам после {portrait.style_needs} сообщений (сейчас {portrait.style_messages}).</p>
        {/if}
      </section>

      <section>
        <h4>Что агент понял о вас {#if !portrait.model_on}<span class="off">выключено — /me on</span>{/if}</h4>
        {#if portrait.observations.length}
          {#each portrait.observations as item (item.id)}
            <div class="obs glass-tile">
              <div class="oline">
                <span class="facet">{item.facet_title}</span>
                <span class="stmt">{item.statement}</span>
                <button class="mini" title="Это не про меня: удалить и больше не выводить из тех же слов" onclick={() => forget(item.id)}>не про меня</button>
              </div>
              <div class="meter"><span style="width: {bar(item.confidence)}%"></span></div>
              <div class="meta">уверенность {Math.round(item.confidence * 100)}% · подтверждено {item.confirmed}{item.contradicted ? ' · опровергалось ' + item.contradicted : ''} · с {item.first_seen} по {item.last_seen}{item.explicit ? ' · по вашей просьбе' : ''}</div>
              {#each item.evidence as ev}<div class="quote">«{ev.quote}» <span>{ev.date}{ev.project ? ' · ' + ev.project : ''}</span></div>{/each}
            </div>
          {/each}
        {:else}
          <p class="sub">Пока ничего. Агент делает выводы только из ваших собственных слов — с цитатой и уверенностью.</p>
        {/if}
      </section>

      <section>
        <h4>Вы просили запомнить <span class="count">{portrait.user.length}</span></h4>
        {#each portrait.user as entry}
          <div class="entry"><span class="etext">{entry.text}</span>
            {#if entry.used != null && entry.used > 0}<span class="used" title="Как часто пригождалась">×{entry.used}</span>{/if}
            <button class="mini" onclick={() => remove('user', entry.text)}>удалить</button></div>
        {:else}<p class="sub">Скажите «запомни, что…» — запись появится здесь.</p>{/each}
        {#if portrait.archived.user}<p class="sub">В архиве ещё {portrait.archived.user}: агент находит их поиском и возвращает нужные.</p>{/if}
      </section>

      <section>
        <h4>Память проекта «{portrait.project}» <span class="count">{portrait.project_memory.length}</span></h4>
        {#each portrait.project_memory as entry}
          <div class="entry"><span class="etext">{entry.text}</span>
            {#if entry.used != null && entry.used > 0}<span class="used">×{entry.used}</span>{/if}
            <button class="mini" onclick={() => remove('project', entry.text)}>удалить</button></div>
        {:else}<p class="sub">Пусто: агент запишет сюда команды тестов, правила и решения по проекту.</p>{/each}
      </section>
    {:else}
      <div class="jhead">
        <div class="seg">
          <button class:on={filter === 'all'} onclick={() => (filter = 'all')}>Всё</button>
          <button class:on={filter === 'memory'} onclick={() => (filter = 'memory')}>Память</button>
          <button class:on={filter === 'profile'} onclick={() => (filter = 'profile')}>Портрет</button>
        </div>
        <span class="review" title={journal.review}>{journal.review_on ? 'Разбор после ответа включён' : 'Разбор после ответа выключен'}</span>
      </div>
      {#each shown as e, i (i)}
        <div class="jrow">
          <span class="jtime">{when(e.at)}</span>
          <span class="jdot {e.kind} {e.action}"></span>
          <div class="jbody">
            <div class="jline"><b>{ACTION[e.action] || e.action}</b>
              <span class="jwhere">{e.kind === 'profile' ? 'в портрете' : e.target === 'user' ? 'о вас' : 'в проекте' + (e.project ? ' «' + e.project + '»' : '')}</span>
              <span class="jsrc">{SOURCE[e.source] || e.source}</span></div>
            {#if e.text}<div class="jtext">{e.text}</div>{/if}
            {#if e.old && e.action !== 'add'}<div class="jold">было: {e.old}</div>{/if}
            {#if e.quote}<div class="jold">по словам: «{e.quote}»</div>{/if}
            {#if e.archived?.length}<div class="jold">в архив, как реже нужные: {e.archived.join(' · ')}</div>{/if}
          </div>
        </div>
      {:else}
        <div class="empty">Журнал пуст: здесь появится каждое изменение памяти и портрета — когда, кем и что заменило.</div>
      {/each}
    {/if}
  </div>
</Modal>

<style>
  .tabs { display: flex; align-items: center; gap: 4px; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  .tabs button { display: inline-flex; align-items: center; gap: 6px; border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.86em; padding: 6px 12px; border-radius: 9px; cursor: pointer; }
  .tabs button:hover { color: var(--text); }
  .tabs button.on { background: var(--surface-2); color: var(--text); }
  .tabs .icon { padding: 6px 8px; }
  .spacer { flex: 1; }
  .body { overflow-y: auto; padding: 6px 18px 18px; min-height: 200px; }
  section { margin-top: 14px; }
  h4 { margin: 0 0 8px; font-size: 0.92em; display: flex; align-items: center; gap: 8px; }
  .count { color: var(--dim); font-weight: 400; }
  .off { color: var(--amber); font-weight: 400; font-size: 0.85em; }
  .sub { color: var(--dim); font-size: 0.84em; margin: 4px 0; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip { background: var(--accent-soft); color: var(--text); padding: 3px 10px; border-radius: 99px; font-size: 0.84em; }
  .obs { padding: 10px 12px; margin-bottom: 8px; border: 1px solid var(--border); border-radius: var(--r-card); background: var(--surface); }
  .oline { display: flex; align-items: baseline; gap: 8px; }
  .facet { color: var(--dim); font-size: 0.78em; white-space: nowrap; }
  .stmt { flex: 1; font-weight: 500; }
  .meter { height: 3px; background: var(--surface-2); border-radius: 3px; margin: 6px 0 4px; overflow: hidden; }
  .meter span { display: block; height: 100%; background: var(--accent); border-radius: 3px; }
  .meta { color: var(--dim); font-size: 0.76em; }
  .quote { color: var(--text-2); font-size: 0.82em; margin-top: 3px; font-style: italic; }
  .quote span { color: var(--dim); font-style: normal; font-size: 0.92em; }
  .entry { display: flex; align-items: baseline; gap: 8px; padding: 5px 0; border-bottom: 1px solid var(--border); font-size: 0.9em; }
  .etext { flex: 1; }
  .used { color: var(--dim); font-size: 0.8em; font-variant-numeric: tabular-nums; }
  .mini { border: 1px solid var(--border); background: transparent; color: var(--dim); font: inherit; font-size: 0.74em; padding: 1px 8px; border-radius: 99px; cursor: pointer; white-space: nowrap; }
  .mini:hover { color: var(--red); border-color: var(--red); }
  .empty { color: var(--dim); padding: 20px 4px; font-size: 0.9em; }
  .jhead { display: flex; align-items: center; gap: 10px; margin: 10px 0 6px; }
  .seg { display: flex; background: var(--bg-deep); border-radius: 9px; padding: 2px; gap: 2px; }
  .seg button { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.8em; padding: 3px 10px; border-radius: 7px; cursor: pointer; }
  .seg button.on { background: var(--surface-2); color: var(--text); }
  .review { color: var(--dim); font-size: 0.8em; margin-left: auto; }
  .jrow { display: grid; grid-template-columns: 92px 14px 1fr; gap: 8px; padding: 7px 0; border-bottom: 1px solid var(--border); }
  .jtime { color: var(--dim); font-size: 0.78em; font-variant-numeric: tabular-nums; padding-top: 2px; }
  .jdot { width: 8px; height: 8px; border-radius: 50%; margin-top: 6px; background: var(--accent); }
  .jdot.remove, .jdot.clear, .jdot.forget, .jdot.contradict { background: var(--red); }
  .jdot.patch, .jdot.confirm { background: var(--amber); }
  .jdot.profile.add { background: var(--green); }
  .jline { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; font-size: 0.88em; }
  .jwhere { color: var(--text-2); }
  .jsrc { color: var(--dim); font-size: 0.9em; margin-left: auto; }
  .jtext { font-size: 0.9em; margin-top: 2px; }
  .jold { color: var(--dim); font-size: 0.8em; margin-top: 2px; }
  :global([data-look='glass']) .tabs button, :global([data-look='glass']) .seg, :global([data-look='glass']) .seg button { border-radius: 99px; }
</style>
