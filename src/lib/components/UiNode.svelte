<script lang="ts">
  // One piece of a [unicore] window (web_tui.serialize): text, list, check list, field, button, group.
  import { app } from '../store.svelte'
  import Self from './UiNode.svelte'

  let { node }: { node: any } = $props()
  let timer: number | undefined

  function typed(event: Event, submit = false) {
    const value = (event.target as HTMLInputElement | HTMLTextAreaElement).value
    window.clearTimeout(timer)
    if (submit) app.ui('text', node.id, { text: value, submit: true })
    else timer = window.setTimeout(() => app.ui('text', node.id, { text: value }), 250)
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Enter' && (!node.multiline || event.ctrlKey || event.metaKey)) {
      event.preventDefault()
      typed(event, true)
    }
  }

  // The terminal's windows are drawn for a fixed-width font; plain sentences (a question, an explanation, a list of
  // choices) read better in the window's own font. Text with frames, columns or pictures of characters stays mono.
  const DRAWN = /[│┃├┤└┘┌┐─━╭╮╯╰▏▕█▓▒░◆◇■□▸▾⎿⏺]|\S {2,}\S|^ {2,}/m
  const plain = (text: string) => !DRAWN.test(text)
  const textOf = (parts: any[]) => (parts || []).map((part) => part.t).join('')

  function toggle(key: string) {
    const chosen = new Set<string>(node.chosen)
    if (chosen.has(key)) chosen.delete(key)
    else chosen.add(key)
    node.chosen = [...chosen]
    app.ui('checks', node.id, { values: node.chosen })
  }
</script>

{#if node.type === 'text'}
  <div class="text" class:prose={plain(textOf(node.parts))}>{#each node.parts as part, i (i)}{#if part.click}<span class="clickable {part.s || ''}" role="button" tabindex="-1" onclick={() => app.ui('click', part.click)} onkeydown={() => {}}>{part.t}</span>{:else}<span class={part.s || ''}>{part.t}</span>{/if}{/each}</div>
{:else if node.type === 'pre'}
  <pre class="pre">{node.text}</pre>
{:else if node.type === 'input'}
  {#if node.multiline}
    <textarea class="field" rows="4" value={node.text} oninput={(e) => typed(e)} onkeydown={keydown}></textarea>
  {:else}
    <input class="field" type={node.password ? "password" : "text"} placeholder={node.placeholder || ""} value={node.text} oninput={(e) => typed(e)} onkeydown={keydown} />
  {/if}
{:else if node.type === 'list'}
  <div class="list" role="listbox">
    {#each node.values as value (value.key)}
      <button class="item" class:prose={plain(textOf(value.label))} class:on={node.chosen === value.key} class:cursor={node.cursor === value.key}
        onclick={() => { node.chosen = value.key; app.ui('choose', node.id, { value: value.key }) }}
        ondblclick={() => app.ui('open', node.id, { value: value.key })}>
        <span class="dot"></span>
        <span class="label">{#each value.label as part, i (i)}<span class={part.s || ''}>{part.t}</span>{/each}</span>
      </button>
    {/each}
  </div>
{:else if node.type === 'checks'}
  <div class="list">
    {#each node.values as value (value.key)}
      <label class="item check" class:prose={plain(textOf(value.label))}>
        <input type="checkbox" checked={node.chosen.includes(value.key)} onchange={() => toggle(value.key)} />
        <span class="label">{#each value.label as part, i (i)}<span class={part.s || ''}>{part.t}</span>{/each}</span>
      </label>
    {/each}
  </div>
{:else if node.type === 'button'}
  <button class="btn" onclick={() => app.ui('press', node.id)}>{node.text}</button>
{:else if node.type === 'frame'}
  <fieldset class="frame"><legend>{node.title}</legend><Self node={node.body} /></fieldset>
{:else if node.type === 'col'}
  <div class="col">{#each node.items as item, i (i)}<Self node={item} />{/each}</div>
{:else if node.type === 'row'}
  <div class="row">{#each node.items as item, i (i)}<Self node={item} />{/each}</div>
{:else if node.type === 'dialog'}
  <div class="col">{#if node.title}<div class="subtitle">{node.title}</div>{/if}<Self node={node.body} />{#if node.buttons?.length}<div class="row">{#each node.buttons as b (b.id)}<Self node={b} />{/each}</div>{/if}</div>
{/if}

<style>
  .text.prose, .item.prose { font-family: var(--sans); font-size: 0.94em; }
  .text.prose { line-height: 1.5; }
  .field { font-family: var(--sans) !important; }
  .text { white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 0.88em; line-height: 1.55; color: var(--text); }
  .pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-family: var(--mono); font-size: 0.86em; line-height: 1.5; background: var(--bg-deep); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; max-height: 52vh; overflow: auto; color: var(--text); }
  .dim { color: var(--dim); }
  .accent { color: var(--accent); }
  .bad { color: var(--red); }
  .ok { color: var(--green); }
  .strong { font-weight: 700; }
  .em { font-style: italic; }
  .u { text-decoration: underline; }
  .clickable { cursor: pointer; border-radius: 4px; }
  .clickable:hover { background: var(--accent-soft); }
  .field { width: 100%; border: 1px solid var(--border-strong); background: var(--bg-deep); color: var(--text); font: inherit; font-family: var(--mono); font-size: 0.9em; padding: 8px 10px; border-radius: 8px; outline: 0; resize: vertical; }
  .field:focus { border-color: var(--accent-line); }
  .list { display: flex; flex-direction: column; gap: 1px; max-height: 46vh; overflow: auto; border: 1px solid var(--border); border-radius: 9px; padding: 4px; background: var(--bg-deep); }
  .item { display: flex; align-items: flex-start; gap: 9px; border: 0; background: transparent; color: var(--text-2); font: inherit; font-family: var(--mono); font-size: 0.86em; text-align: left; padding: 6px 9px; border-radius: 7px; cursor: pointer; white-space: pre-wrap; }
  .item:hover { background: var(--hover); color: var(--text); }
  .item.cursor { background: var(--hover); }
  .item.on { background: var(--accent-soft); color: var(--text); }
  .dot { width: 8px; height: 8px; border-radius: 50%; border: 1.5px solid var(--dim); margin-top: 0.45em; flex: none; }
  .item.on .dot { background: var(--accent); border-color: var(--accent); }
  .check input { accent-color: var(--accent); margin-top: 0.25em; }
  .label { flex: 1; min-width: 0; }
  .btn { border: 1px solid var(--border-strong); background: var(--surface-2); color: var(--text); font: inherit; font-size: 0.9em; padding: 6px 13px; border-radius: 8px; cursor: pointer; }
  .btn:hover { border-color: var(--accent-line); background: var(--accent-soft); }
  /* a row of a window's buttons: the first is its main action (Разрешить, Далее, Включить…) */
  .row > :global(.btn:first-child) { background: var(--accent); border-color: transparent; color: var(--on-accent); font-weight: 600; }
  .row > :global(.btn:first-child:hover) { filter: brightness(1.06); background: var(--accent); }
  .frame { border: 1px solid var(--border); border-radius: 9px; padding: 8px 10px; margin: 0; }
  legend { color: var(--dim); font-size: 0.82em; padding: 0 6px; }
  .col { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: flex-start; }
  .subtitle { font-weight: 600; }
</style>
