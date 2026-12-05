<script lang="ts">
  import { EDITION, flavorName } from '../edition'
  // «Устройства»: this computer's [unicore] for the person's phone (`unicore remote`, Tailscale). On the computer:
  // open or close the access, the address and the one-time code, the paired devices. On a paired phone: the same
  // list and the code for the next device — opening and closing stay on the computer.
  import { onMount, onDestroy } from 'svelte'
  import { app } from '../store.svelte'
  import { get, post, inTauri } from '../api'

  type Running = { flavor: string; address: string; name: string; port: number; code: string }
  type View = { remote: boolean; devices: { id: number; name: string; seen: number }[]; code: string; running: Running[]; own: string | false }

  let view = $state<View | null>(null)
  let error = $state('')
  let busy = $state(false)
  let timer: ReturnType<typeof setInterval> | undefined

  const mine = inTauri ? 'pro' : 'unicore'        // which [unicore] this window is
  const opened = $derived(view?.running.find((item) => item.flavor === mine))
  const other = $derived(view?.running.find((item) => item.flavor !== mine))
  const title = (flavor: string) => (flavor === 'pro' ? 'unicore pro' : 'unicore (терминал)')
  const spaced = (code: string) => code.slice(0, 3) + ' ' + code.slice(3)

  async function load() {
    try { view = await get<View>('/api/devices') } catch (problem: any) { error = problem?.message || String(problem) }
  }
  onMount(() => { load(); timer = setInterval(load, 3000) })      // a code is used up when a device pairs
  onDestroy(() => clearInterval(timer))

  async function turn(on: boolean) {
    busy = true
    error = ''
    try {
      view = await post<View>('/api/remote', { op: on ? 'start' : 'stop', pro: mine === 'pro' })
    } catch (problem: any) {
      error = problem?.message || String(problem)
      await load()
    }
    busy = false
  }

  async function revoke(id: number) {
    try { view = await post<View>('/api/devices/revoke', { id }) } catch (problem: any) { app.toast(problem?.message || String(problem), 'error', 6) }
  }

  async function copy(text: string) {
    try { await navigator.clipboard.writeText(text); app.toast('Адрес скопирован', 'info', 2) } catch { /* no clipboard here */ }
  }
</script>

{#if !view}
  <div class="line info"><span>{error ? 'Не получилось узнать: ' + error : 'Смотрю…'}</span></div>
{:else if view.remote}
  <h4>Это устройство</h4>
  <div class="line info"><span>Вы работаете в {title(app.state?.remote?.flavor || 'unicore')} компьютера {app.state?.remote?.computer || ''}.
    <small>Сессии, файлы, модели и настройки работы — этого компьютера. Вид окна (тема, шрифт) хранится на этом устройстве, отдельно для каждого адреса.</small></span></div>
  <h4>Ещё одно устройство</h4>
  <div class="line"><span>Код подключения<small>На новом устройстве откройте этот же адрес и введите код. Он на одно устройство и действует 10 минут.</small></span>
    <b class="code">{spaced(view.code)}</b></div>
{:else}
  <h4>С телефона и других своих устройств</h4>
  <div class="line"><span>Открыть этот {flavorName(mine)} своим устройствам
    <small>Через Tailscale: связь идёт только между вашими устройствами, в интернет ничего не открывается. Телефон работает в сессиях, файлах и моделях этого компьютера; SECURE для такой сессии включён. Доступ закрывается вместе с этим окном.</small></span>
    <input type="checkbox" checked={!!opened} disabled={busy || (!!opened && !view.own)} onchange={(e) => turn((e.target as HTMLInputElement).checked)} /></div>
  {#if busy && !opened}<div class="line info"><span>Открываю…</span></div>{/if}
  {#if error}<pre class="problem">{error}</pre>{/if}
  {#each [opened, other].filter(Boolean) as item (item?.flavor)}
    {#if item}
      <div class="open-card">
        <div class="what">{title(item.flavor)}{#if item === opened && !view.own}<small> · открыт из терминала</small>{/if}</div>
        <div class="pair">
          <div><small>Адрес — откройте на телефоне</small>
            <button class="address" onclick={() => copy(`http://${item.name || item.address}:${item.port}`)} title="Скопировать">http://{item.name || item.address}:{item.port}</button>
            {#if item.name && item.name !== item.address}<small>или http://{item.address}:{item.port}</small>{/if}</div>
          <div><small>Код, один раз</small><b class="code big">{spaced(item.code)}</b></div>
        </div>
      </div>
    {/if}
  {/each}
  {#if !opened && !other && !busy}
    <div class="line info"><span><small>Нужен Tailscale на этом компьютере и на телефоне, в одном аккаунте (tailscale.com/download). Из терминала то же самое делает <code>unicore remote</code>.</small></span></div>
  {/if}
{/if}

{#if view}
  <h4>Подключённые устройства</h4>
  {#each view.devices as device (device.id)}
    <div class="line"><span>{device.name}<small>было на связи {new Date(device.seen * 1000).toLocaleString('ru', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })}</small></span>
      <button class="open" onclick={() => revoke(device.id)}>Отозвать</button></div>
  {:else}
    <div class="line info"><span>Пока ни одного.</span></div>
  {/each}
{/if}

<style>
  h4 { margin: 18px 0 2px; font-size: 0.82em; color: var(--dim); font-weight: 600; }
  .line { display: flex; align-items: center; gap: 12px; padding: 9px 0; border-bottom: 1px solid var(--border); }
  .line > span:first-child { flex: 1; }
  small { display: block; color: var(--dim); font-size: 0.82em; margin-top: 2px; line-height: 1.4; }
  .info span { color: var(--text-2); }
  .open { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.88em; padding: 5px 12px; border-radius: 8px; cursor: pointer; white-space: nowrap; }
  .code { font-family: var(--mono); font-size: 1.15em; letter-spacing: 0.08em; white-space: nowrap; }
  .code.big { display: block; font-size: 1.7em; color: var(--accent); margin-top: 2px; }
  .open-card { margin: 12px 0 4px; padding: 12px 14px; border: 1px solid var(--accent-line); border-radius: 12px; background: var(--bg-deep); }
  .what { font-weight: 600; margin-bottom: 8px; }
  .what small { display: inline; font-weight: 400; }
  .pair { display: flex; gap: 20px; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; }
  .address { display: block; border: 0; background: transparent; color: var(--text); font: inherit; font-family: var(--mono); font-size: 1em; padding: 2px 0; cursor: pointer; text-align: left; word-break: break-all; }
  .address:hover { color: var(--accent); }
  .problem { margin: 8px 0; padding: 10px 12px; border-radius: 10px; background: var(--bg-deep); border: 1px solid var(--border-strong); color: var(--text-2); font-family: var(--mono); font-size: 0.82em; white-space: pre-wrap; }
  code { font-family: var(--mono); font-size: 0.95em; }
</style>
