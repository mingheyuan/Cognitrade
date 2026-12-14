import { useEffect, useRef, useState } from 'react'
import { useMotionValue, useReducedMotion, useSpring } from 'motion/react'
import { cn } from '../../lib/cn'

interface RollingNumberProps {
  value: number
  decimals?: number
  prefix?: string
  suffix?: string
  flashOnChange?: boolean
  className?: string
}

function formatNumber(val: number, decimals: number, prefix: string, suffix: string): string {
  const safe = Number.isFinite(val) ? val : 0
  const fixed = safe.toFixed(decimals)
  const parts = fixed.split('.')
  parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  return `${prefix}${parts.join('.')}${suffix}`
}

export function RollingNumber({
  value,
  decimals = 0,
  prefix = '',
  suffix = '',
  flashOnChange = false,
  className,
}: RollingNumberProps) {
  const prefersReduced = useReducedMotion()
  const textRef = useRef<HTMLSpanElement>(null)
  const prevRef = useRef<number>(value)
  const [flashClass, setFlashClass] = useState<'flash-up' | 'flash-down' | ''>('')

  const motionVal = useMotionValue(value)
  const springVal = useSpring(motionVal, { stiffness: 180, damping: 24, mass: 0.7 })

  useEffect(() => {
    const unsub = springVal.on('change', (latest) => {
      if (textRef.current) {
        textRef.current.textContent = formatNumber(latest, decimals, prefix, suffix)
      }
    })
    return () => unsub()
  }, [springVal, decimals, prefix, suffix])

  useEffect(() => {
    const prev = prevRef.current
    if (flashOnChange && prev !== value) {
      setFlashClass(value > prev ? 'flash-up' : 'flash-down')
      const timer = window.setTimeout(() => setFlashClass(''), 720)
      prevRef.current = value
      if (prefersReduced) {
        springVal.jump(value)
        if (textRef.current) {
          textRef.current.textContent = formatNumber(value, decimals, prefix, suffix)
        }
      } else {
        motionVal.set(value)
      }
      return () => window.clearTimeout(timer)
    }

    prevRef.current = value
    if (prefersReduced) {
      springVal.jump(value)
      if (textRef.current) {
        textRef.current.textContent = formatNumber(value, decimals, prefix, suffix)
      }
    } else {
      motionVal.set(value)
    }
  }, [value, decimals, prefix, suffix, flashOnChange, prefersReduced, motionVal, springVal])

  return (
    <span ref={textRef} className={cn('tabular-mono inline-block', flashClass, className)}>
      {formatNumber(value, decimals, prefix, suffix)}
    </span>
  )
}
