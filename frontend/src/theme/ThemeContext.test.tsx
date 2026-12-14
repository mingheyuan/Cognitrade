import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { ThemeProvider, useTheme } from './ThemeContext'

afterEach(() => {
  cleanup()
  localStorage.clear()
  delete document.documentElement.dataset.theme
})

function ThemeProbe() {
  const { theme, setTheme, toggleTheme } = useTheme()
  return (
    <div>
      <span data-testid="current-theme">{theme}</span>
      <button onClick={toggleTheme}>toggle</button>
      <button onClick={() => setTheme('editorial')}>editorial</button>
    </div>
  )
}

describe('ThemeProvider', () => {
  it('defaults to graphite noir and persists theme switches to document and localStorage', () => {
    render(
      <ThemeProvider>
        <ThemeProbe />
      </ThemeProvider>,
    )

    expect(screen.getByTestId('current-theme')).toHaveTextContent('graphite')
    expect(document.documentElement.dataset.theme).toBe('graphite')

    fireEvent.click(screen.getByRole('button', { name: 'editorial' }))
    expect(screen.getByTestId('current-theme')).toHaveTextContent('editorial')
    expect(document.documentElement.dataset.theme).toBe('editorial')
    expect(localStorage.getItem('cognitrade.ui.theme.v3')).toBe('editorial')

    fireEvent.click(screen.getByRole('button', { name: 'toggle' }))
    expect(screen.getByTestId('current-theme')).toHaveTextContent('graphite')
  })
})
