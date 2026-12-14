import { useState } from 'react'
import { AnimatePresence, LayoutGroup, motion } from 'motion/react'
import {
  CandlestickChart,
  Database,
  FilePlus2,
  Microscope,
  PanelLeftClose,
  PanelLeftOpen,
  Radar,
  SlidersHorizontal,
  X,
} from 'lucide-react'
import { cn } from '../../lib/cn'
import type { HoldingItem, WorkspaceId } from '../../types/quant'
import { RollingNumber } from '../motion/RollingNumber'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton } from '../motion/TactileButton'

interface LeftNavRailProps {
  activeWs: WorkspaceId
  onSwitchWs: (ws: WorkspaceId) => void
  focusedHolding: HoldingItem
  orderCount: number
  onOpenDraft: (code: string) => void
  mobileOpen: boolean
  onCloseMobile: () => void
}

const NAV_ITEMS: Array<{
  id: WorkspaceId
  code: string
  title: string
  badge?: string
  icon: typeof Radar
}> = [
  { id: 'command', code: '01', title: '指挥舱 Command', badge: '主视角', icon: Radar },
  { id: 'pit', code: '02', title: 'PIT 数据基建', badge: 'EOD', icon: Database },
  { id: 'research', code: '03', title: 'UZI 投研台', badge: '22+6+12', icon: Microscope },
  { id: 'alpha', code: '04', title: 'Alpha 策略实验室', badge: 'v2.4', icon: SlidersHorizontal },
  { id: 'paper', code: '05', title: '仿真交易台 VeighNa', icon: CandlestickChart },
]

function RailBody({
  activeWs,
  onSwitchWs,
  focusedHolding,
  orderCount,
  onOpenDraft,
  collapsed = false,
  onToggleCollapse,
  layoutSuffix = 'desktop',
}: Omit<LeftNavRailProps, 'mobileOpen' | 'onCloseMobile'> & {
  collapsed?: boolean
  onToggleCollapse?: () => void
  layoutSuffix?: string
}) {
  const [hoveredId, setHoveredId] = useState<WorkspaceId | null>(null)

  const [low, , high, cap] = focusedHolding.buyZone
  const span = Math.max(1, cap - low)
  const buyPct = Math.max(
    4,
    Math.min(96, ((focusedHolding.price - low) / span) * 100),
  )
  const zoneWidthPct = Math.max(12, Math.min(92, ((high - low) / span) * 100))
  const zoneState =
    focusedHolding.price < low
      ? { label: '低吸区', tone: 'ok' as const }
      : focusedHolding.price <= high
        ? { label: '买点区', tone: 'ok' as const }
        : focusedHolding.price <= cap
          ? { label: '警戒区', tone: 'warn' as const }
          : { label: '高于区间', tone: 'warn' as const }
  const changeUp = focusedHolding.changePct >= 0

  return (
    <div className="flex h-full flex-col justify-between gap-4">
      <div className="space-y-4">
        <div>
          <div
            className={cn(
              'mb-2 flex items-center px-2',
              collapsed ? 'justify-center' : 'justify-between',
            )}
          >
            {!collapsed && (
              <span className="text-xs font-medium tracking-wider text-[var(--muted)] uppercase">
                闭环工作台 (1-5)
              </span>
            )}
            {onToggleCollapse && (
              <button
                type="button"
                aria-label={collapsed ? '展开侧边栏' : '收起侧边栏'}
                title={collapsed ? '展开侧边栏' : '收起侧边栏'}
                onClick={onToggleCollapse}
                className="inline-flex h-7 w-7 cursor-pointer items-center justify-center rounded-lg border border-transparent text-[var(--muted)] transition-colors hover:border-[var(--border)] hover:bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] hover:text-[var(--fg)]"
              >
                {collapsed ? (
                  <PanelLeftOpen className="h-4 w-4" />
                ) : (
                  <PanelLeftClose className="h-4 w-4" />
                )}
              </button>
            )}
          </div>

          <LayoutGroup id={`left-rail-nav-${layoutSuffix}`}>
            <nav
              className="space-y-1"
              aria-label="工作台切换"
              onMouseLeave={() => setHoveredId(null)}
            >
              {NAV_ITEMS.map((item) => {
                const active = item.id === activeWs
                const isHovered = hoveredId === item.id
                const Icon = item.icon
                const pillText = item.id === 'paper' ? String(orderCount) : item.badge

                return (
                  <button
                    key={item.id}
                    type="button"
                    title={collapsed ? `${item.code} ${item.title}` : undefined}
                    onMouseEnter={() => setHoveredId(item.id)}
                    onClick={() => onSwitchWs(item.id)}
                    className={cn(
                      'group relative flex w-full cursor-pointer items-center rounded-xl py-2.5 text-left transition-colors',
                      collapsed ? 'justify-center px-2' : 'justify-between gap-2 px-3',
                    )}
                  >
                    {/* Hover soft ghost pill */}
                    {isHovered && !active && (
                      <motion.span
                        layoutId="nav-hover-pill"
                        transition={{ type: 'spring', stiffness: 460, damping: 36 }}
                        className="absolute inset-0 z-0 rounded-xl bg-[color-mix(in_srgb,var(--fg)_5%,transparent)]"
                      />
                    )}

                    {/* Active background pill + luminous left accent bar */}
                    {active && (
                      <>
                        <motion.span
                          layoutId="nav-active-pill"
                          transition={{ type: 'spring', stiffness: 420, damping: 34 }}
                          className="absolute inset-0 z-0 rounded-xl border border-[color-mix(in_srgb,var(--primary)_30%,transparent)] bg-[color-mix(in_srgb,var(--primary)_11%,transparent)] shadow-[inset_0_1px_0_0_color-mix(in_srgb,var(--fg)_8%,transparent)]"
                        />
                        <motion.span
                          layoutId="nav-active-bar"
                          transition={{ type: 'spring', stiffness: 460, damping: 34 }}
                          className="absolute top-2 bottom-2 left-0.5 z-10 w-[3px] rounded-full bg-[var(--primary)]"
                        />
                      </>
                    )}

                    <div className={cn('relative z-10 flex min-w-0 items-center', collapsed ? 'justify-center' : 'gap-2.5')}>
                      <Icon
                        className={cn(
                          'h-4 w-4 shrink-0 transition-transform duration-150 group-hover:scale-105',
                          active ? 'text-[var(--primary)]' : 'text-[var(--muted)] group-hover:text-[var(--fg)]',
                        )}
                      />
                      <span className={cn(collapsed ? 'sr-only' : 'min-w-0 truncate')}>
                        <span className="mr-1.5 text-xs text-[var(--muted)] tabular-mono">{item.code}</span>
                        <span
                          className={cn(
                            'text-xs sm:text-[13px]',
                            active ? 'font-semibold text-[var(--fg)]' : 'font-medium text-[var(--fg)]',
                          )}
                        >
                          {item.title}
                        </span>
                      </span>
                    </div>

                    {!collapsed && pillText && (
                      <span
                        className={cn(
                          'relative z-10 shrink-0 rounded px-1.5 py-0.5 text-xs tabular-mono',
                          active
                            ? 'bg-[color-mix(in_srgb,var(--primary)_16%,transparent)] text-[var(--primary)]'
                            : 'text-[var(--muted)]',
                        )}
                      >
                        {pillText}
                      </span>
                    )}
                  </button>
                )
              })}
            </nav>
          </LayoutGroup>
        </div>

        {/* Focused holding mini-card */}
        {collapsed ? (
          <div className="flex flex-col items-center gap-2 pt-1">
            <TactileButton
              size="sm"
              variant="primary"
              aria-label={`为 ${focusedHolding.name} 生成草稿单`}
              title={`${focusedHolding.code} ${focusedHolding.name} · 生成草稿单`}
              className="h-9 w-9 !p-0"
              onClick={() => onOpenDraft(focusedHolding.code)}
            >
              <FilePlus2 className="h-4 w-4" />
            </TactileButton>
          </div>
        ) : (
          <SpotlightCard contentClassName="space-y-3 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-xs font-medium text-[var(--muted)]">
                <span className="h-1.5 w-1.5 rounded-full bg-[var(--primary)]" />
                <span>当前聚焦</span>
              </div>
              <span className="rounded-md border border-[color-mix(in_srgb,var(--primary)_20%,transparent)] bg-[color-mix(in_srgb,var(--primary)_9%,transparent)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--primary)] tabular-mono">
                {focusedHolding.code}
              </span>
            </div>

            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate text-[15px] font-semibold leading-snug tracking-tight text-[var(--fg)]">
                  {focusedHolding.name}
                </div>
                <div className="mt-0.5 text-[11px] text-[var(--muted)] tabular-mono">
                  权重 {focusedHolding.weight.toFixed(2)}%
                </div>
              </div>
              <div className="shrink-0 text-right">
                <RollingNumber
                  value={focusedHolding.price}
                  prefix="¥"
                  decimals={2}
                  flashOnChange
                  className="block text-[15px] font-bold leading-snug tracking-tight text-[var(--fg)]"
                />
                <div
                  className={cn(
                    'mt-0.5 text-[11px] font-medium tabular-mono',
                    changeUp ? 'text-[var(--success)]' : 'text-[var(--error)]',
                  )}
                >
                  {changeUp ? '+' : ''}
                  {focusedHolding.changePct.toFixed(2)}%
                </div>
              </div>
            </div>

            {/* Buy Zone & UZI score inset metric panel */}
            <div className="space-y-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_2.5%,transparent)] px-2.5 py-2">
              <div className="flex items-center justify-between text-xs">
                <span className="text-[var(--muted)]">UZI 综合</span>
                <div className="flex items-center gap-1.5">
                  <span
                    className={cn(
                      'font-semibold tabular-mono',
                      focusedHolding.auditLevel === 'ok'
                        ? 'text-[var(--success)]'
                        : 'text-[var(--warning)]',
                    )}
                  >
                    {focusedHolding.uziScore.toFixed(1)}
                  </span>
                  <span
                    className={cn(
                      'rounded px-1.5 py-0.5 text-[10px] font-medium leading-none',
                      zoneState.tone === 'ok'
                        ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                        : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]',
                    )}
                  >
                    {zoneState.label}
                  </span>
                </div>
              </div>

              <div
                className="relative flex h-2.5 w-full items-center"
                title={`买点 ¥${low}~¥${high} · 警戒 ¥${cap}`}
              >
                <div className="relative h-1.5 w-full overflow-hidden rounded-full bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]">
                  <div
                    className="absolute inset-y-0 left-0 rounded-full bg-[color-mix(in_srgb,var(--success)_34%,transparent)]"
                    style={{ width: `${zoneWidthPct}%` }}
                  />
                </div>
                <motion.div
                  animate={{ left: `calc(${buyPct}% - 5px)` }}
                  transition={{ type: 'spring', stiffness: 320, damping: 28 }}
                  className={cn(
                    'absolute h-2.5 w-2.5 rounded-full ring-2 ring-[var(--card)] shadow-sm',
                    zoneState.tone === 'ok' ? 'bg-[var(--primary)]' : 'bg-[var(--warning)]',
                  )}
                />
              </div>

              <div className="flex items-center justify-between text-[11px] text-[var(--muted)] tabular-mono">
                <span>买点 ¥{low}~{high}</span>
                <span>警戒 ¥{cap}</span>
              </div>
            </div>

            <TactileButton
              size="sm"
              variant="primary"
              className="w-full rounded-xl py-2"
              onClick={() => onOpenDraft(focusedHolding.code)}
            >
              <FilePlus2 className="h-3.5 w-3.5" />
              <span>生成草稿单 · 人工复核</span>
            </TactileButton>
          </SpotlightCard>
        )}
      </div>

      {!collapsed && (
        <div className="space-y-1 border-t border-[var(--border)] pt-3 text-xs text-[var(--muted)]">
          <div className="flex items-center justify-between">
            <span>安全策略</span>
            <span className="font-medium text-[var(--success)]">Human-in-the-Loop</span>
          </div>
          <div>AI 仅产出草稿单，严禁绕过人工确认直连撮合。</div>
        </div>
      )}
    </div>
  )
}

export function LeftNavRail(props: LeftNavRailProps) {
  const [collapsed, setCollapsed] = useState(false)

  return (
    <>
      <motion.aside
        initial={false}
        animate={{ width: collapsed ? 72 : 248 }}
        transition={{ type: 'spring', stiffness: 360, damping: 34 }}
        className="hidden shrink-0 border-r border-[var(--border)] bg-[var(--sidebar)] p-2.5 lg:sticky lg:top-[53px] lg:block lg:h-[calc(100vh-53px)] lg:overflow-y-auto"
      >
        <RailBody
          {...props}
          collapsed={collapsed}
          onToggleCollapse={() => setCollapsed((prev) => !prev)}
          layoutSuffix="desktop"
        />
      </motion.aside>

      <AnimatePresence>
        {props.mobileOpen && (
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            onClick={props.onCloseMobile}
            className="fixed inset-0 z-50 bg-black/50 backdrop-blur-sm lg:hidden"
          >
            <motion.div
              initial={{ x: -260 }}
              animate={{ x: 0 }}
              exit={{ x: -260 }}
              transition={{ type: 'spring', stiffness: 360, damping: 34 }}
              onClick={(e) => e.stopPropagation()}
              className="h-full w-64 border-r border-[var(--border)] bg-[var(--sidebar)] p-4"
            >
              <div className="mb-3 flex items-center justify-between border-b border-[var(--border)] pb-2">
                <span className="text-sm font-bold text-[var(--fg)]">Cognitrade 工作台</span>
                <TactileButton size="sm" variant="secondary" onClick={props.onCloseMobile}>
                  <X className="h-3.5 w-3.5" />
                </TactileButton>
              </div>
              <RailBody
                {...props}
                layoutSuffix="mobile"
                onSwitchWs={(ws) => {
                  props.onSwitchWs(ws)
                  props.onCloseMobile()
                }}
              />
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </>
  )
}
