<script lang="ts">
  import { app } from '../store.svelte'
  import Modal from './Modal.svelte'
  let path = $state('')
  function open() {
    if (!path.trim()) return
    app.modal = ''
    app.openProject(path.trim())
  }
</script>

<Modal onclose={() => (app.modal = '')} width={560} top>
  <div class="form">
    <h3>Папка проекта</h3>
    <p>Полный путь к папке. Если её нет, а родительская есть — [unicore] создаст её.</p>
    <!-- svelte-ignore a11y_autofocus -->
    <input bind:value={path} placeholder="/Users/you/projects/app" autofocus onkeydown={(e) => e.key === 'Enter' && open()} />
    <div class="actions">
      <button onclick={() => (app.modal = '')}>Отмена</button>
      <button class="primary" disabled={!path.trim()} onclick={open}>Открыть</button>
    </div>
  </div>
</Modal>

<style>
  .form { padding: 18px 20px; display: flex; flex-direction: column; gap: 10px; }
  h3 { margin: 0; font-size: 1.05em; }
  p { margin: 0; color: var(--dim); font-size: 0.88em; }
  input { border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); font: inherit; font-family: var(--mono); padding: 9px 12px; border-radius: 9px; outline: 0; }
  input:focus { border-color: var(--accent-line); }
  .actions { display: flex; justify-content: flex-end; gap: 8px; }
  .actions button { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; padding: 7px 14px; border-radius: 9px; cursor: pointer; }
  .actions .primary { background: var(--accent); color: var(--on-accent); border-color: transparent; font-weight: 600; }
  .actions button:disabled { opacity: 0.5; }
</style>
