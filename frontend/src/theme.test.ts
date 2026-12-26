import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { describe, expect, it } from 'vitest'

const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8')
const [bootstrap] = html.matchAll(/<script>([\s\S]*?)<\/script>/g)
const launch = (bgColor: string) => '#' + new URLSearchParams({
  tgWebAppThemeParams: JSON.stringify({ bg_color: bgColor }),
})

function boot({
  hash = '', systemDark = false, colorScheme = '', themeParams = {},
  local = new Map<string, string>(), session = new Map<string, string>(),
}: {
  hash?: string; systemDark?: boolean; colorScheme?: string; themeParams?: Record<string, string>
  local?: Map<string, string>; session?: Map<string, string>
} = {}) {
  const WebApp = { colorScheme, themeParams }
  const window = { Telegram: { WebApp } }
  const location = { hash }
  const dataset: Record<string, string> = {}
  const storage = (values: Map<string, string>) => ({
    getItem: (key: string) => values.get(key),
    setItem: (key: string, value: string) => values.set(key, value),
  })
  runInNewContext(bootstrap[1], {
    URLSearchParams, location, window,
    localStorage: storage(local), sessionStorage: storage(session),
    matchMedia: () => ({ matches: systemDark }),
    document: { documentElement: { dataset, style: {} }, querySelector: () => ({ content: '' }) },
  })
  const { waterfallTheme } = window as typeof window & {
    waterfallTheme: { applyTheme: (theme: 'light' | 'dark') => void }
  }
  return { WebApp, location, dataset, apply: waterfallTheme.applyTheme }
}

describe('Telegram theme bootstrap', () => {
  it('opens light even with a dark launch background, Telegram and OS', () => {
    expect(boot({ hash: launch('#17212b'), colorScheme: 'dark', systemDark: true }).dataset.theme).toBe('light')
  })

  it('ignores stored dark preferences and cached launch colors', () => {
    const local = new Map([['waterfall_theme_manual_v3', 'dark']])
    const session = new Map([['waterfall_telegram_launch_theme', 'dark']])
    expect(boot({ local, session }).dataset.theme).toBe('light')
  })

  it('supports a manual dark theme only until the next launch', () => {
    const app = boot({ themeParams: { bg_color: '#17212b' } })
    app.apply('dark')
    expect(app.dataset.theme).toBe('dark')
    expect(boot().dataset.theme).toBe('light')
  })
})
