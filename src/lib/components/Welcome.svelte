<script lang="ts">
  import { EDITION, flavorName } from '../edition'
  // Before the backend runs: the first folder to work in, and the first-run setup of the [unicore] runtime.
  import type { BackendInfo } from '../native'
  import Icon from './Icon.svelte'

  let { info, recent, onopen, onpick }: { info: BackendInfo; recent: string[]; onopen: (path: string) => void; onpick: () => void } = $props()
  const name = (path: string) => path.split(/[\\/]/).filter(Boolean).pop() || path
  let showLog = $state(false)
</script>

<div class="welcome">
  <div class="card glass">
    <div class="logo">[unicore]<span>{EDITION.mark}</span></div>
    {#if info.phase === 'setup' || info.phase === 'starting'}
      <div class="progress"><span class="spin"></span>{info.message || (info.phase === 'setup' ? 'Готовлю [unicore]…' : 'Запускаю [unicore]…')}</div>
      {#if info.phase === 'setup'}<p class="hint">Первый запуск: ставлю среду Python для [unicore]. Это одна-две минуты, дальше — мгновенно.</p>{/if}
    {:else}
      {#if info.phase === 'error'}
        <div class="error">
          <b>[unicore] не запустился.</b>
          <div>{info.message}</div>
          {#if info.log}<button class="link" onclick={() => (showLog = !showLog)}>{showLog ? 'Скрыть журнал' : 'Показать журнал'}</button>{/if}
          {#if showLog}<pre>{info.log}</pre>{/if}
        </div>
      {/if}
      <p class="lead">Откройте папку проекта — [unicore] будет читать и править файлы в ней, спрашивая перед изменениями.</p>
      <button class="primary" onclick={onpick}><Icon name="folder-plus" /> Открыть папку проекта</button>
      {#if recent.length}
        <div class="recent">
          <div class="label">Недавние папки</div>
          {#each recent as path (path)}
            <button onclick={() => onopen(path)} title={path}><Icon name="folder" size={15} /><span class="n">{name(path)}</span><span class="p">{path}</span></button>
          {/each}
        </div>
      {/if}
    {/if}
  </div>
</div>

<style>
  .welcome { height: 100%; display: grid; place-items: center; padding: 24px; -webkit-app-region: drag; }
  .card { width: min(520px, 100%); display: flex; flex-direction: column; align-items: center; gap: 14px; padding: 32px 28px 26px; border-radius: 18px; -webkit-app-region: no-drag; }
  :global([data-look='glass']) .card { padding: 34px 30px 26px; border-radius: 28px; }
  :global([data-look='glass']) .primary { border-radius: 99px; padding: 11px 22px; box-shadow: inset 0 1px 0 rgb(255 255 255 / 0.35), 0 6px 20px rgb(var(--accent-rgb) / 0.4); }
  :global([data-look='glass']) .recent button { border-radius: 12px; }
  .lead { text-align: center; text-wrap: balance; }
  .logo { font-family: var(--mono); font-size: 2.4em; font-weight: 700; color: var(--accent); margin-bottom: 10px; }
  .logo span { font-family: var(--sans); font-size: 0.38em; vertical-align: super; margin-left: 6px; padding: 2px 8px; border-radius: 99px; background: var(--accent-soft); text-transform: uppercase; letter-spacing: 0.05em; }
  .lead { margin: 4px 0; color: var(--text-2); }
  .primary { display: flex; align-items: center; gap: 8px; border: 0; background: var(--accent); color: var(--on-accent); font: inherit; font-weight: 600; padding: 10px 18px; border-radius: 11px; cursor: pointer; }
  .primary:hover { filter: brightness(1.08); }
  .recent { width: 100%; margin-top: 14px; display: flex; flex-direction: column; gap: 2px; }
  .label { font-size: 0.82em; font-weight: 600; color: var(--dim); padding: 0 10px 4px; }
  .recent button { display: flex; align-items: center; gap: 9px; border: 0; background: transparent; color: var(--text); font: inherit; padding: 8px 10px; border-radius: 8px; cursor: pointer; text-align: left; }
  .recent button:hover { background: var(--hover); }
  .n { flex: none; }
  .p { color: var(--dim); font-size: 0.82em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; flex: 1; text-align: right; }
  .progress { display: flex; align-items: center; gap: 10px; color: var(--text-2); }
  .spin { width: 16px; height: 16px; border: 2px solid var(--accent-soft); border-top-color: var(--accent); border-radius: 50%; animation: spin 0.7s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .hint { color: var(--dim); font-size: 0.88em; text-align: center; margin: 0; }
  .error { width: 100%; background: var(--red-soft); color: var(--text); border-radius: 10px; padding: 12px 14px; display: flex; flex-direction: column; gap: 6px; font-size: 0.9em; }
  .error b { color: var(--red); }
  .link { align-self: flex-start; border: 0; background: transparent; color: var(--accent); padding: 0; font: inherit; cursor: pointer; }
  pre { max-height: 220px; overflow: auto; background: var(--bg-deep); padding: 8px; border-radius: 6px; font-size: 0.8em; white-space: pre-wrap; margin: 0; }
</style>
