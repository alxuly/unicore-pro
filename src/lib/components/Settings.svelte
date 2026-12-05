<script lang="ts">
  import { EDITION, flavorName } from '../edition'
  import { app } from '../store.svelte'
  import { THEMES, palette, edgeStyle, systemTheme, SYSTEM_KEYS, type Theme } from '../theme'
  import Modal from './Modal.svelte'
  import Icon from './Icon.svelte'
  import WorkSettings from './WorkSettings.svelte'
  import Devices from './Devices.svelte'
  import Sync from './Sync.svelte'
  import { deskApp as inTauri } from '../api'
  import { checkUpdates, fetchCore, installApp, restartBackend, type UpdateStatus } from '../native'

  let tab = $state<'look' | 'work' | 'devices' | 'updates'>(app.settingsTab)
  let updates = $state<UpdateStatus | null>(null)
  let checking = $state(false)
  let working = $state('')

  async function check() {
    checking = true
    try {
      updates = await checkUpdates(app.state?.version)
    } catch (e: any) {
      updates = { configured: true, app_current: '', app_newer: false, app_installable: false, core_newer: false, error: String(e) }
    }
    checking = false
  }
  let asked = false                       // once per opening: a null answer (browser) must not ask again and again
  $effect(() => {
    if (tab === 'updates' && !asked && inTauri) {
      asked = true
      check()
    }
  })

  async function updateCore() {
    working = 'core'
    try {
      const version = await fetchCore()
      app.toast('[unicore] ' + version + ' скачан — перезапускаю', 'ok', 4)
      if (app.state?.project) {
        app.switching = 'Ставлю [unicore] ' + version + '…'
        await restartBackend(app.state.project)
      }
      updates = null
    } catch (e: any) {
      app.toast(String(e), 'error', 8)
    }
    working = ''
  }

  async function updateApp() {
    working = 'app'
    try {
      const done = await installApp()
      if (!done) app.toast('Новой версии приложения нет', 'info')
    } catch (e: any) {
      app.toast(String(e), 'error', 8)
    }
    working = ''
  }
  const set = <K extends keyof typeof app.prefs>(key: K, value: (typeof app.prefs)[K]) => {
    app.prefs[key] = value
    app.savePrefs()
  }
  const sections: [string, Theme[]][] = [['Системная', SYSTEM_KEYS.map(systemTheme)], ['Тёмные', THEMES.filter((t) => !t.light)], ['Светлые', THEMES.filter((t) => t.light)]]
</script>

<Modal onclose={() => (app.modal = '')} width={820}>
  <div class="head">
    <h2>Настройки</h2>
    <div class="tabs">
      <button class:on={tab === 'look'} onclick={() => (tab = 'look')}><Icon name="palette" size={14} /> Вид</button>
      <button class:on={tab === 'work'} onclick={() => (tab = 'work')}><Icon name="gear" size={14} /> Работа</button>
      <button class:on={tab === 'devices'} onclick={() => (tab = 'devices')}><Icon name="server" size={14} /> Устройства</button>
      <button class:on={tab === 'updates'} onclick={() => (tab = 'updates')}><Icon name="refresh" size={14} /> Обновления{#if app.updateBadge}<span class="badge-dot"></span>{/if}</button>
    </div>
    <button class="close" onclick={() => (app.modal = '')}><Icon name="x" /></button>
  </div>
  <div class="body">
    {#if tab === 'look'}
      <section class="rows looks">
        <div class="line">
          <span>Вид окна<small>Системный — как приложения Apple: системный шрифт, разделители, переключатели. Стекло — полупрозрачные панели над цветом темы. Классика — плотные панели, как раньше.</small></span>
          <div class="seg">
            <button class:on={app.prefs.look === 'system'} onclick={() => set('look', 'system')}>Системный</button>
            <button class:on={app.prefs.look === 'glass'} onclick={() => set('look', 'glass')}>Стекло</button>
            <button class:on={app.prefs.look === 'classic'} onclick={() => set('look', 'classic')}>Классика</button>
          </div>
        </div>
        {#if app.prefs.look === 'glass'}
          <label class="line"><span>Меньше прозрачности<small>Панели плотнее — текст читается лучше на ярком фоне</small></span>
            <input type="checkbox" checked={app.prefs.transparency === 'less'} onchange={(e) => set('transparency', (e.target as HTMLInputElement).checked ? 'less' : 'normal')} /></label>
        {/if}
      </section>
      <section>
        <h4>Тема</h4>
        <p class="hint">Все темы [unicore]: окно, панель, карточки и подсветка собираются из цветов темы.</p>
        {#each sections as [title, list] (title)}
          <div class="sub">{title}</div>
          <div class="grid">
            {#each list as theme (theme.key)}
              {@const p = palette(theme)}
              <button class="theme" class:on={app.prefs.theme === theme.key} onclick={() => set('theme', theme.key)} title={theme.name}>
                <!-- 3.12: the tile IS the theme — its page, its top-bar edge, its name in its own colours -->
                <div class="preview" style="background:{app.prefs.look === 'glass'
                  ? `radial-gradient(circle at 15% 10%, ${p['--glow-1']}, transparent 65%), radial-gradient(circle at 95% 25%, ${p['--glow-2']}, transparent 60%), ${p['--bg']}`
                  : p['--bg']}">
                  <div class="pedge" style="background:{edgeStyle(theme)}"></div>
                  <div class="pname" style="color:{p['--text']}">{theme.name.split(' · ')[0]}</div>
                  <div class="prow">
                    <span class="pchip" style="background:{p['--accent']};color:{p['--bg']}">[unicore]</span>
                    <span class="pdim" style="color:{p['--dim']}">{theme.name.includes(' · ') ? theme.name.split(' · ').slice(1).join(' · ') : 'тема'}</span>
                  </div>
                  <div class="pedge low" style="background:{edgeStyle(theme)}"></div>
                </div>
              </button>
            {/each}
          </div>
        {/each}
      </section>
      <section class="rows">
        <label class="line">
          <span>Размер текста</span>
          <input type="range" min="12" max="18" step="1" value={app.prefs.fontSize} oninput={(e) => set('fontSize', Number((e.target as HTMLInputElement).value))} />
          <span class="val">{app.prefs.fontSize}</span>
        </label>
        <div class="line">
          <span>Плотность</span>
          <div class="seg">
            <button class:on={app.prefs.density === 'compact'} onclick={() => set('density', 'compact')}>Компактно</button>
            <button class:on={app.prefs.density === 'cozy'} onclick={() => set('density', 'cozy')}>Свободно</button>
          </div>
        </div>
        <div class="line">
          <span>Ширина разговора</span>
          <div class="seg">
            <button class:on={app.prefs.width === 'narrow'} onclick={() => set('width', 'narrow')}>Читаемая</button>
            <button class:on={app.prefs.width === 'wide'} onclick={() => set('width', 'wide')}>Во всё окно</button>
          </div>
        </div>
        <label class="line"><span>Анимации</span><input type="checkbox" checked={app.prefs.motion} onchange={(e) => set('motion', (e.target as HTMLInputElement).checked)} /></label>
      </section>
    {:else if tab === 'devices'}
      <Devices />
      <Sync />
    {:else if tab === 'updates'}
      <section class="rows">
        {#if !inTauri}
          <div class="line info"><span>Обновления ставит приложение {EDITION.short}; в браузере их нет.</span></div>
        {:else if !updates}
          <div class="line info"><span>Проверяю канал обновлений…</span></div>
        {:else if !updates.configured}
          <div class="line info"><span>В этой сборке канал обновлений не настроен: новые версии ставятся из установщика.</span></div>
        {:else}
          {#if updates.error}<div class="line info err"><span>{updates.error}</span></div>{/if}
          <div class="line">
            <span>Приложение {EDITION.short} {updates.app_current}
              <small>{updates.app_newer ? 'Есть ' + updates.app_latest + (updates.app_installable ? ' — поставится и перезапустит окно' : ' — эта сборка не умеет ставить его сама, скачайте установщик') : 'Последняя версия'}</small></span>
            {#if updates.app_newer && updates.app_installable}<button class="open primary" disabled={!!working} onclick={updateApp}>{working === 'app' ? 'Ставлю…' : 'Обновить'}</button>{/if}
          </div>
          <div class="line">
            <span>Движок [unicore] {updates.core_current ? 'R' + updates.core_current : ''}
              <small>{updates.core_pending && !updates.core_newer ? 'Скачан ' + updates.core_pending + ' — включится при следующем запуске' : updates.core_newer ? 'Есть ' + updates.core_latest + ' — без переустановки приложения' : 'Последняя версия'}</small></span>
            {#if updates.core_newer}<button class="open primary" disabled={!!working} onclick={updateCore}>{working === 'core' ? 'Скачиваю…' : 'Обновить'}</button>{/if}
          </div>
          {#if updates.core_newer && updates.core_notes}<div class="notes">{updates.core_notes}</div>{/if}
          {#if updates.app_newer && updates.app_notes}<div class="notes">{updates.app_notes}</div>{/if}
          <label class="line"><span>Проверять при запуске<small>Раз в 6 часов, тихо; о новой версии скажет подсказка.</small></span><input type="checkbox" checked={app.prefs.autoUpdate} onchange={(e) => set('autoUpdate', (e.target as HTMLInputElement).checked)} /></label>
        {/if}
        {#if inTauri}<div class="line"><span></span><button class="open" disabled={checking} onclick={check}>{checking ? 'Проверяю…' : 'Проверить сейчас'}</button></div>{/if}
      </section>
    {:else}
      <section class="rows">
        <div class="line">
          <span>Отправка</span>
          <div class="seg">
            <button class:on={app.prefs.send === 'enter'} onclick={() => set('send', 'enter')}>Enter</button>
            <button class:on={app.prefs.send === 'mod'} onclick={() => set('send', 'mod')}>Ctrl/⌘ + Enter</button>
          </div>
        </div>
        <label class="line"><span>Показывать размышления модели</span><input type="checkbox" checked={app.prefs.thoughts} onchange={(e) => set('thoughts', (e.target as HTMLInputElement).checked)} /></label>
        <label class="line"><span>Размышления раскрыты после ответа</span><input type="checkbox" checked={app.prefs.thoughtsOpen} disabled={!app.prefs.thoughts} onchange={(e) => set('thoughtsOpen', (e.target as HTMLInputElement).checked)} /></label>
        <WorkSettings />
        <div class="line info">
          <span>Сессии, проекты, модели, ключи и настройки хранятся на этом компьютере. Команды — «/» в поле ввода или Ctrl K.</span>
        </div>
      </section>
    {/if}
  </div>
</Modal>

<style>
  .head { display: flex; align-items: center; gap: 16px; padding: 14px 16px 12px 20px; border-bottom: 1px solid var(--border); }
  h2 { margin: 0; font-size: 1.1em; }
  .tabs { display: flex; gap: 4px; }
  .tabs button { display: flex; align-items: center; gap: 6px; border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.9em; padding: 5px 10px; border-radius: 7px; cursor: pointer; }
  .tabs button.on { background: var(--hover); color: var(--text); }
  .close { margin-left: auto; border: 0; background: transparent; color: var(--dim); width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center; cursor: pointer; }
  .close:hover { background: var(--hover); color: var(--text); }
  .body { overflow-y: auto; padding: 8px 20px 20px; min-height: min(520px, calc(100vh - 160px)); }   /* the window keeps its size between tabs */
  section { margin-top: 12px; }
  h4 { margin: 8px 0 2px; font-size: 0.95em; }
  .hint { margin: 0 0 8px; color: var(--dim); font-size: 0.86em; }
  .sub { font-size: 0.82em; font-weight: 600; color: var(--dim); margin: 12px 0 6px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 12px; }
  :global([data-phone='yes']) .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  :global([data-phone='yes']) .body { padding: 8px 12px 16px; }
  .theme { border: 1px solid var(--border); background: transparent; border-radius: 10px; padding: 4px; cursor: pointer; text-align: left; color: var(--text-2); font: inherit; }
  .theme:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .theme:hover { border-color: var(--border-strong); }
  .theme.on { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); color: var(--text); }
  .preview { aspect-ratio: 16 / 7; border-radius: 6px; display: flex; flex-direction: column; overflow: hidden; }
  .pedge { height: 5px; flex: none; }
  .pedge.low { height: 3px; margin-top: auto; opacity: 0.75; }
  .pname { padding: 9px 10px 0; font-weight: 650; font-size: 0.9em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .prow { display: flex; align-items: center; gap: 6px; padding: 6px 10px 8px; min-width: 0; }
  .pchip { font-family: var(--mono); font-size: 0.7em; font-weight: 700; padding: 1px 5px; border-radius: 4px; flex: none; }
  .pdim { font-size: 0.74em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .looks { margin-top: 4px; }
  small { display: block; color: var(--dim); font-size: 0.82em; margin-top: 2px; }
  :global([data-look='glass']) .theme { border-radius: 14px; }
  :global([data-look='glass']) .preview { border-radius: 10px; }
  :global([data-look='glass']) .seg, :global([data-look='glass']) .seg button { border-radius: 99px; }
  .badge-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); }
  .notes { white-space: pre-wrap; color: var(--text-2); font-size: 0.84em; padding: 6px 0 10px; border-bottom: 1px solid var(--border); max-height: 180px; overflow: auto; }
  .err span { color: var(--red); }
  .open.primary { background: var(--accent); color: var(--on-accent); border-color: transparent; font-weight: 600; }
  .rows { display: flex; flex-direction: column; gap: 4px; margin-top: 18px; }
  .line { display: flex; align-items: center; gap: 12px; padding: 9px 0; border-bottom: 1px solid var(--border); }
  .line > span:first-child { flex: 1; }
  .line.info { color: var(--dim); font-size: 0.88em; border: 0; }
  .open { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.88em; padding: 5px 12px; border-radius: 8px; cursor: pointer; }
  .val { width: 2ch; text-align: right; color: var(--dim); font-variant-numeric: tabular-nums; }
  input[type='range'] { accent-color: var(--accent); width: 180px; }
  input[type='checkbox'] { accent-color: var(--accent); width: 16px; height: 16px; }
  .seg { display: flex; background: var(--bg-deep); border-radius: 9px; padding: 2px; gap: 2px; }
  .seg button { border: 0; background: transparent; color: var(--dim); font: inherit; font-size: 0.86em; padding: 5px 11px; border-radius: 7px; cursor: pointer; }
  .seg button.on { background: var(--surface-2); color: var(--text); }
</style>
