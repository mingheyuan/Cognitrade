import React, { useState } from 'react'
import { AnimatePresence, motion, type HTMLMotionProps } from 'motion/react'
import { Check, Loader2 } from 'lucide-react'
import { cn } from '../../lib/cn'

export type ButtonMorphState = 'idle' | 'loading' | 'success'

interface TactileButtonProps extends Omit<HTMLMotionProps<'button'>, 'children'> {
  variant?: 'primary' | 'secondary' | 'ghost'
  size?: 'sm' | 'md'
  morphState?: ButtonMorphState
  loadingLabel?: string
  successLabel?: string
  children: React.ReactNode
}

export function TactileButton({
  variant = 'secondary',
  size = 'md',
  morphState = 'idle',
  loadingLabel = '处理中...',
  successLabel = '已完成',
  disabled,
  className,
  onClick,
  children,
  ...rest
}: TactileButtonProps) {
  const [ripples, setRipples] = useState<{ id: number; x: number; y: number; size: number }[]>([])

  const handleClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    if (!disabled && morphState === 'idle') {
      const rect = e.currentTarget.getBoundingClientRect()
      const maxDim = Math.max(rect.width, rect.height)
      const id = Date.now() + Math.random()
      setRipples((prev) => [
        ...prev.slice(-2),
        {
          id,
          x: e.clientX - rect.left - maxDim / 2,
          y: e.clientY - rect.top - maxDim / 2,
          size: maxDim,
        },
      ])
      window.setTimeout(() => {
        setRipples((prev) => prev.filter((r) => r.id !== id))
      }, 540)
    }
    onClick?.(e)
  }

  const variantClasses =
    variant === 'primary'
      ? 'bg-gradient-to-b from-[color-mix(in_srgb,var(--primary)_92%,white)] to-[var(--primary)] text-[var(--primary-fg)] border border-transparent shadow-[inset_0_1px_0_0_rgba(255,255,255,0.22),0_4px_12px_-3px_color-mix(in_srgb,var(--primary)_48%,transparent)] hover:brightness-[1.07]'
      : variant === 'ghost'
        ? 'bg-transparent text-[var(--muted)] border border-transparent hover:bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] hover:text-[var(--fg)]'
        : 'bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] text-[var(--fg)] border border-[var(--border)] hover:border-[color-mix(in_srgb,var(--primary)_40%,var(--border))] hover:bg-[color-mix(in_srgb,var(--primary)_10%,transparent)]'

  const sizeClasses = size === 'sm' ? 'px-2.5 py-1.5 text-xs rounded-lg' : 'px-3.5 py-2 text-xs rounded-xl'

  return (
    <motion.button
      type="button"
      whileTap={disabled || morphState !== 'idle' ? undefined : { scale: 0.97 }}
      transition={{ type: 'spring', stiffness: 520, damping: 32 }}
      disabled={disabled || morphState === 'loading'}
      onClick={handleClick}
      className={cn(
        'btn-sheen relative inline-flex cursor-pointer select-none items-center justify-center gap-1.5 font-medium transition-colors duration-150 disabled:cursor-not-allowed disabled:opacity-45',
        variantClasses,
        sizeClasses,
        morphState === 'success' && variant === 'primary' && '!bg-none !bg-[var(--success)] !border-[var(--success)]',
        className,
      )}
      {...rest}
    >
      {ripples.map((r) => (
        <span
          key={r.id}
          aria-hidden="true"
          className="ripple-circle"
          style={{ left: r.x, top: r.y, width: r.size, height: r.size }}
        />
      ))}

      <AnimatePresence mode="wait" initial={false}>
        {morphState === 'loading' ? (
          <motion.span
            key="loading"
            initial={{ opacity: 0, y: 4 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -4 }}
            transition={{ duration: 0.14 }}
            className="inline-flex items-center gap-1.5"
          >
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
            <span>{loadingLabel}</span>
          </motion.span>
        ) : morphState === 'success' ? (
          <motion.span
            key="success"
            initial={{ opacity: 0, scale: 0.92 }}
            animate={{ opacity: 1, scale: 1 }}
            exit={{ opacity: 0, scale: 0.92 }}
            transition={{ duration: 0.16 }}
            className="inline-flex items-center gap-1.5"
          >
            <Check className="h-3.5 w-3.5" />
            <span>{successLabel}</span>
          </motion.span>
        ) : (
          <motion.span
            key="idle"
            initial={{ opacity: 0, y: -3 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 3 }}
            transition={{ duration: 0.14 }}
            className="inline-flex items-center gap-1.5"
          >
            {children}
          </motion.span>
        )}
      </AnimatePresence>
    </motion.button>
  )
}
