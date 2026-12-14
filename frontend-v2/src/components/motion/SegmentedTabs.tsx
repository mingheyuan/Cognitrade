import { LayoutGroup, motion } from 'motion/react'
import { cn } from '../../lib/cn'

export interface SegmentedOption<T extends string> {
  value: T
  label: string
}

interface SegmentedTabsProps<T extends string> {
  id: string
  options: readonly SegmentedOption<T>[]
  value: T
  onChange: (next: T) => void
  ariaLabel?: string
  className?: string
}

export function SegmentedTabs<T extends string>({
  id,
  options,
  value,
  onChange,
  ariaLabel,
  className,
}: SegmentedTabsProps<T>) {
  return (
    <LayoutGroup id={`seg-${id}`}>
      <div
        role="tablist"
        aria-label={ariaLabel}
        className={cn(
          'inline-flex items-center gap-0.5 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_5%,transparent)] p-1',
          className,
        )}
      >
        {options.map((opt) => {
          const active = opt.value === value
          return (
            <button
              key={opt.value}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => onChange(opt.value)}
              className={cn(
                'relative cursor-pointer select-none whitespace-nowrap rounded-lg px-2.5 py-1 text-xs transition-colors duration-150',
                active ? 'font-semibold text-[var(--fg)]' : 'font-medium text-[var(--muted)] hover:text-[var(--fg)]',
              )}
            >
              {active && (
                <motion.span
                  layoutId="seg-active-pill"
                  transition={{ type: 'spring', stiffness: 460, damping: 34, mass: 0.7 }}
                  className="absolute inset-0 z-0 rounded-lg border border-[var(--card-border)] bg-[var(--card)] shadow-sm"
                />
              )}
              <span className="relative z-10">{opt.label}</span>
            </button>
          )
        })}
      </div>
    </LayoutGroup>
  )
}
