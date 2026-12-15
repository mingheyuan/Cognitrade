import '@testing-library/jest-dom/vitest'
import { MotionGlobalConfig } from 'motion/react'

// Keep Vitest component tests deterministic and instant without animation delays.
MotionGlobalConfig.skipAnimations = true

function createMemoryStorage(): Storage {
  const store = new Map<string, string>()
  return {
    get length() {
      return store.size
    },
    clear() {
      store.clear()
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null
    },
    removeItem(key: string) {
      store.delete(key)
    },
    setItem(key: string, value: string) {
      store.set(key, String(value))
    },
  }
}

if (typeof window !== 'undefined') {
  if (typeof window.localStorage?.clear !== 'function') {
    const memory = createMemoryStorage()
    Object.defineProperty(window, 'localStorage', { value: memory, configurable: true, writable: true })
    Object.defineProperty(globalThis, 'localStorage', { value: memory, configurable: true, writable: true })
  }
  if (typeof window.sessionStorage?.clear !== 'function') {
    const memory = createMemoryStorage()
    Object.defineProperty(window, 'sessionStorage', { value: memory, configurable: true, writable: true })
    Object.defineProperty(globalThis, 'sessionStorage', { value: memory, configurable: true, writable: true })
  }
  if (typeof window.matchMedia !== 'function') {
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        dispatchEvent: () => false,
      }),
    })
  }
}
