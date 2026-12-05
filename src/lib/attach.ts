// Attachments of the message being written (5.12): files and folders picked, pasted or dragged in, uploaded to the
// project's attachments/ on the computer of this window; «Скачать» for a project file.
import { fileUrl, deskApp, post, upload, type Attachment } from './api'

export type Pending = {
  key: number; name: string; size: number; image: boolean; preview: string
  status: 'uploading' | 'ready' | 'error'; error?: string; att?: Attachment
}

const IMAGE = /\.(png|jpe?g|webp|gif)$/i
export const isImage = (name: string) => IMAGE.test(name)

/** Files with their relative names, from a drop (folders walked), a paste or a file picker. */
export type Picked = { file: File; name: string }

export async function fromDataTransfer(data: DataTransfer): Promise<Picked[]> {
  const entries: any[] = []
  for (const item of Array.from(data.items || [])) {
    if (item.kind !== 'file') continue
    const entry = (item as any).webkitGetAsEntry?.()
    if (entry) entries.push(entry)
    else {
      const file = item.getAsFile()
      if (file) entries.push({ isFile: true, plain: file })
    }
  }
  if (!entries.length) return Array.from(data.files || []).map((file) => ({ file, name: pastedName(file) }))
  const out: Picked[] = []
  const walk = async (entry: any, prefix: string): Promise<void> => {
    if (out.length >= 400) return
    if (entry.plain) { out.push({ file: entry.plain, name: pastedName(entry.plain) }); return }
    if (entry.isFile) {
      const file: File = await new Promise((resolve, reject) => entry.file(resolve, reject))
      out.push({ file, name: prefix + file.name })
      return
    }
    if (entry.isDirectory) {
      if (/^(\.git|node_modules|\.venv|__pycache__|\.DS_Store)$/.test(entry.name)) return
      const reader = entry.createReader()
      for (;;) {
        const batch: any[] = await new Promise((resolve, reject) => reader.readEntries(resolve, reject))
        if (!batch.length) break
        for (const child of batch) await walk(child, prefix + entry.name + '/')
      }
    }
  }
  for (const entry of entries) await walk(entry, '')
  return out
}

/** A pasted screenshot has the name «image.png»: give it the time so two pastes do not collide. */
function pastedName(file: File): string {
  if (file.name && file.name !== 'image.png') return file.name
  const stamp = new Date().toTimeString().slice(0, 8).replace(/:/g, '-')
  return 'снимок ' + stamp + (file.type === 'image/jpeg' ? '.jpg' : '.png')
}

export function fromInput(input: HTMLInputElement): Picked[] {
  return Array.from(input.files || []).map((file) => ({ file, name: (file as any).webkitRelativePath || file.name }))
}

let counter = 0
export function pending(picked: Picked): Pending {
  const image = isImage(picked.name) || picked.file.type.startsWith('image/')
  return { key: ++counter, name: picked.name, size: picked.file.size, image, status: 'uploading',
           preview: image && picked.file.size < 20 * 1024 * 1024 ? URL.createObjectURL(picked.file) : '' }
}

export async function send(item: Pending, file: File, batch: string): Promise<void> {
  try {
    item.att = await upload(file, item.name, batch)
    item.image = item.att.image
    item.status = 'ready'
  } catch (error: any) {
    item.status = 'error'
    item.error = error?.message || 'не загрузилось'
  }
}

export function size(bytes: number): string {
  if (bytes < 1024) return bytes + ' Б'
  if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + ' КБ'
  return (bytes / 1024 / 1024).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0).replace('.', ',') + ' МБ'
}

/** «Скачать»: the desktop app asks where to save and the computer copies it there; a browser or the phone downloads. */
export async function download(path: string): Promise<string> {
  const name = path.split('/').pop() || 'file'
  if (deskApp) {
    const { save } = await import('@tauri-apps/plugin-dialog')
    const dest = await save({ defaultPath: name, title: 'Сохранить файл' })
    if (!dest) return ''
    const done = await post<{ path: string }>('/api/file/save', { path, dest })
    return done.path
  }
  const link = document.createElement('a')
  link.href = fileUrl(path)
  link.download = name
  link.rel = 'noopener'
  document.body.appendChild(link)
  link.click()
  link.remove()
  return name
}

/** The person's message: their words, the pictures and the files the window added (attachments.message_text). */
export type Parsed = { text: string; images: string[]; files: string[] }
const IMAGES_HEAD = 'Изображения (приложены к сообщению):'
const FILES_HEAD = 'Вложения (файлы в проекте, прочитай их своими инструментами):'

export function parseMessage(text: string): Parsed {
  const out: Parsed = { text, images: [], files: [] }
  const at = [text.indexOf('\n' + IMAGES_HEAD), text.indexOf('\n' + FILES_HEAD), text.startsWith(IMAGES_HEAD) ? 0 : -1, text.startsWith(FILES_HEAD) ? 0 : -1]
    .filter((index) => index >= 0)
  if (!at.length) return out
  const cut = Math.min(...at)
  out.text = text.slice(0, cut).trim()
  let into: string[] | null = null
  for (const line of text.slice(cut).split('\n')) {
    if (line.trim() === IMAGES_HEAD) into = out.images
    else if (line.trim() === FILES_HEAD) into = out.files
    else if (into && line.startsWith('- ') && !line.startsWith('- … ')) into.push(line.slice(2).trim())
  }
  return out
}
