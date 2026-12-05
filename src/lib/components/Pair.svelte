<script lang="ts">
  import { EDITION, flavorName } from '../edition'
  import { phoneHome, toComputers, inPhoneApp } from '../api'
  // A phone (or another computer) meets this computer's [unicore] for the first time: `unicore remote` shows a
  // 6-digit code there; typed here once, it gives this device its own key (kept on the device).
  // base: the computer's address when the window is the phone app's own (empty: this page came from the computer)
  let { info, onpaired, base = '', onother }: { info: { computer: string; flavor: string; version: string; others?: { flavor: string; port: number }[] };
    onpaired: (token: string) => void; base?: string; onother?: (port: number) => void } = $props()

  const elsewhere = (port: number) => base ? '#' : `${location.protocol}//${location.hostname}:${port}/` + (phoneHome ? '#home=' + encodeURIComponent(phoneHome) : '')

  let code = $state('')
  let name = $state(guess())
  let busy = $state(false)
  let error = $state('')

  function guess() {
    const agent = navigator.userAgent
    if (/Mobile/.test(agent) && /Safari/.test(agent)) return 'Телефон'
    if (/Android/.test(agent)) return 'Android'
    if (/Mac/.test(agent)) return 'Mac'
    if (/Windows/.test(agent)) return 'Windows'
    return 'Устройство'
  }

  const digits = $derived(code.replace(/\D/g, '').slice(0, 6))

  async function pair(event?: Event) {
    event?.preventDefault()
    if (digits.length !== 6 || busy) return
    busy = true
    error = ''
    try {
      const response = await fetch(base + '/api/pair', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code: digits, name }) })
      const data = await response.json().catch(() => ({}))
      if (!response.ok || !data.token) throw new Error(data.error || 'Не получилось подключиться')
      onpaired(data.token)
    } catch (problem: any) {
      error = problem?.message || String(problem)
      code = ''
    }
    busy = false
  }
</script>

<div class="page">
  <form class="card glass thick" onsubmit={pair}>
    <div class="brand">[unicore]{#if info.flavor !== 'unicore'}<span class="pro">{EDITION.mark.toUpperCase()}</span>{/if}</div>
    <h1>Подключение к компьютеру</h1>
    <p class="where">{info.computer}{info.version ? ' · R' + info.version : ''}</p>
    <p class="hint">{info.flavor === 'pro' ? 'В приложении ' + EDITION.short + ' на компьютере: Настройки → Устройства' : 'На компьютере в окне «unicore remote»'} показан код из шести цифр. Введите его один раз — дальше это устройство подключается само.</p>
    <!-- svelte-ignore a11y_autofocus -->
    <input class="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]*" maxlength="7" placeholder="000 000" autofocus
      value={digits.length > 3 ? digits.slice(0, 3) + ' ' + digits.slice(3) : digits}
      oninput={(e) => { code = (e.target as HTMLInputElement).value; if (code.replace(/\D/g, '').length === 6) pair() }} />
    <label class="name">Имя этого устройства
      <input bind:value={name} maxlength="60" />
    </label>
    {#if error}<p class="error">{error}</p>{/if}
    <button class="go" disabled={digits.length !== 6 || busy}>{busy ? 'Подключаю…' : 'Подключить'}</button>
    <p class="small">{#if info.flavor !== 'pro'}Доступ можно отозвать на компьютере: <code>unicore remote devices</code>.{:else}Доступ можно отозвать там же, на компьютере.{/if} Связь идёт внутри вашего Tailscale.</p>
    {#each info.others || [] as item (item.port)}
      <a class="other" href={elsewhere(item.port)} onclick={(event) => { if (onother) { event.preventDefault(); onother(item.port) } }}>На этом компьютере открыт и {flavorName(item.flavor)} — перейти</a>
    {/each}
    {#if phoneHome || inPhoneApp}<button type="button" class="other back" onclick={toComputers}>‹ Все компьютеры</button>{/if}
  </form>
</div>

<style>
  .page { min-height: 100dvh; display: grid; place-items: center; padding: max(16px, env(safe-area-inset-top)) 16px max(16px, env(safe-area-inset-bottom)); }
  .card { width: min(420px, 100%); display: flex; flex-direction: column; gap: 12px; padding: 26px 22px 20px; border-radius: 24px; background: var(--surface); border: 1px solid var(--border-strong); text-align: center; }
  .brand { font-family: var(--mono); font-weight: 700; font-size: 1.5em; color: var(--accent); display: flex; justify-content: center; align-items: center; gap: 8px; }
  .pro { font-family: var(--sans); font-size: 0.42em; font-weight: 800; padding: 2px 7px; border-radius: 99px; background: var(--accent-soft); color: var(--accent); }
  h1 { margin: 4px 0 0; font-size: 1.15em; }
  .where { margin: 0; color: var(--text-2); font-family: var(--mono); font-size: 0.86em; overflow-wrap: anywhere; }
  .hint { margin: 0; color: var(--dim); font-size: 0.9em; text-wrap: balance; }
  .code { font: 600 2em var(--mono); letter-spacing: 0.12em; text-align: center; padding: 12px 8px; border-radius: 16px; border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); outline: 0; width: 100%; }
  .code:focus { border-color: var(--accent); box-shadow: 0 0 0 4px var(--accent-soft); }
  .name { display: flex; flex-direction: column; gap: 6px; text-align: left; color: var(--dim); font-size: 0.84em; }
  .name input { font: inherit; font-size: 16px; padding: 10px 12px; border-radius: 12px; border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); outline: 0; }
  .go { border: 0; border-radius: 14px; padding: 13px; background: var(--accent); color: var(--on-accent); font: inherit; font-weight: 700; cursor: pointer; }
  .go:disabled { opacity: 0.45; }
  /* the system look: a system sheet — the system font, a grouped background, the code in a plain field */
  :global([data-look='system']) .page { background: var(--grouped, var(--bg)); }
  :global(:root[data-look='system']) .page .card { border: 0; border-radius: 14px; box-shadow: none; background: transparent; }
  :global([data-look='system']) .brand { font-family: var(--sans); color: var(--text); font-weight: 700; letter-spacing: -0.02em; }
  :global([data-look='system']) .pro { background: var(--fill); color: var(--text-2); }
  :global([data-look='system']) .code { border: 0; border-radius: 12px; background: var(--surface); }
  :global([data-look='system']) .code:focus { box-shadow: 0 0 0 3.5px var(--accent-soft); }
  :global([data-look='system']) .name input { border: 0; border-radius: 10px; background: var(--surface); }
  :global([data-look='system']) .go { border-radius: 12px; font-weight: 600; color: #fff; }
  .error { margin: 0; color: var(--red); font-size: 0.9em; }
  .small { margin: 0; color: var(--dim); font-size: 0.78em; }
  .back { border: 0; background: transparent; font: inherit; padding: 0; cursor: pointer; }
  .other { display: block; margin-top: 12px; color: var(--accent); font-size: 0.85em; text-decoration: none; }
  code { font-family: var(--mono); }
</style>
