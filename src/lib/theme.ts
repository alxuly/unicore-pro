// The [unicore] themes (terminal_ui.THEMES, synced into themes.json) as a window palette: four colours of the
// terminal become the surfaces, borders and states of the app, so every theme looks designed, not tinted.
import themes from './themes.json'

export type Theme = { key: string; name: string; accent: string; background: string; text: string; dim: string; light: boolean }
export const THEMES = themes as Theme[]
export const METAL = new Set(['steel', 'gold', 'copper', 'chrome'])
export const ANIMATED = new Set(['rainbow', 'cosmos', 'matrix'])

type RGB = [number, number, number]
const parse = (value: string): RGB => value.split(';').map(Number) as RGB
const css = (c: RGB, alpha?: number) =>
  alpha === undefined ? `rgb(${c.map(Math.round).join(' ')})` : `rgb(${c.map(Math.round).join(' ')} / ${alpha})`
const mix = (a: RGB, b: RGB, t: number): RGB => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t]
const lum = (c: RGB) => {
  const f = (v: number) => {
    v /= 255
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4
  }
  return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2])
}
const contrast = (a: RGB, b: RGB) => {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p)
  return (x + 0.05) / (y + 0.05)
}

function rotate(c: RGB, degrees: number): RGB {
  // hue rotation in HSL, keeping saturation and lightness (a sibling colour of the accent)
  let [r, g, b] = c.map((v) => v / 255)
  const max = Math.max(r, g, b), min = Math.min(r, g, b)
  let h = 0, s = 0
  const l = (max + min) / 2
  if (max !== min) {
    const d = max - min
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min)
    h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4
    h /= 6
  }
  h = (h + degrees / 360 + 1) % 1
  const f = (p: number, q: number, t: number) => {
    t = (t + 1) % 1
    if (t < 1 / 6) return p + (q - p) * 6 * t
    if (t < 1 / 2) return q
    if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6
    return p
  }
  if (s === 0) return [l * 255, l * 255, l * 255]
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s
  const p = 2 * l - q
  ;[r, g, b] = [f(p, q, h + 1 / 3), f(p, q, h), f(p, q, h - 1 / 3)]
  return [r * 255, g * 255, b * 255]
}

// «Системная»: Apple's own system colours, light or dark — the window looks like part of the system.
// `system` follows the system's appearance; `system-light` / `system-dark` fix one.
export const SYSTEM_KEYS = ['system', 'system-light', 'system-dark']
const prefersLight = () => typeof matchMedia === 'function' && matchMedia('(prefers-color-scheme: light)').matches
export function systemTheme(key: string): Theme {
  const light = key === 'system-light' || (key === 'system' && prefersLight())
  const name = key === 'system' ? 'Системная · как в системе' : light ? 'Системная · светлая' : 'Системная · тёмная'
  return light
    ? { key, name, accent: '0;122;255', background: '255;255;255', text: '29;29;31', dim: '142;142;147', light: true }
    : { key, name, accent: '10;132;255', background: '30;30;30', text: '245;245;247', dim: '152;152;157', light: false }
}

function systemPalette(light: boolean): Record<string, string> {
  const v = light
    ? { bg: '255 255 255', deep: '242 242 245', surface: '255 255 255', surface2: '242 242 247', grouped: '242 242 247',
        text: '29 29 31', text2: '60 60 67', dim: '142 142 147', accent: '0 122 255', green: '36 138 61', red: '215 0 21', amber: '201 52 0',
        fill: '120 120 128 / 0.12', fill2: '120 120 128 / 0.08', sep: '60 60 67 / 0.16', sepStrong: '60 60 67 / 0.29' }
    : { bg: '30 30 30', deep: '40 40 42', surface: '44 44 46', surface2: '58 58 60', grouped: '28 28 30',
        text: '245 245 247', text2: '209 209 214', dim: '152 152 157', accent: '10 132 255', green: '48 209 88', red: '255 69 58', amber: '255 159 10',
        fill: '120 120 128 / 0.24', fill2: '120 120 128 / 0.16', sep: '255 255 255 / 0.10', sepStrong: '255 255 255 / 0.17' }
  return {
    '--bg': `rgb(${v.bg})`, '--bg-deep': `rgb(${v.deep})`, '--surface': `rgb(${v.surface})`, '--surface-2': `rgb(${v.surface2})`,
    '--grouped': `rgb(${v.grouped})`, '--fill': `rgb(${v.fill})`, '--fill-2': `rgb(${v.fill2})`,
    '--border': `rgb(${v.sep})`, '--border-strong': `rgb(${v.sepStrong})`,
    '--text': `rgb(${v.text})`, '--text-2': `rgb(${v.text2})`, '--dim': `rgb(${v.dim})`,
    '--accent': `rgb(${v.accent})`, '--accent-soft': `rgb(${v.accent} / ${light ? 0.12 : 0.2})`, '--accent-line': `rgb(${v.accent} / 0.5)`,
    '--on-accent': 'rgb(255 255 255)', '--hover': light ? 'rgb(0 0 0 / 0.045)' : 'rgb(255 255 255 / 0.06)',
    '--active': light ? 'rgb(0 0 0 / 0.08)' : 'rgb(255 255 255 / 0.11)',
    '--green': `rgb(${v.green})`, '--green-soft': `rgb(${v.green} / 0.14)`, '--red': `rgb(${v.red})`, '--red-soft': `rgb(${v.red} / 0.12)`,
    '--amber': `rgb(${v.amber})`, '--amber-soft': `rgb(${v.amber} / 0.14)`,
    '--shadow': light ? '0 0 0 0.5px rgb(0 0 0 / 0.06), 0 8px 28px rgb(0 0 0 / 0.12)' : '0 0 0 0.5px rgb(255 255 255 / 0.08), 0 12px 36px rgb(0 0 0 / 0.5)',
    '--scheme': light ? 'light' : 'dark',
    '--bg-rgb': v.bg, '--deep-rgb': v.deep, '--surface-rgb': v.surface, '--text-rgb': v.text, '--accent-rgb': v.accent,
    '--glow-1': 'transparent', '--glow-2': 'transparent', '--glow-3': 'transparent',
    '--rim-top': light ? 'rgb(255 255 255 / 0.8)' : 'rgb(255 255 255 / 0.12)', '--rim-side': `rgb(${v.sep})`, '--rim-bottom': `rgb(${v.sep})`,
    '--glass-alpha': light ? '0.72' : '0.7',
    '--glass-shadow': light ? '0 8px 30px rgb(0 0 0 / 0.10)' : '0 12px 40px rgb(0 0 0 / 0.45)',
  }
}

export function palette(theme: Theme): Record<string, string> {
  if (SYSTEM_KEYS.includes(theme.key)) return systemPalette(theme.light)
  const bg = parse(theme.background)
  const fg = parse(theme.text)
  const dim = parse(theme.dim)
  const accent = parse(theme.accent)
  const light = theme.light || lum(bg) > 0.4
  const white: RGB = [255, 255, 255]
  const black: RGB = [0, 0, 0]
  // The sidebar sits a little deeper than the page, cards a little above it.
  const deep = light ? mix(bg, fg, 0.035) : mix(bg, black, 0.28)
  const raised = light ? mix(bg, white, 0.6) : mix(bg, fg, 0.055)
  const raised2 = light ? mix(bg, fg, 0.06) : mix(bg, fg, 0.095)
  const onAccent = contrast(accent, black) >= contrast(accent, white) ? black : white
  // Liquid Glass: the wallpaper glows in the theme's accent and a neighbouring hue, so the glass has colour to bend
  const second = rotate(accent, light ? 38 : 48)
  const third = rotate(accent, light ? -30 : -42)
  const triplet = (c: RGB) => c.map(Math.round).join(' ')
  const green: RGB = light ? [22, 128, 60] : [96, 214, 140]
  const red: RGB = light ? [190, 32, 40] : [255, 112, 112]
  const amber: RGB = light ? [160, 100, 0] : [255, 196, 90]
  return {
    '--bg': css(bg),
    '--bg-deep': css(deep),
    '--surface': css(raised),
    '--surface-2': css(raised2),
    '--border': css(fg, light ? 0.13 : 0.1),
    '--border-strong': css(fg, light ? 0.24 : 0.18),
    '--text': css(fg),
    '--text-2': css(mix(fg, dim, 0.45)),
    '--dim': css(dim),
    '--accent': css(accent),
    '--accent-soft': css(accent, light ? 0.1 : 0.14),
    '--accent-line': css(accent, 0.45),
    '--on-accent': css(onAccent),
    '--hover': css(fg, light ? 0.05 : 0.06),
    '--active': css(fg, light ? 0.09 : 0.1),
    '--green': css(green),
    '--green-soft': css(green, 0.13),
    '--red': css(red),
    '--red-soft': css(red, 0.13),
    '--amber': css(amber),
    '--amber-soft': css(amber, 0.14),
    '--shadow': light ? '0 8px 30px rgb(0 0 0 / 0.12), 0 1px 3px rgb(0 0 0 / 0.08)' : '0 12px 40px rgb(0 0 0 / 0.45), 0 1px 3px rgb(0 0 0 / 0.3)',
    '--scheme': light ? 'light' : 'dark',
    '--bg-rgb': triplet(bg),
    '--deep-rgb': triplet(deep),
    '--surface-rgb': triplet(raised),
    '--text-rgb': triplet(fg),
    '--accent-rgb': triplet(accent),
    '--glow-1': css(accent, light ? 0.30 : 0.42),
    '--glow-2': css(second, light ? 0.24 : 0.32),
    '--glow-3': css(third, light ? 0.18 : 0.24),
    '--rim-top': light ? 'rgb(255 255 255 / 0.85)' : 'rgb(255 255 255 / 0.20)',
    '--rim-side': light ? 'rgb(255 255 255 / 0.45)' : 'rgb(255 255 255 / 0.07)',
    '--rim-bottom': light ? 'rgb(0 0 0 / 0.06)' : 'rgb(0 0 0 / 0.35)',
    '--glass-alpha': light ? '0.58' : '0.52',
    '--glass-shadow': light ? '0 10px 40px rgb(0 0 0 / 0.10), 0 2px 8px rgb(0 0 0 / 0.06)'
      : '0 16px 50px rgb(0 0 0 / 0.45), 0 2px 10px rgb(0 0 0 / 0.30)',
  }
}

let followingSystem: MediaQueryList | null = null
export function apply(key: string) {
  const theme = SYSTEM_KEYS.includes(key) ? systemTheme(key)
    : THEMES.find((item) => item.key === key) || THEMES.find((item) => item.key === 'unicore') || THEMES[0]
  const root = document.documentElement
  for (const name of ['--grouped', '--fill', '--fill-2']) root.style.removeProperty(name)
  for (const [name, value] of Object.entries(palette(theme))) root.style.setProperty(name, value)
  // «как в системе»: follow the switch between light and dark while the window is open
  if (key === 'system' && !followingSystem && typeof matchMedia === 'function') {
    followingSystem = matchMedia('(prefers-color-scheme: light)')
    followingSystem.addEventListener('change', () => { if (root.dataset.theme === 'system') apply('system') })
  }
  root.style.colorScheme = theme.light ? 'light' : 'dark'
  root.dataset.theme = theme.key
  root.dataset.scheme = theme.light ? 'light' : 'dark'
  root.dataset.metal = METAL.has(theme.key) ? '1' : ''
  root.dataset.animated = ANIMATED.has(theme.key) ? theme.key : ''
  return theme
}

// The top bar edge of each theme, as in the terminal (theme_fx.edge): its palette bar, gradient, stars, metal…
// For the theme tiles in the settings: a tile shows what is in the theme.
const BARS: Record<string, string[]> = {
  solarized: ['#b58900', '#cb4b16', '#dc322f', '#d33682', '#6c71c4', '#268bd2', '#2aa198', '#859900'],
  monokai: ['#f92672', '#fd971f', '#e6db74', '#a6e22e', '#66d9ef', '#ae81ff'],
  gruvbox: ['#fb4934', '#fe8019', '#fabd2f', '#b8bb26', '#8ec07c', '#83a598', '#d3869b'],
}
const RUNS: Record<string, string[]> = {
  unicore: ['#ff6fb5', '#b07cff', '#ff6fb5'],
  nord: ['#a3be8c', '#8fbcbb', '#88c0d0', '#81a1c1', '#b48ead'],
  dracula: ['#bd93f9', '#ff79c6', '#8be9fd', '#bd93f9'],
  tokyo: ['#7aa2f7', '#bb9af7', '#f7768e', '#7dcfff'],
  mocha: ['#f5e0dc', '#f5c2e7', '#cba6f7', '#f38ba8', '#fab387', '#f9e2af', '#a6e3a1', '#94e2d5', '#89b4fa', '#b4befe'],
  burgundy: ['#5a0f1e', '#da5c7c', '#f3c0cc', '#da5c7c', '#5a0f1e'],
  vaporwave: ['#ff71ce', '#01cdfe'],
  rainbow: ['#ff4d6d', '#ffb347', '#f9f871', '#4dd599', '#4dabf7', '#9775fa', '#ff4d6d'],
  ocean: ['#0e3c6e', '#40c4ff', '#0e3c6e', '#40c4ff'],
}
export function edgeStyle(theme: Theme): string {
  const accent = `rgb(${theme.accent.split(';').join(' ')})`
  const page = `rgb(${theme.background.split(';').join(' ')})`
  if (SYSTEM_KEYS.includes(theme.key)) return theme.light ? 'rgb(60 60 67 / 0.18)' : 'rgb(255 255 255 / 0.14)'
  const bar = BARS[theme.key]
  if (bar) return 'linear-gradient(90deg,' + bar.map((c, i) => `${c} ${(i / bar.length) * 100}% ${((i + 1) / bar.length) * 100}%`).join(',') + ')'
  const run = RUNS[theme.key]
  if (run) return `linear-gradient(90deg, ${run.join(', ')})`
  if (METAL.has(theme.key))
    return `repeating-linear-gradient(90deg, color-mix(in srgb, ${accent} 60%, black) 0 3px, color-mix(in srgb, ${accent} 70%, white) 3px 5px, ${accent} 5px 9px)`
  if (theme.key === 'blocks') return 'repeating-linear-gradient(90deg, #6abe30 0 8px, #4f9a22 8px 12px)'
  if (theme.key === 'forest') return 'repeating-linear-gradient(90deg, #5f8f3e 0 6px, #8fc968 6px 9px)'
  if (theme.key === 'amber') return 'repeating-linear-gradient(90deg, #ffb000 0 4px, #cc8a00 4px 8px, #995f00 8px 12px)'
  if (theme.key === 'matrix') return 'repeating-linear-gradient(90deg, #39ff78 0 2px, transparent 2px 9px, #1f9e4a 9px 11px, transparent 11px 17px)'
  if (theme.key === 'cosmos') return `radial-gradient(circle, #fff 0 1px, transparent 1.5px) 0 0 / 14px 6px, ${page}`
  return `linear-gradient(90deg, transparent, ${accent} 18%, ${accent} 82%, transparent)`
}
