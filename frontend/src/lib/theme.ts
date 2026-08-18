/**
 * Theme handling: light, dark, or follow the operating system.
 *
 * "system" is the default for a first-time visitor, so someone whose machine is
 * already in dark mode never gets a white flash of an app that ignored them.
 * A stored choice always wins over the OS.
 */

export type ThemePreference = 'light' | 'dark' | 'system'
export type ResolvedTheme = 'light' | 'dark'

const STORAGE_KEY = 'leadgen-theme'
const QUERY = '(prefers-color-scheme: dark)'

/** What the OS is currently asking for. */
export function systemTheme(): ResolvedTheme {
  if (typeof window === 'undefined' || !window.matchMedia) return 'light'
  return window.matchMedia(QUERY).matches ? 'dark' : 'light'
}

/** The stored preference, defaulting to following the OS. */
export function loadPreference(): ThemePreference {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored === 'light' || stored === 'dark' || stored === 'system') return stored
    // Migrate the old two-state value, which had no "system" option.
    if (stored === 'auto') return 'system'
  } catch {
    /* private browsing or storage disabled - fall through to system */
  }
  return 'system'
}

export function savePreference(preference: ThemePreference): void {
  try {
    localStorage.setItem(STORAGE_KEY, preference)
  } catch {
    /* not fatal: the theme still applies for this session */
  }
}

export function resolveTheme(preference: ThemePreference): ResolvedTheme {
  return preference === 'system' ? systemTheme() : preference
}

/**
 * Apply a resolved theme to the document.
 *
 * `color-scheme` is set alongside `data-theme` so the browser's own widgets -
 * checkboxes, scrollbars, text-input carets - switch too. Without it those stay
 * light on a dark page and look broken.
 */
export function applyTheme(resolved: ResolvedTheme): void {
  const root = document.documentElement
  root.setAttribute('data-theme', resolved)
  root.style.colorScheme = resolved
}

/**
 * Watch for OS theme changes. The callback fires only while the user is
 * following the system. Returns an unsubscribe function.
 */
export function watchSystemTheme(onChange: (theme: ResolvedTheme) => void): () => void {
  if (typeof window === 'undefined' || !window.matchMedia) return () => undefined
  const media = window.matchMedia(QUERY)
  const handler = (event: MediaQueryListEvent) => onChange(event.matches ? 'dark' : 'light')

  // Safari < 14 only has the deprecated addListener/removeListener pair.
  if (media.addEventListener) {
    media.addEventListener('change', handler)
    return () => media.removeEventListener('change', handler)
  }
  media.addListener(handler)
  return () => media.removeListener(handler)
}

export const THEME_OPTIONS: Array<{ value: ThemePreference; label: string; glyph: string; hint: string }> = [
  { value: 'light', label: 'Light', glyph: '☀', hint: 'Always use the light theme' },
  { value: 'dark', label: 'Dark', glyph: '☾', hint: 'Always use the dark theme' },
  { value: 'system', label: 'Auto', glyph: '◐', hint: 'Follow your operating system' },
]
