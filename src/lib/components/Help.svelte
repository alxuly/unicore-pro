<script lang="ts">
  // What the window can do and how to reach it — opened with «?» in the top bar or Ctrl+/.
  import { app } from '../store.svelte'
  import Modal from './Modal.svelte'
  import Icon from './Icon.svelte'

  const mac = typeof navigator !== 'undefined' && /mac/i.test(navigator.platform)
  const mod = mac ? '⌘' : 'Ctrl'
  const keys: [string, string][] = [
    ['Enter', 'отправить (Shift+Enter — новая строка)'],
    ['Esc', 'остановить ответ · отклонить вопрос · закрыть окно'],
    ['Esc Esc', 'откат к любому вашему сообщению: код, разговор или оба'],
    ['Shift+Tab', 'права по кругу: Спрашивать → YOLO → YOLO+ → План'],
    ['↑', 'в пустом поле ввода — прошлое сообщение'],
    ['F4 · F7', 'модели · сводки о работе агента («Мысли»)'],
    [mod + ' K', 'найти что угодно: команды, сессии, проекты, темы'],
    [mod + ' N', 'новая сессия'],
    [mod + ' M', 'сменить модель'],
    [mod + ' ,', 'настройки и темы'],
    [mod + ' B', 'скрыть или показать боковую панель'],
    [mod + ' L', 'к полю ввода'],
    [mod + ' J', 'портрет и журнал самообучения'],
    [mod + ' /', 'это окно'],
  ]
  const ideas: [string, string, string][] = [
    ['shield', 'Права под полем ввода', '«Спрашивать» — агент спросит перед каждой правкой и командой. YOLO правит файлы сам, YOLO+ ещё и запускает команды. «План» только читает.'],
    ['layers', 'Один, Workflow или Pro', 'Для большой задачи включите Workflow: команда исполнителей работает параллельно. Pro решает сам, когда их звать.'],
    ['edit', 'Шаги и правки', 'Каждый шаг агента — карточка. Нажмите, чтобы увидеть команду, вывод и изменения в файле построчно.'],
    ['command', 'Все команды', 'Наберите «/» в поле ввода: /doctor, /backup, /btw, /undo, /rewind, /memory, /bench и остальные.'],
    ['brain', 'Агент учится', 'Он запоминает ваши правила, поправки и манеру речи между сессиями. Всё это — в «Обучение» внизу боковой панели (' + mod + '+J): портрет и журнал каждого изменения.'],
  ]
</script>

<Modal onclose={() => (app.modal = '')} width={760}>
  <div class="head">
    <h2>Как здесь всё устроено</h2>
    <button class="close" title="Закрыть (Esc)" onclick={() => (app.modal = '')}><Icon name="x" /></button>
  </div>
  <div class="body">
    <div class="ideas">
      {#each ideas as [icon, title, text] (title)}
        <div class="idea glass-tile">
          <span class="icon"><Icon name={icon} size={17} /></span>
          <div><b>{title}</b><p>{text}</p></div>
        </div>
      {/each}
    </div>
    <h3>Клавиши</h3>
    <div class="keys">
      {#each keys as [key, what] (key)}
        <div class="key"><kbd>{key}</kbd><span>{what}</span></div>
      {/each}
    </div>
  </div>
</Modal>

<style>
  .head { display: flex; align-items: center; padding: 16px 16px 8px 22px; }
  h2 { margin: 0; font-size: 1.15em; flex: 1; }
  h3 { margin: 18px 0 8px; font-size: 0.95em; color: var(--text-2); }
  .close { border: 0; background: transparent; color: var(--dim); width: 30px; height: 30px; border-radius: 99px; display: grid; place-items: center; cursor: pointer; }
  .close:hover { background: var(--hover); color: var(--text); }
  .body { padding: 6px 22px 22px; overflow-y: auto; }
  .ideas { display: grid; gap: 8px; }
  .idea { display: flex; gap: 12px; padding: 11px 14px; border: 1px solid var(--border); border-radius: 12px; background: var(--surface-2); }
  .idea p { margin: 2px 0 0; color: var(--text-2); font-size: 0.9em; line-height: 1.45; }
  .icon { color: var(--accent); margin-top: 2px; }
  .keys { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 18px; }
  .key { display: flex; align-items: baseline; gap: 10px; font-size: 0.9em; color: var(--text-2); }
  kbd { flex: none; min-width: 64px; text-align: center; font-family: var(--mono); font-size: 0.86em; padding: 2px 8px; border-radius: 7px; border: 1px solid var(--border-strong); color: var(--text); background: rgb(var(--surface-rgb, 40 40 40) / 0.6); }
</style>
