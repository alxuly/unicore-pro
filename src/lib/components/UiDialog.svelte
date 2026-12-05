<script lang="ts">
  // The open window of [unicore] (/settings, /doctor, /backup, /btw, Workflow, the model state…) as a native dialog.
  import { app } from '../store.svelte'
  import UiNode from './UiNode.svelte'
  import Icon from './Icon.svelte'

  const tree = $derived(app.dialog)
  const isDialog = $derived(tree?.type === 'dialog')

  function key(event: KeyboardEvent) {
    if (event.key === 'Escape' && !app.modal) {
      event.preventDefault()
      event.stopPropagation()
      app.ui('close', '')
    }
  }
</script>

<svelte:window onkeydown={key} />
{#if tree}
  <div class="veil" role="presentation" onmousedown={(e) => e.target === e.currentTarget && app.ui('close', '')}>
    <div class="card glass thick" role="dialog" aria-modal="true">
      <div class="head">
        <span class="title">{isDialog ? tree.title || '[unicore]' : '[unicore]'}</span>
        <button class="close" title="Закрыть (Esc)" onclick={() => app.ui('close', '')}><Icon name="x" /></button>
      </div>
      <div class="body"><UiNode node={isDialog ? tree.body : tree} /></div>
      {#if isDialog && tree.buttons?.length}
        <div class="foot">
          {#each tree.buttons as button, i (button.id)}
            <button class:primary={i === 0} onclick={() => app.ui('press', button.id)}>{button.text}</button>
          {/each}
        </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .veil { position: fixed; inset: 0; background: rgb(0 0 0 / 0.42); display: flex; align-items: center; justify-content: center; z-index: 45; backdrop-filter: blur(2px); animation: fade 0.12s ease-out; }
  :global([data-look='glass']) .veil { background: rgb(0 0 0 / 0.22); backdrop-filter: none; }
  :global([data-look='glass']) .card { border-radius: 24px; }
  :global([data-look='glass']) .foot { background: rgb(var(--deep-rgb) / 0.35); border-top-color: var(--rim-side); }
  :global([data-look='glass']) .foot button { border-radius: 99px; }
  .card { width: min(980px, calc(100vw - 32px)); max-height: calc(100vh - 48px); display: flex; flex-direction: column; background: var(--surface); border: 1px solid var(--border-strong); border-radius: 14px; box-shadow: var(--shadow); overflow: hidden; animation: rise 0.14s ease-out; }
  .head { display: flex; align-items: center; gap: 10px; padding: 12px 12px 10px 18px; border-bottom: 1px solid var(--border); }
  .title { font-weight: 600; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .close { border: 0; background: transparent; color: var(--dim); width: 30px; height: 30px; border-radius: 8px; display: grid; place-items: center; cursor: pointer; }
  .close:hover { background: var(--hover); color: var(--text); }
  .body { padding: 14px 18px; overflow: auto; flex: 1; min-height: 0; }
  .foot { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; padding: 10px 14px; border-top: 1px solid var(--border); background: var(--bg-deep); }
  .foot button { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.9em; padding: 7px 14px; border-radius: 9px; cursor: pointer; }
  .foot button:hover { border-color: var(--accent-line); }
  .foot button.primary { background: var(--accent); color: var(--on-accent); border-color: transparent; font-weight: 600; }
  @keyframes fade { from { opacity: 0; } }
  @keyframes rise { from { transform: translateY(6px) scale(0.99); opacity: 0; } }
</style>
