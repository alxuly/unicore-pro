<script lang="ts">
  import type { Diff } from '../store.svelte'
  import { highlight, languageOf } from '../markdown'

  let { diff, max = 400 }: { diff: Diff; max?: number } = $props()
  let all = $state(false)

  type Row = { kind: 'hunk' | 'add' | 'del' | 'ctx'; old?: number; new?: number; html: string; text: string }

  const rows = $derived.by(() => {
    const language = languageOf(diff.path)
    const out: Row[] = []
    let oldLine = 0
    let newLine = 0
    for (const line of (diff.text || '').split('\n')) {
      if (line.startsWith('@@')) {
        const match = /@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(line)
        if (match) {
          oldLine = Number(match[1])
          newLine = Number(match[2])
        }
        const context = line.replace(/^@@[^@]*@@\s?/, '')
        out.push({ kind: 'hunk', html: '', text: context })
        continue
      }
      const body = line.slice(1)
      const html = highlight(body, language)
      if (line.startsWith('+')) out.push({ kind: 'add', new: newLine++, html, text: body })
      else if (line.startsWith('-')) out.push({ kind: 'del', old: oldLine++, html, text: body })
      else if (line.startsWith('\\')) continue
      else out.push({ kind: 'ctx', old: oldLine++, new: newLine++, html, text: body })
    }
    return out
  })
  const shown = $derived(all ? rows : rows.slice(0, max))
</script>

<div class="diff">
  <div class="head">
    <span class="path">{diff.path}</span>
    {#if diff.new_file}<span class="tag">новый файл</span>{/if}
    <span class="stat"><span class="plus">+{diff.added}</span> <span class="minus">−{diff.removed}</span></span>
  </div>
  <div class="body">
    <table>
      <tbody>
        {#each shown as row, index (index)}
          {#if row.kind === 'hunk'}
            <tr class="hunk"><td class="num" colspan="2">⋯</td><td class="code">{row.text}</td></tr>
          {:else}
            <tr class={row.kind}>
              <td class="num">{row.old ?? ''}</td>
              <td class="num">{row.new ?? ''}</td>
              <td class="code"><span class="sign">{row.kind === 'add' ? '+' : row.kind === 'del' ? '−' : ' '}</span>{@html row.html || ' '}</td>
            </tr>
          {/if}
        {/each}
      </tbody>
    </table>
    {#if rows.length > max && !all}
      <button class="more" onclick={() => (all = true)}>Показать ещё {rows.length - max} строк</button>
    {/if}
    {#if !rows.length}<div class="empty">Содержимое не меняется.</div>{/if}
  </div>
</div>

<style>
  .diff { border: 1px solid var(--border); border-radius: 10px; overflow: hidden; background: var(--bg-deep); font-family: var(--mono); font-size: 0.86em; }
  .head { display: flex; align-items: center; gap: 8px; padding: 6px 10px; background: var(--surface-2); border-bottom: 1px solid var(--border); font-family: var(--sans); font-size: 0.92em; }
  .path { font-family: var(--mono); color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; direction: rtl; text-align: left; }
  .tag { font-size: 0.85em; padding: 1px 7px; border-radius: 99px; background: var(--green-soft); color: var(--green); }
  .stat { margin-left: auto; font-family: var(--mono); white-space: nowrap; }
  .plus { color: var(--green); }
  .minus { color: var(--red); }
  .body { max-height: 520px; overflow: auto; }
  table { border-collapse: collapse; width: 100%; }
  td { padding: 0 8px; line-height: 1.55; vertical-align: top; }
  .num { width: 1%; min-width: 3ch; text-align: right; color: var(--dim); user-select: none; opacity: 0.7; white-space: nowrap; }
  .code { white-space: pre; color: var(--text); }
  .sign { display: inline-block; width: 1.4ch; color: var(--dim); user-select: none; }
  .add { background: var(--green-soft); }
  .add .sign { color: var(--green); }
  .del { background: var(--red-soft); }
  .del .sign { color: var(--red); }
  .hunk td { color: var(--dim); background: var(--surface); padding-top: 2px; padding-bottom: 2px; }
  .more { width: 100%; padding: 6px; border: 0; border-top: 1px solid var(--border); background: var(--surface); color: var(--accent); cursor: pointer; }
  .empty { padding: 10px; color: var(--dim); font-family: var(--sans); }
</style>
