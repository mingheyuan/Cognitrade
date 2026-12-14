import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AnimatePresence, motion } from 'motion/react'
import { Check, ChevronDown } from 'lucide-react'
import { cn } from '../../lib/cn'

export interface CustomSelectOption {
  value: string
  label: string
  sublabel?: string
  badge?: string
  badgeTone?: 'neutral' | 'success' | 'warning'
}

interface CustomSelectProps {
  id?: string
  ariaLabel?: string
  value: string
  options: CustomSelectOption[]
  onChange: (value: string) => void
  disabled?: boolean
  className?: string
  triggerClassName?: string
}

export function CustomSelect({
  id,
  ariaLabel,
  value,
  options,
  onChange,
  disabled = false,
  className,
  triggerClassName,
}: CustomSelectProps) {
  const autoId = useId()
  const listboxId = `listbox-${id || autoId}`
  const triggerRef = useRef<HTMLButtonElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)

  const [open, setOpen] = useState(false)
  const [focusedIdx, setFocusedIdx] = useState<number>(() =>
    Math.max(
      0,
      options.findIndex((o) => o.value === value),
    ),
  )
  const [coords, setCoords] = useState<{
    top: number
    left: number
    width: number
    openUp: boolean
  }>({ top: 0, left: 0, width: 220, openUp: false })

  const selected = options.find((o) => o.value === value) || options[0]

  const updatePosition = () => {
    const el = triggerRef.current
    if (!el) return
    const rect = el.getBoundingClientRect()
    const spaceBelow = window.innerHeight - rect.bottom
    const openUp = spaceBelow < 240 && rect.top > 240
    setCoords({
      top: openUp ? rect.top - 6 : rect.bottom + 6,
      left: rect.left,
      width: Math.max(rect.width, 230),
      openUp,
    })
  }

  useLayoutEffect(() => {
    if (!open) return
    updatePosition()
    const onResizeOrScroll = () => updatePosition()
    window.addEventListener('resize', onResizeOrScroll)
    window.addEventListener('scroll', onResizeOrScroll, true)
    return () => {
      window.removeEventListener('resize', onResizeOrScroll)
      window.removeEventListener('scroll', onResizeOrScroll, true)
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const idx = options.findIndex((o) => o.value === value)
    setFocusedIdx(idx >= 0 ? idx : 0)

    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node | null
      if (
        triggerRef.current?.contains(target) ||
        menuRef.current?.contains(target)
      ) {
        return
      }
      setOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [open, options, value])

  const commit = (opt: CustomSelectOption) => {
    onChange(opt.value)
    setOpen(false)
    triggerRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return
    if (e.key === 'Escape') {
      if (open) {
        e.preventDefault()
        setOpen(false)
      }
      return
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      if (!open) {
        setOpen(true)
        return
      }
      setFocusedIdx((prev) => (options.length ? (prev + 1) % options.length : 0))
      return
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault()
      if (!open) {
        setOpen(true)
        return
      }
      setFocusedIdx((prev) =>
        options.length ? (prev - 1 + options.length) % options.length : 0,
      )
      return
    }
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      if (!open) {
        setOpen(true)
      } else if (options[focusedIdx]) {
        commit(options[focusedIdx])
      }
    }
  }

  const badgeToneClass = (tone?: 'neutral' | 'success' | 'warning') =>
    tone === 'success'
      ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
      : tone === 'warning'
        ? 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
        : 'bg-[color-mix(in_srgb,var(--fg)_7%,transparent)] text-[var(--muted)]'

  const menu = (
    <AnimatePresence>
      {open && (
        <motion.div
          ref={menuRef}
          id={listboxId}
          role="listbox"
          aria-label={ariaLabel}
          initial={{ opacity: 0, y: coords.openUp ? 6 : -6, scale: 0.98 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          exit={{ opacity: 0, y: coords.openUp ? 4 : -4, scale: 0.98 }}
          transition={{ duration: 0.16, ease: [0.22, 1, 0.36, 1] }}
          style={{
            position: 'fixed',
            left: coords.left,
            top: coords.top,
            width: coords.width,
            transform: coords.openUp ? 'translateY(-100%)' : undefined,
            zIndex: 70,
          }}
          className="linear-surface max-h-80 overflow-y-auto rounded-xl p-1.5 shadow-2xl backdrop-blur-md"
        >
          {options.map((opt, idx) => {
            const isSel = opt.value === value
            const isFocus = idx === focusedIdx
            return (
              <button
                key={opt.value}
                type="button"
                role="option"
                aria-selected={isSel}
                onMouseEnter={() => setFocusedIdx(idx)}
                onClick={() => commit(opt)}
                className={cn(
                  'flex w-full cursor-pointer items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition-colors',
                  isFocus || isSel
                    ? 'bg-[color-mix(in_srgb,var(--primary)_13%,transparent)] text-[var(--fg)]'
                    : 'text-[var(--fg)] hover:bg-[color-mix(in_srgb,var(--fg)_6%,transparent)]',
                )}
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <span className="truncate font-medium text-[var(--fg)]">{opt.label}</span>
                    {opt.sublabel && (
                      <span className="shrink-0 text-[var(--muted)] tabular-mono">{opt.sublabel}</span>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1.5">
                  {opt.badge && (
                    <span className={cn('rounded px-1.5 py-0.5 text-xs tabular-mono', badgeToneClass(opt.badgeTone))}>
                      {opt.badge}
                    </span>
                  )}
                  <Check
                    className={cn(
                      'h-3.5 w-3.5 text-[var(--primary)] transition-opacity',
                      isSel ? 'opacity-100' : 'opacity-0',
                    )}
                  />
                </div>
              </button>
            )
          })}
        </motion.div>
      )}
    </AnimatePresence>
  )

  return (
    <div className={cn('relative inline-block', className)}>
      <button
        ref={triggerRef}
        id={id}
        type="button"
        role="combobox"
        aria-label={ariaLabel}
        aria-haspopup="listbox"
        aria-expanded={open && !disabled}
        aria-controls={listboxId}
        disabled={disabled}
        onClick={() => {
          if (!disabled) setOpen((prev) => !prev)
        }}
        onKeyDown={handleKeyDown}
        className={cn(
          'flex w-full cursor-pointer items-center justify-between gap-2.5 rounded-xl border border-[var(--card-border)] bg-[var(--surface)] px-3 py-2 text-left text-xs font-medium text-[var(--fg)] transition-colors outline-none',
          'hover:border-[color-mix(in_srgb,var(--primary)_42%,var(--card-border))] focus-visible:border-[var(--primary)] focus-visible:ring-2 focus-visible:ring-[color-mix(in_srgb,var(--primary)_28%,transparent)]',
          'disabled:cursor-not-allowed disabled:opacity-50',
          open && !disabled && 'border-[var(--primary)]',
          triggerClassName,
        )}
      >
        <div className="flex min-w-0 items-center gap-2">
          <span className="truncate font-semibold text-[var(--fg)] tabular-mono">
            {selected?.label}
          </span>
          {selected?.sublabel && (
            <span className="truncate text-[var(--muted)]">{selected.sublabel}</span>
          )}
          {selected?.badge && (
            <span
              className={cn(
                'hidden shrink-0 rounded px-1.5 py-0.5 text-xs tabular-mono sm:inline-block',
                badgeToneClass(selected.badgeTone),
              )}
            >
              {selected.badge}
            </span>
          )}
        </div>
        <ChevronDown
          className={cn(
            'h-3.5 w-3.5 shrink-0 text-[var(--muted)] transition-transform duration-200',
            open && 'rotate-180 text-[var(--primary)]',
          )}
        />
      </button>

      {typeof document !== 'undefined' ? createPortal(menu, document.body) : null}
    </div>
  )
}
