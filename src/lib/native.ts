// What only the app (Tauri) can do: choose a folder, start and watch the backend.
import { deskApp } from './api'

/** A folder chosen in the system dialog; undefined — cancelled; null — no dialog here (browser). */
export async function pickFolder(): Promise<string | null | undefined> {
  if (!deskApp) return null
  const { open } = await import('@tauri-apps/plugin-dialog')
  const chosen = await open({ directory: true, multiple: false, title: 'Папка проекта' })
  return typeof chosen === 'string' ? chosen : undefined
}

export type BackendInfo = {
  phase: 'idle' | 'setup' | 'starting' | 'ready' | 'error'
  port?: number
  token?: string
  message?: string
  log?: string
}

export async function backendInfo(): Promise<BackendInfo> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<BackendInfo>('backend_info')
}

export async function startBackend(project: string): Promise<BackendInfo> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<BackendInfo>('start_backend', { project })
}

export async function onBackend(handler: (info: BackendInfo) => void): Promise<() => void> {
  const { listen } = await import('@tauri-apps/api/event')
  return listen<BackendInfo>('backend', (event) => handler(event.payload))
}

export type UpdateStatus = {
  configured: boolean
  app_current: string
  app_latest?: string | null
  app_notes?: string | null
  app_newer: boolean
  app_installable: boolean
  core_current?: string | null
  core_latest?: string | null
  core_notes?: string | null
  core_newer: boolean
  core_pending?: string | null
  error?: string | null
}

/** The update channel (src-tauri/src/updates.rs); null in a browser. */
export async function checkUpdates(core?: string): Promise<UpdateStatus | null> {
  if (!deskApp) return null
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<UpdateStatus>('updates_check', { core: core || null })
}

export async function fetchCore(): Promise<string> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<string>('updates_fetch_core')
}

export async function installApp(): Promise<boolean> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<boolean>('updates_install_app')
}

export async function restartBackend(project: string): Promise<BackendInfo> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<BackendInfo>('restart_backend', { project })
}
