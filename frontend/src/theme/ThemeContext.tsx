/* eslint-disable react-refresh/only-export-components -- provider and hook form one theme boundary */
import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from 'react'

export type AppTheme = 'graphite' | 'editorial'

type ThemeContextValue = {
  theme: AppTheme
  setTheme: (next: AppTheme) => void
  toggleTheme: () => void
}

const THEME_STORAGE_KEY = 'cognitrade.ui.theme.v3'
const ThemeContext = createContext<ThemeContextValue | null>(null)

function readInitialTheme(): AppTheme {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY)
    if (stored === 'graphite' || stored === 'editorial') return stored
  } catch {
    // Ignore storage restriction errors in sandboxed environments.
  }
  return 'graphite'
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setThemeState] = useState<AppTheme>(readInitialTheme)

  useEffect(() => {
    const root = document.documentElement
    root.dataset.theme = theme
    root.style.colorScheme = theme === 'editorial' ? 'light' : 'dark'
    const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
    if (meta) meta.content = theme === 'editorial' ? '#f6f6f3' : '#08090c'
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme)
    } catch {
      // Ignore storage persistence errors.
    }
  }, [theme])

  const setTheme = useCallback((next: AppTheme) => {
    setThemeState(next)
  }, [])

  const toggleTheme = useCallback(() => {
    setThemeState((current) => (current === 'graphite' ? 'editorial' : 'graphite'))
  }, [])

  const value = useMemo(
    () => ({ theme, setTheme, toggleTheme }),
    [theme, setTheme, toggleTheme],
  )

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}

export function useTheme(): ThemeContextValue {
  const value = useContext(ThemeContext)
  if (!value) {
    return {
      theme: 'graphite',
      setTheme: () => undefined,
      toggleTheme: () => undefined,
    }
  }
  return value
}
