// Model text → safe HTML: marked for Markdown, highlight.js for code, DOMPurify so that nothing a model writes
// can run in the window (the window can talk to the app).
import { Marked } from 'marked'
import DOMPurify from 'dompurify'
import hljs from 'highlight.js/lib/common'

const escape = (text: string) =>
  text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')

const marked = new Marked({
  gfm: true,
  breaks: false,
  renderer: {
    code({ text, lang }) {
      const language = (lang || '').trim().split(/\s+/)[0].toLowerCase()
      let body: string
      try {
        body = language && hljs.getLanguage(language) ? hljs.highlight(text, { language, ignoreIllegals: true }).value
          : text.length < 20000 ? hljs.highlightAuto(text).value : escape(text)
      } catch {
        body = escape(text)
      }
      return `<div class="code"><div class="code-head"><span>${escape(language || 'code')}</span><button class="copy" data-copy>Копировать</button></div><pre><code class="hljs">${body}</code></pre></div>`
    },
    link({ href, title, tokens }) {
      const text = this.parser.parseInline(tokens)
      return `<a href="${escape(href)}" ${title ? `title="${escape(title)}"` : ''} target="_blank" rel="noreferrer noopener">${text}</a>`
    },
  },
})

const cache = new Map<string, string>()

export function render(text: string, streaming = false): string {
  const hit = cache.get(text)
  if (hit !== undefined) return hit
  let source = text
  // An open code fence while the answer streams: close it so the rest is not shown as text.
  if (streaming && (source.match(/^```/gm) || []).length % 2 === 1) source += '\n```'
  const html = DOMPurify.sanitize(marked.parse(source, { async: false }) as string, {
    ADD_ATTR: ['target', 'data-copy'],
    FORBID_TAGS: ['style', 'iframe', 'form', 'input', 'script', 'object', 'embed'],
  })
  if (!streaming) {
    cache.set(text, html)
    if (cache.size > 400) cache.delete(cache.keys().next().value as string)
  }
  return html
}

export function highlight(code: string, language?: string): string {
  try {
    if (language && hljs.getLanguage(language)) return hljs.highlight(code, { language, ignoreIllegals: true }).value
  } catch {
    /* plain */
  }
  return escape(code)
}

export function languageOf(path: string): string | undefined {
  const ext = (path.split('.').pop() || '').toLowerCase()
  const map: Record<string, string> = {
    py: 'python', js: 'javascript', mjs: 'javascript', cjs: 'javascript', ts: 'typescript', tsx: 'typescript', jsx: 'javascript',
    rs: 'rust', go: 'go', java: 'java', kt: 'kotlin', c: 'c', h: 'c', cpp: 'cpp', cc: 'cpp', hpp: 'cpp', cs: 'csharp',
    rb: 'ruby', php: 'php', swift: 'swift', sh: 'bash', bash: 'bash', zsh: 'bash', ps1: 'powershell', json: 'json',
    yml: 'yaml', yaml: 'yaml', toml: 'ini', ini: 'ini', md: 'markdown', html: 'xml', xml: 'xml', svelte: 'xml', vue: 'xml',
    css: 'css', scss: 'scss', sql: 'sql', lua: 'lua', r: 'r', dart: 'dart', dockerfile: 'dockerfile', makefile: 'makefile',
  }
  return map[ext]
}

export { escape }
