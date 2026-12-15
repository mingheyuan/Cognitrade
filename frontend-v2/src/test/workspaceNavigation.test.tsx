import { act, render, renderHook, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from '../App'
import { useWorkspaceNavigation } from '../lib/workspaceNavigation'

const base = '/Cognitrade/'

async function traverse(direction: 'back' | 'forward'): Promise<void> {
  await act(async () => {
    const popped = new Promise<Event>((resolve) => window.addEventListener('popstate', resolve, { once: true }))
    window.history[direction]()
    await popped
  })
}

afterEach(() => {
  vi.unstubAllEnvs()
  window.history.replaceState(null, '', '/')
})

describe('Pages workspace navigation', () => {
  it.each([
    ['', '01 · AI 闭环量化指挥舱'],
    ['overview', '01 · AI 闭环量化指挥舱'],
    ['screening', '01 · AI 闭环量化指挥舱'],
    ['market-data', '02 · PIT 数据基建与无未来函数审计'],
    ['uzi-methods', '03 · UZI 22+6+12 深度投研工作台'],
    ['funds', '03 · UZI 22+6+12 深度投研工作台'],
    ['runs', '03 · UZI 22+6+12 深度投研工作台'],
    ['strategies', '04 · Alpha 策略版本化与回测验证'],
    ['paper-trading', '05 · VeighNa 仿真交易与委托审计台'],
  ])('opens the workspace on refresh at %s', (path, title) => {
    vi.stubEnv('BASE_URL', base)
    window.history.replaceState(null, '', base + path)
    render(<App />)
    expect(screen.getByText(title)).toBeInTheDocument()
  })

  it.each(['/', base])('restores history in both directions under %s', async (prefix) => {
    vi.stubEnv('BASE_URL', prefix)
    window.history.replaceState(null, '', prefix + 'funds/?tab=x#reports')
    const { result } = renderHook(() => useWorkspaceNavigation())
    expect(result.current[0]).toBe('research')
    act(() => result.current[1]('alpha'))
    expect(window.location.pathname).toBe(prefix + 'strategies')
    act(() => result.current[1]('alpha'))
    await traverse('back')
    expect(result.current[0]).toBe('research')
    expect(window.location.pathname).toBe(prefix + 'funds/')
    await traverse('forward')
    expect(result.current[0]).toBe('alpha')
    expect(window.location.pathname).toBe(prefix + 'strategies')
  })
})
