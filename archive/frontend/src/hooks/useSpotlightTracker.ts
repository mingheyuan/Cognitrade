import { useEffect } from 'react'

const SPOTLIGHT_SELECTOR = [
  '.ct-spotlight-card',
  '.dashboard-panel',
  '.metric-card',
  '.runs-stat-grid > article',
  '.screening-summary-grid > article',
  '.active-run-card',
  '.mdc-dimension-card',
].join(', ')

/**
 * Single passive delegated pointer tracker that updates CSS --mx / --my
 * on the currently hovered spotlight surface with zero React re-renders.
 */
export function useSpotlightTracker() {
  useEffect(() => {
    const mediaQuery = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    if (mediaQuery?.matches) return

    let frame = 0
    let pendingEvent: PointerEvent | null = null

    const flush = () => {
      frame = 0
      const event = pendingEvent
      pendingEvent = null
      if (!event || !(event.target instanceof Element)) return
      const card = event.target.closest<HTMLElement>(SPOTLIGHT_SELECTOR)
      if (!card) return
      const rect = card.getBoundingClientRect()
      card.style.setProperty('--mx', `${event.clientX - rect.left}px`)
      card.style.setProperty('--my', `${event.clientY - rect.top}px`)
    }

    const onPointerMove = (event: PointerEvent) => {
      pendingEvent = event
      if (!frame) frame = window.requestAnimationFrame(flush)
    }

    window.addEventListener('pointermove', onPointerMove, { passive: true })
    return () => {
      window.removeEventListener('pointermove', onPointerMove)
      if (frame) window.cancelAnimationFrame(frame)
    }
  }, [])
}
