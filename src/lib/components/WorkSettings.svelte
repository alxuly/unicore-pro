<script lang="ts">
  // The knobs of [unicore] itself, natively: the same values as /settings in the terminal (runtime_settings.py),
  // saved for every start of [unicore] on this computer.
  import { app } from '../store.svelte'
  import { get, post } from '../api'
  import { onMount } from 'svelte'

  let data = $state<any>(null)
  let error = $state('')
  let saving = $state('')

  async function load() {
    try {
      data = await get<any>('/api/settings')
      error = ''
    } catch (e: any) {
      error = e?.message || String(e)
    }
  }
  onMount(load)

  async function set(key: string, value: unknown) {
    saving = key
    try {
      const answer = await post<any>('/api/settings', { key, value })
      data = answer.settings
    } catch (e: any) {
      app.toast(e?.message || String(e), 'error', 6)
    }
    saving = ''
  }

  function number(key: string, text: string) {
    const trimmed = text.trim()
    if (!trimmed) return set(key, null)
    const value = Number(trimmed)
    if (!Number.isInteger(value)) return app.toast('Нужно целое число', 'error')
    set(key, value)
  }

  const v = $derived(data?.values || {})
  // Temperature: the model's own, «auto» (the agent picks it for each request), or the person's number on a slider
  const tMode = $derived(v.temperature === 'auto' ? 'auto' : typeof v.temperature === 'number' ? 'own' : 'model')
  let slider = $state(0.5)
  $effect(() => { if (typeof v.temperature === 'number') slider = v.temperature })
  let sliderTimer: ReturnType<typeof setTimeout> | undefined
  function slide(value: number) {
    slider = value
    clearTimeout(sliderTimer)
    sliderTimer = setTimeout(() => set('temperature', Math.round(value * 100) / 100), 250)
  }
  const tWord = (t: number) => t <= 0.25 ? 'строго, для правок' : t <= 0.45 ? 'точно, для кода' : t <= 0.75 ? 'сбалансированно' : t <= 1.1 ? 'живо, для идей' : 'смело, много фантазии'
  const RETRY: [string, string][] = [['patient', 'Терпеливо'], ['quick', 'Быстро'], ['off', 'Не повторять']]
  const ADAPT: [string, string][] = [['off', 'Нет'], ['light', 'Слегка'], ['full', 'Полностью']]
  const COMPACT: [string, string][] = [['off', 'Выкл'], ['50', '50%'], ['60', '60%'], ['70', '70%'], ['80', '80%'], ['90', '90%']]
</script>

{#if error}
  <div class="line info"><span>Настройки [unicore] недоступны: {error}</span><button class="open" onclick={load}>Ещё раз</button></div>
{:else if !data}
  <div class="line info"><span>Загружаю настройки [unicore]…</span></div>
{:else}
  <h4>Защита</h4>
  <label class="line"><span>SECURE — компьютер в безопасности
    <small>Опасное агенту запрещено в любом режиме: стереть диск или дом, запустить скрипт из сети, поставить автозапуск, тронуть пароли и ключи. Установка пакетов, скачивание, push и удаление спрашивают даже в YOLO+. Текст из файлов и сайтов, который пытается командовать агентом, помечается.</small></span>
    <input type="checkbox" checked={v.secure} disabled={saving === 'secure'} onchange={(e) => set('secure', (e.target as HTMLInputElement).checked)} /></label>
  <div class="line"><span>SECURE PRO — агент как антивирус
    <small>Проверяет автозапуск, процессы, сеть, недавно скачанные программы и профили оболочки. Каждое действие — остановить процесс, убрать автозапуск, файл в карантин — только с вашим подтверждением; ничего не удаляется.</small></span>
    <div class="row">
      <button class="open" onclick={() => { app.modal = ''; app.send('/secure pro') }}>Проверить компьютер</button>
      <input type="checkbox" title="Инструменты проверки в каждой сессии" checked={v.secure_pro} disabled={saving === 'secure_pro'} onchange={(e) => set('secure_pro', (e.target as HTMLInputElement).checked)} />
    </div></div>

  <h4>Режимы работы</h4>
  <label class="line"><span>EXTREME — максимум без раздувания
    <small>Старые большие выводы убираются из запроса, сжатие с 60%, память рядом с последним сообщением, разбор каждого хода, экономная работа модели.</small></span>
    <input type="checkbox" checked={v.extreme} disabled={saving === 'extreme'} onchange={(e) => set('extreme', (e.target as HTMLInputElement).checked)} /></label>
  <label class="line"><span>RAGE — всё, что может модель
    <small>Самые длинные ответы, ожидание до 10 минут, до 120 шагов, строгая проверка своей работы. Дороже и дольше.</small></span>
    <input type="checkbox" checked={v.rage} disabled={saving === 'rage'} onchange={(e) => set('rage', (e.target as HTMLInputElement).checked)} /></label>

  <h4>Модели этого компьютера</h4>
  <div class="line"><span>Мощность<small>{v.local_power === 'max'
      ? 'Весь компьютер — модели: все ядра, всё на видеокарту, что влезет, большой пакет, модель не выгружается, высокий приоритет. Ollama, LM Studio и свой llama.cpp.'
      : 'Компьютер остаётся отзывчивым: модель делит его с остальными программами.'} Применится при следующем подключении локальной модели; свой llama.cpp перезапустится сам.</small></span>
    <div class="seg">{#each [['normal', 'Обычная'], ['max', 'Максимум']] as [key, title]}<button class:on={(v.local_power || 'normal') === key} disabled={saving === 'local_power'} onclick={() => set('local_power', key)}>{title}</button>{/each}</div></div>

  <h4>Ответы модели</h4>
  <div class="line temp"><span>Температура<small>{tMode === 'model' ? (data.temperature_now?.preset
        ? 'Как рекомендуют авторы: ' + data.temperature_now.preset + ' — ' + data.temperature_now.value + ' (и их top_p, top_k).'
        : 'Как задумали авторы модели. Для знакомых моделей (Qwen3.8, Qwen3) [unicore] сам ставит их рекомендацию — модель узнаётся по имени или по файлу.')
      : tMode === 'auto' ? 'Агент выбирает сам для каждого запроса: правки и проверки — точнее, объяснения — средне, идеи и тексты — живее, при повторе одного шага — чуть выше, чтобы выйти из круга. У знакомой модели — вокруг её рекомендации (Qwen3.8: 0.7…1.1).'
        + (data.temperature_now?.value != null ? ' Сейчас ' + data.temperature_now.value + ' — ' + data.temperature_now.reason + '.' : '')
      : 'Ваше число для каждого ответа: меньше — точнее и предсказуемее, больше — разнообразнее.'}</small></span>
    <div class="seg">{#each [['model', 'Как у модели'], ['auto', 'Авто'], ['own', 'Своя']] as [key, title]}
      <button class:on={tMode === key} disabled={saving === 'temperature'} onclick={() => set('temperature', key === 'own' ? slider : key)}>{title}</button>{/each}</div></div>
  <div class="line"><span>Подобрать под модель
    <small>{data.autotemp
      ? 'Последний подбор (' + data.autotemp.model + ', ' + data.autotemp.when + '): лучшая ' + data.autotemp.chosen + ' — '
        + Object.entries(data.autotemp.table).map(([t, r]: [string, any]) => t + ': ' + r.right + '/' + r.asked).join(' · ') + '.'
      : 'Модель решит короткие задачи с одним верным ответом при 0.1, 0.4, 0.7 и 1.0; лучшая температура поставится сама. Минута на облачной модели, несколько — на локальной.'}</small></span>
    <button class="open" onclick={() => { app.modal = ''; app.send('/autotemp') }}>{data.autotemp ? 'Подобрать снова' : 'Подобрать'}</button></div>
  {#if tMode === 'own'}
    <div class="slider">
      <span class="end">точнее</span>
      <input type="range" min="0" max="2" step="0.05" value={slider} aria-label="Температура"
        oninput={(e) => slide(Number((e.target as HTMLInputElement).value))} style="--fill: {slider / 2 * 100}%" />
      <span class="end">живее</span>
      <span class="val"><b>{slider.toFixed(2)}</b> {tWord(slider)}</span>
    </div>
  {/if}
  <div class="line"><span>Лимит одного ответа<small>Токенов; пусто — из профиля ({data.profile.max_output ?? '?'}). Модели с размышлениями тратят часть на них.</small></span>
    <input class="num" type="number" min={data.limits.max_output[0]} max={data.limits.max_output[1]} placeholder="профиль" value={v.max_output ?? ''}
      onchange={(e) => number('max_output', (e.target as HTMLInputElement).value)} /></div>
  <label class="line"><span>Ответ упёрся в лимит — поднять и повторить<small>До потолка ниже.</small></span>
    <input type="checkbox" checked={v.auto_raise} onchange={(e) => set('auto_raise', (e.target as HTMLInputElement).checked)} /></label>
  <div class="line"><span>Потолок автоподъёма<small>Токенов.</small></span>
    <input class="num" type="number" min={data.limits.output_cap[0]} max={data.limits.output_cap[1]} value={v.output_cap}
      onchange={(e) => number('output_cap', (e.target as HTMLInputElement).value)} /></div>
  <div class="line"><span>Ожидание ответа модели<small>Секунд молчания; пусто — из профиля ({data.profile.timeout ?? 60} с).</small></span>
    <input class="num" type="number" min={data.limits.timeout[0]} max={data.limits.timeout[1]} placeholder="профиль" value={v.timeout ?? ''}
      onchange={(e) => number('timeout', (e.target as HTMLInputElement).value)} /></div>
  <div class="line"><span>Если модель не отвечает</span>
    <div class="seg">{#each RETRY as [key, title]}<button class:on={v.retry === key} onclick={() => set('retry', key)}>{title}</button>{/each}</div></div>
  <div class="line"><span>Тон подстраивается под вас<small>{data.tone}</small></span>
    <div class="seg">{#each ADAPT as [key, title]}<button class:on={v.adapt === key} onclick={() => set('adapt', key)}>{title}</button>{/each}</div></div>

  <h4>Контекст и память</h4>
  {#if data.autocompact !== undefined && data.profile.context_window}
    <div class="line"><span>Автосжатие разговора<small>С какой заполненности окна старая часть заменяется пересказом.</small></span>
      <div class="seg">{#each COMPACT as [key, title]}<button class:on={(data.autocompact == null ? 'off' : String(data.autocompact)) === key} onclick={() => set('autocompact', key === 'off' ? 'off' : Number(key))}>{title}</button>{/each}</div></div>
  {/if}
  {#if data.review !== null}
    <label class="line"><span>Разбор после ответа<small>Модель коротко решает, что запомнить о вас и проекте (журнал — «Обучение»).</small></span>
      <input type="checkbox" checked={data.review} onchange={(e) => set('review', (e.target as HTMLInputElement).checked)} /></label>
  {/if}
  <label class="line"><span>Напоминать память в длинном разговоре</span>
    <input type="checkbox" checked={v.memory_anchor} onchange={(e) => set('memory_anchor', (e.target as HTMLInputElement).checked)} /></label>
{/if}

<style>
  h4 { margin: 18px 0 2px; font-size: 0.82em; color: var(--dim); font-weight: 600; }
  .line { display: flex; align-items: center; gap: 12px; padding: 9px 0; border-bottom: 1px solid var(--border); }
  .line > span:first-child { flex: 1; }
  small { display: block; color: var(--dim); font-size: 0.82em; margin-top: 2px; line-height: 1.4; }
  .row { display: flex; align-items: center; gap: 10px; }
  .num { width: 110px; border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); font: inherit; padding: 5px 9px; border-radius: 8px; outline: 0; }
  .num:focus { border-color: var(--accent-line); }
  .seg { display: flex; background: var(--bg-deep); border-radius: 9px; padding: 2px; gap: 2px; flex-wrap: wrap; }
  .seg button { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.82em; padding: 4px 10px; border-radius: 7px; cursor: pointer; }
  .seg button.on { background: var(--surface-2); color: var(--text); }
  .open { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.88em; padding: 5px 12px; border-radius: 8px; cursor: pointer; white-space: nowrap; }
  .info span { color: var(--text-2); }
  .slider { display: grid; grid-template-columns: auto 1fr auto; align-items: center; gap: 4px 12px; padding: 4px 0 12px; border-bottom: 1px solid var(--border); }
  .slider .end { color: var(--dim); font-size: 0.8em; }
  .slider .val { grid-column: 1 / -1; text-align: center; color: var(--text-2); font-size: 0.84em; }
  .slider .val b { color: var(--text); font-variant-numeric: tabular-nums; margin-right: 4px; }
  .slider input[type=range] { -webkit-appearance: none; appearance: none; width: 100%; height: 6px; border-radius: 99px; outline: 0; cursor: pointer;
    background: linear-gradient(to right, var(--accent) var(--fill), var(--bg-deep) var(--fill)); }
  .slider input[type=range]::-webkit-slider-thumb { -webkit-appearance: none; width: 18px; height: 18px; border-radius: 50%; background: var(--text);
    border: 3px solid var(--accent); box-shadow: 0 1px 6px rgb(0 0 0 / 0.35); }
  .slider input[type=range]::-moz-range-thumb { width: 14px; height: 14px; border-radius: 50%; background: var(--text); border: 3px solid var(--accent); }
  .slider input[type=range]:focus-visible::-webkit-slider-thumb { box-shadow: 0 0 0 4px var(--accent-soft); }
  input[type='checkbox'] { width: 16px; height: 16px; accent-color: var(--accent); }
  :global([data-look='glass']) .seg, :global([data-look='glass']) .seg button, :global([data-look='glass']) .open,
  :global([data-look='glass']) .num { border-radius: 99px; }
</style>
