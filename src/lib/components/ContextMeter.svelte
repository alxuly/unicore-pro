<script lang="ts">
  // The context of the session in the top bar, as in the terminal's header: how full it is (a bar), where automatic
  // compaction starts (a mark on the bar), and the controls — window size (/window), the compaction threshold
  // (/autocompact) and «compact now» (/compact now).
  import { app } from '../store.svelte'

  let open = $state(false)
  let box = $state<HTMLDivElement | null>(null)

  const context = $derived<any>(app.state?.context || {})
  const percent = $derived(context.percent ?? (context.tokens && context.window ? Math.round((context.tokens / context.window) * 100) : null))
  const threshold = $derived(typeof context.threshold === 'number' && context.threshold > 0 && context.threshold < 100 ? context.threshold : null)
  const level = $derived(percent == null ? 'ok' : percent >= (threshold ?? 95) ? 'hot' : percent >= (threshold ?? 95) - 15 ? 'warm' : 'ok')
  const k = (n?: number | null) => (n == null ? '?' : n >= 1_000_000 ? (n / 1_048_576).toFixed(n % 1_048_576 ? 1 : 0) + 'M' : n >= 1000 ? Math.round(n / 1024) + 'k' : String(n))

  function run(command: string) {
    app.send(command)
    open = false
  }
  function outside(event: MouseEvent) {
    if (open && box && !box.contains(event.target as Node)) open = false
  }
  const SIZES: [string, string][] = [['128k', '128K'], ['256k', '256K'], ['512k', '512K'], ['1m', '1M'], ['auto', 'как у модели']]
  const LIMITS: [string, string][] = [['70%', '70%'], ['80%', '80%'], ['90%', '90%'], ['off', 'выкл']]
</script>

<svelte:window onmousedown={outside} onkeydown={(e) => e.key === 'Escape' && open && ((open = false), e.stopPropagation())} />

{#if context.window}
  <div class="ctx" bind:this={box}>
    <button class="meter {level}" onclick={() => (open = !open)}
      title="Контекст: {context.tokens ?? '?'} из {context.window} токенов{threshold ? ' · автосжатие с ' + threshold + '%' : ' · автосжатие выключено'}">
      <span class="bar">
        <span class="fill" style="width: {Math.min(100, percent ?? 0)}%"></span>
        {#if threshold}<span class="mark" style="left: {threshold}%"></span>{/if}
      </span>
      <span class="num">{k(context.tokens)}/{k(context.window)}</span>
      <span class="pct">{percent ?? 0}%</span>
    </button>
    {#if open}
      <div class="pop glass thick">
        <div class="big">
          <span class="bar wide"><span class="fill {level}" style="width: {Math.min(100, percent ?? 0)}%"></span>
            {#if threshold}<span class="mark" style="left: {threshold}%"><span class="tip">автосжатие {threshold}%</span></span>{/if}</span>
          <div class="nums">{(context.tokens ?? 0).toLocaleString('ru-RU')} из {context.window.toLocaleString('ru-RU')} токенов · {percent ?? 0}%</div>
        </div>
        <button class="act" disabled={!context.tokens} onclick={() => run('/compact now')}>Сжать историю сейчас</button>
        <div class="label">Окно контекста</div>
        <div class="seg">
          {#each SIZES as [arg, title]}<button onclick={() => run('/window ' + arg)}>{title}</button>{/each}
        </div>
        <div class="label">Автосжатие начинается с</div>
        <div class="seg">
          {#each LIMITS as [arg, title]}<button class:on={arg === 'off' ? !threshold : threshold === parseInt(arg)} onclick={() => run('/autocompact ' + arg)}>{title}</button>{/each}
        </div>
        <div class="hint">Сжатие заменяет старую часть разговора кратким пересказом — модель помнит суть, окно освобождается.</div>
      </div>
    {/if}
  </div>
{/if}

<style>
  .ctx { position: relative; -webkit-app-region: no-drag; }
  .meter { display: flex; align-items: center; gap: 7px; border: 1px solid var(--border); background: transparent; color: var(--text-2); font: inherit;
    font-size: 0.78em; padding: 4px 10px; border-radius: 99px; cursor: pointer; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .meter:hover { border-color: var(--accent-line); color: var(--text); }
  .bar { position: relative; width: 64px; height: 6px; border-radius: 99px; background: var(--surface-2); overflow: visible; display: block; }
  .bar.wide { width: 100%; height: 8px; }
  .fill { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 99px; background: var(--accent); transition: width 0.3s; }
  .warm .fill, .fill.warm { background: var(--amber); }
  .hot .fill, .fill.hot { background: var(--red); }
  .mark { position: absolute; top: -3px; bottom: -3px; width: 2px; margin-left: -1px; background: var(--text); opacity: 0.75; border-radius: 1px; }
  .tip { position: absolute; top: 12px; left: 50%; transform: translateX(-50%); font-size: 0.72em; color: var(--dim); white-space: nowrap; }
  .num { color: var(--text-2); }
  @media (max-width: 980px) { .num { display: none; } .bar { width: 44px; } }
  .pct { color: var(--dim); }
  .hot .pct { color: var(--red); }
  .pop { position: absolute; right: 0; top: calc(100% + 8px); width: 300px; z-index: 20; background: var(--surface); border: 1px solid var(--border-strong);
    border-radius: 14px; box-shadow: var(--shadow); padding: 12px; display: flex; flex-direction: column; gap: 8px; }
  .big { padding-bottom: 14px; }
  .nums { font-size: 0.8em; color: var(--text-2); margin-top: 18px; font-variant-numeric: tabular-nums; }
  .act { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.86em; padding: 6px 10px; border-radius: 9px; cursor: pointer; }
  .act:hover:not(:disabled) { border-color: var(--accent-line); }
  .act:disabled { opacity: 0.5; cursor: default; }
  .label { font-size: 0.76em; color: var(--dim); margin-top: 2px; }
  .seg { display: flex; flex-wrap: wrap; gap: 4px; }
  .seg button { border: 1px solid var(--border); background: transparent; color: var(--text-2); font: inherit; font-size: 0.8em; padding: 3px 9px; border-radius: 8px; cursor: pointer; }
  .seg button:hover { color: var(--text); border-color: var(--accent-line); }
  .seg button.on { background: var(--accent-soft); color: var(--text); border-color: var(--accent-line); }
  .hint { font-size: 0.76em; color: var(--dim); line-height: 1.4; }
  :global([data-look='glass']) .ctx .meter { background: rgb(var(--surface-rgb) / 0.5); border-color: var(--rim-side); }
  :global([data-look='glass']) .ctx .pop { border-radius: 20px; }
  :global([data-look='glass']) .ctx .seg button, :global([data-look='glass']) .ctx .act { border-radius: 99px; }
</style>
