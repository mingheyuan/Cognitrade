import { Activity, Menu, Moon, Plus, Search, Shield, Sparkles, Sun, Wifi, WifiOff } from 'lucide-react'
import type { RunRecord, SystemStatusResponse } from '../../types/quant'
import { TactileButton } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

interface TopTelemetryBarProps {
  connectionMode: 'live' | 'snapshot'
  systemStatus?: SystemStatusResponse
  runs: RunRecord[]
  activeRunId: string
  onSelectRunId: (runId: string) => void
  onOpenNewTask: () => void
  onOpenRunInspector: () => void
  theme: 'dark' | 'light'
  onToggleTheme: () => void
  reducedMotion: boolean
  onToggleReducedMotion: () => void
  onOpenGov: () => void
  onOpenPalette: () => void
  onOpenMobileNav: () => void
}

export function TopTelemetryBar({
  connectionMode,
  systemStatus,
  runs,
  activeRunId,
  onSelectRunId,
  onOpenNewTask,
  onOpenRunInspector,
  theme,
  onToggleTheme,
  reducedMotion,
  onToggleReducedMotion,
  onOpenGov,
  onOpenPalette,
  onOpenMobileNav,
}: TopTelemetryBarProps) {
  const modelLabel = systemStatus?.default_model || 'DeepSeek-V4.1-Flash'

  const runOptions =
    runs.length > 0
      ? runs.map((r) => ({
          value: r.run_id,
          label: `Run ${r.run_id.slice(0, 10)}`,
          sublabel: r.intent || 'run',
          badge: r.status,
          badgeTone:
            r.status === 'completed'
              ? ('success' as const)
              : r.status === 'running'
                ? ('neutral' as const)
                : ('warning' as const),
        }))
      : [
          {
            value: activeRunId || '01M9J1FHYWTPMNZD9C9JNCBZGZ',
            label: 'Run 01M9J1FHYW',
            sublabel: '020464',
            badge: 'Ready',
            badgeTone: 'success' as const,
          },
        ]

  return (
    <header className="sticky top-0 z-30 border-b border-[var(--border)] bg-[var(--sidebar)]/95 px-3 py-2.5 backdrop-blur-md sm:px-5">
      <div className="flex w-full flex-wrap items-center justify-between gap-2.5">
        <div className="flex min-w-0 items-center gap-2.5">
          <TactileButton
            size="sm"
            variant="secondary"
            className="lg:hidden"
            aria-label="打开工作台导航"
            onClick={onOpenMobileNav}
          >
            <Menu className="h-3.5 w-3.5" />
            <span>菜单</span>
          </TactileButton>

          <div className="flex items-center gap-2">
            <div
              className="flex h-7 w-7 items-center justify-center rounded-lg text-xs font-bold text-white tabular-mono"
              style={{ background: 'linear-gradient(135deg, var(--primary), var(--chart-2))' }}
            >
              CT
            </div>
            <div className="leading-tight">
              <div className="flex items-center gap-2">
                <span className="text-sm font-semibold tracking-tight text-[var(--fg)]">Cognitrade</span>
                <span className="rounded border border-[color-mix(in_srgb,var(--primary)_30%,transparent)] bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-1.5 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                  v2.0
                </span>
              </div>
              <div className="hidden text-xs text-[var(--muted)] sm:block">AI 闭环量化终端 · 全市场可调度版</div>
            </div>
          </div>

          <div className="ml-2 hidden flex-wrap items-center gap-1.5 border-l border-[var(--border)] pl-3 md:flex">
            <CustomSelect
              id="top-run-select"
              ariaLabel="选择当前追踪 Run"
              value={activeRunId}
              onChange={onSelectRunId}
              options={runOptions}
              triggerClassName="py-1 px-2.5 rounded-full"
            />
            <TactileButton
              size="sm"
              variant="secondary"
              aria-label="打开运行追踪与报告检视"
              title="查看实时 SSE 流与 UZI 报告"
              onClick={onOpenRunInspector}
            >
              <Activity className="h-3.5 w-3.5 text-[var(--primary)]" />
              <span className="hidden sm:inline">追踪 / 报告</span>
            </TactileButton>
            <span className="hidden rounded-full border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_5%,transparent)] px-2.5 py-0.5 text-xs text-[var(--muted)] tabular-mono xl:inline-flex">
              PIT 2026-11-29 · EOD
            </span>
            <span className="hidden rounded-full border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_5%,transparent)] px-2.5 py-0.5 text-xs text-[var(--muted)] 2xl:inline-flex">
              {modelLabel}
            </span>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <TactileButton size="sm" variant="primary" onClick={onOpenNewTask}>
            <Plus className="h-3.5 w-3.5" />
            <span>新建任务</span>
          </TactileButton>

          <TactileButton size="sm" variant="secondary" onClick={onOpenGov}>
            {connectionMode === 'live' ? (
              <Wifi className="h-3.5 w-3.5 text-[var(--success)]" />
            ) : (
              <WifiOff className="h-3.5 w-3.5 text-[var(--warning)]" />
            )}
            <span className="hidden sm:inline">{connectionMode === 'live' ? 'Live API' : '快照模式 · 鉴权'}</span>
          </TactileButton>

          <TactileButton size="sm" variant="secondary" onClick={onToggleReducedMotion} title="切换完整动效与精简模式">
            <Sparkles className={`h-3.5 w-3.5 ${reducedMotion ? 'text-[var(--muted)]' : 'text-[var(--primary)]'}`} />
            <span className="hidden md:inline">{reducedMotion ? '动效: 精简' : '动效: 完整'}</span>
          </TactileButton>

          <TactileButton size="sm" variant="secondary" onClick={onToggleTheme} aria-label="切换明暗主题">
            {theme === 'dark' ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
          </TactileButton>

          <TactileButton size="sm" variant="secondary" onClick={onOpenGov} aria-label="风控与连接治理">
            <Shield className="h-3.5 w-3.5" />
          </TactileButton>

          <TactileButton size="sm" variant="secondary" onClick={onOpenPalette} className="tabular-mono">
            <Search className="h-3.5 w-3.5" />
            <kbd className="rounded bg-[color-mix(in_srgb,var(--fg)_8%,transparent)] px-1.5 py-0.5 text-xs">⌘K</kbd>
          </TactileButton>
        </div>
      </div>
    </header>
  )
}
