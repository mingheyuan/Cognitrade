import { useEffect, useRef } from 'react'
import { useTheme } from '../../theme/ThemeContext'

/**
 * Grainient-inspired subtle animated ambient aurora + film noise backdrop.
 * Automatically pauses animation when prefers-reduced-motion is enabled or tab is hidden.
 */
export function AmbientBackdrop() {
  const { theme } = useTheme()
  const canvasRef = useRef<HTMLCanvasElement>(null)

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const mediaQuery = window.matchMedia?.('(prefers-reduced-motion: reduce)')
    const reduceMotion = Boolean(mediaQuery?.matches)
    let rafId = 0
    let time = 0

    const resize = () => {
      canvas.width = window.innerWidth
      canvas.height = window.innerHeight
    }
    resize()
    window.addEventListener('resize', resize)

    const drawFrame = () => {
      const w = canvas.width
      const h = canvas.height
      if (!w || !h) return
      ctx.clearRect(0, 0, w, h)

      const isEditorial = theme === 'editorial'
      const blobs = isEditorial
        ? [
            { x: w * (0.18 + 0.06 * Math.sin(time)), y: h * (0.16 + 0.05 * Math.cos(time * 1.1)), r: Math.max(w, h) * 0.42, c: 'rgba(12, 143, 102, 0.065)' },
            { x: w * (0.84 + 0.05 * Math.cos(time * 0.85)), y: h * (0.24 + 0.06 * Math.sin(time)), r: Math.max(w, h) * 0.36, c: 'rgba(180, 122, 22, 0.055)' },
            { x: w * (0.5 + 0.05 * Math.sin(time * 0.7)), y: h * 0.9, r: Math.max(w, h) * 0.36, c: 'rgba(37, 99, 235, 0.04)' },
          ]
        : [
            { x: w * (0.15 + 0.06 * Math.sin(time)), y: h * (0.12 + 0.05 * Math.cos(time * 1.05)), r: Math.max(w, h) * 0.42, c: 'rgba(62, 232, 176, 0.062)' },
            { x: w * (0.86 + 0.05 * Math.cos(time * 0.85)), y: h * (0.2 + 0.06 * Math.sin(time * 0.8)), r: Math.max(w, h) * 0.34, c: 'rgba(231, 191, 114, 0.052)' },
            { x: w * (0.52 + 0.05 * Math.sin(time * 0.6)), y: h * 0.94, r: Math.max(w, h) * 0.38, c: 'rgba(111, 178, 245, 0.045)' },
          ]

      for (const blob of blobs) {
        const gradient = ctx.createRadialGradient(blob.x, blob.y, 0, blob.x, blob.y, blob.r)
        gradient.addColorStop(0, blob.c)
        gradient.addColorStop(1, 'transparent')
        ctx.fillStyle = gradient
        ctx.fillRect(0, 0, w, h)
      }
    }

    drawFrame()
    if (!reduceMotion) {
      const tick = () => {
        if (!document.hidden) {
          time += 0.0032
          drawFrame()
        }
        rafId = window.requestAnimationFrame(tick)
      }
      rafId = window.requestAnimationFrame(tick)
    }

    return () => {
      window.removeEventListener('resize', resize)
      if (rafId) window.cancelAnimationFrame(rafId)
    }
  }, [theme])

  return (
    <>
      <canvas ref={canvasRef} className="ct-ambient-canvas" aria-hidden="true" />
      <div className="ct-ambient-noise" aria-hidden="true" />
    </>
  )
}
