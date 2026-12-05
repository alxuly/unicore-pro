<script lang="ts">
  import type { Snippet } from 'svelte'
  let { onclose, width = 640, children, top = false }: { onclose: () => void; width?: number; children: Snippet; top?: boolean } = $props()
  function key(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.stopPropagation()
      onclose()
    }
  }
</script>

<svelte:window onkeydown={key} />
<div class="veil" class:top role="presentation" onmousedown={(e) => e.target === e.currentTarget && onclose()}>
  <div class="card glass thick" style="width: min({width}px, calc(100vw - 32px))" role="dialog" aria-modal="true">
    {@render children()}
    <!-- a phone has no Esc and no veil to tap: every sheet closes with this -->
    <button class="sheet-close" aria-label="Закрыть" onclick={onclose}>Закрыть</button>
  </div>
</div>

<style>
  .veil { position: fixed; inset: 0; background: rgb(0 0 0 / 0.42); display: flex; align-items: center; justify-content: center; z-index: 50; animation: fade 0.12s ease-out; backdrop-filter: blur(2px); }
  .veil.top { align-items: flex-start; padding-top: 12vh; }
  .veil.top .card { max-height: min(720px, calc(88vh - 24px)); }
  :global([data-look='glass']) .veil { background: rgb(0 0 0 / 0.22); backdrop-filter: none; }
  :global([data-look='glass']) .card { border-radius: 24px; }
  .card { max-height: min(720px, calc(100vh - 48px)); display: flex; flex-direction: column; background: var(--surface); border: 1px solid var(--border-strong); border-radius: 14px; box-shadow: var(--shadow); overflow: hidden; animation: rise 0.14s ease-out; }
  /* A phone: every window is a sheet over the whole screen, clear of the notch and the home bar */
  :global([data-phone='yes']) .veil, :global([data-phone='yes']) .veil.top { align-items: stretch; justify-content: stretch; padding: 0; }
  :global([data-phone='yes']) .card, :global([data-phone='yes']) .veil.top .card { width: 100vw !important; max-width: 100vw !important; max-height: none; height: 100dvh; border-radius: 0; border: 0;
    padding-top: env(safe-area-inset-top); padding-bottom: env(safe-area-inset-bottom); }
  .sheet-close { display: none; }
  :global([data-phone='yes']) .sheet-close { display: block; flex: none; margin: 8px 12px calc(8px + env(safe-area-inset-bottom) * 0); padding: 12px; border: 1px solid var(--border-strong); border-radius: 14px;
    background: var(--surface-2); color: var(--text); font: inherit; font-weight: 600; }
  @keyframes fade { from { opacity: 0; } }
  @keyframes rise { from { transform: translateY(6px) scale(0.99); opacity: 0; } }
</style>
