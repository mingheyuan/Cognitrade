import { useState } from 'react'
import { FilePlus2 } from 'lucide-react'
import { INVESTOR_PANEL_12 } from '../../data/seedData'
import type {
  HoldingItem,
  ResearchSubTab,
  UziFactorCatalogItem,
  UziFactorsResponse,
} from '../../types/quant'
import { UziDimensionsChart } from '../charts/UziDimensionsChart'
import { QuantFactorsPanel } from './QuantFactorsPanel'
import { StaggerGroup, StaggerItem } from '../motion/MotionPrimitives'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

interface UziResearchDeskProps {
  holdings: HoldingItem[]
  selectedCode: string
  onSelectCode: (code: string) => void
  onOpenDraft: (code: string) => void
  uziFactors?: UziFactorsResponse
  factorCatalog?: UziFactorCatalogItem[]
  connectionMode: 'live' | 'snapshot'
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

const SUBTAB_OPTIONS = [
  { value: 'dim22' as const, label: '22维量化' },
  { value: 'factors' as const, label: '量化因子矩阵' },
  { value: 'qual6' as const, label: '6维定性' },
  { value: 'panel12' as const, label: '12人圆桌' },
  { value: 'evidence' as const, label: 'Evidence & Prompt' },
]

export function UziResearchDesk({
  holdings,
  selectedCode,
  onSelectCode,
  onOpenDraft,
  uziFactors,
  factorCatalog,
  connectionMode,
  theme,
  reducedMotion,
}: UziResearchDeskProps) {
  const [subTab, setSubTab] = useState<ResearchSubTab>('dim22')
  const h = holdings.find((item) => item.code === selectedCode) || holdings[0]

  const hasWarn = h.sourceGaps.length > 0 || h.criticalCount > 0

  return (
    <StaggerGroup className="space-y-5">
      <StaggerItem className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg font-bold tracking-tight text-[var(--fg)] sm:text-xl">
              03 · UZI 22+6+12 深度投研工作台
            </h1>
            <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs font-medium text-[var(--primary)] tabular-mono">
              {h.code} {h.name}
            </span>
          </div>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            22 维量化因子 · 6 维定性评估 · 12 位投资人圆桌投票与 Prompt 证据审计
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <CustomSelect
            id="res-ticker-select"
            ariaLabel="选择研究标的"
            value={h.code}
            onChange={onSelectCode}
            className="min-w-[230px]"
            options={holdings.map((item) => ({
              value: item.code,
              label: item.code,
              sublabel: item.name,
              badge: `UZI ${item.uziScore.toFixed(1)}`,
              badgeTone: item.auditLevel === 'ok' ? 'success' : 'warning',
            }))}
          />

          <TactileButton variant="primary" onClick={() => onOpenDraft(h.code)}>
            <FilePlus2 className="h-3.5 w-3.5" />
            <span>基于研究结论生成草稿单</span>
          </TactileButton>
        </div>
      </StaggerItem>

      <StaggerItem className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">UZI 综合得分</div>
          <div className="mt-1 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={h.uziScore} decimals={1} />
          </div>
          <div className={`mt-1 text-xs ${h.auditLevel === 'ok' ? 'text-[var(--success)]' : 'text-[var(--warning)] font-medium'}`}>
            {h.auditStatus}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">建议买点区间 (Buy Zone)</div>
          <div className="mt-1.5 text-base font-bold text-[var(--fg)] tabular-mono">
            ¥{h.buyZone[0]} ~ ¥{h.buyZone[2]}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            中枢 ¥{h.buyZone[1]} · 上限警戒 ¥{h.buyZone[3]}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">Prompt 证据体量</div>
          <div className="mt-1 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={h.promptChars} decimals={0} />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">字符 · PIT 多源研报归档</div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">12 人圆桌共识</div>
          <div className="mt-1 text-2xl font-bold text-[var(--success)] tabular-mono">
            {h.panelVote[0]} / 12 看多
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            {h.panelVote[1]} 观望 · {h.panelVote[2]} 分歧提示
          </div>
        </SpotlightCard>
      </StaggerItem>

      <StaggerItem className="linear-surface space-y-4 rounded-2xl p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <SegmentedTabs
            id="res-subtabs"
            options={SUBTAB_OPTIONS}
            value={subTab}
            onChange={setSubTab}
            ariaLabel="研究档案维度切换"
          />
          {hasWarn && (
            <span className="rounded-lg border border-[color-mix(in_srgb,var(--warning)_32%,transparent)] bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2.5 py-1 text-xs font-medium text-[var(--warning)]">
              {h.sourceGaps.length > 0
                ? `字段缺口: ${h.sourceGaps.join(', ')}`
                : `审计告警: ${h.criticalCount} Critical`}
            </span>
          )}
        </div>

        {subTab === 'dim22' && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--muted)]">
              <span>22 个标准化量化维度按 4 大投研支柱分组呈现 · 低对比静谧矩阵 + 雷达轮廓</span>
              <span className="tabular-mono">4-Pillar Matrix</span>
            </div>
            <UziDimensionsChart holding={h} theme={theme} reducedMotion={reducedMotion} />
          </div>
        )}

        {subTab === 'factors' && (
          <QuantFactorsPanel
            uziFactors={uziFactors}
            factorCatalog={factorCatalog}
            holdings={holdings}
            selectedCode={h.code}
            onSelectCode={onSelectCode}
            connectionMode={connectionMode}
          />
        )}

        {subTab === 'qual6' && (
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
            {h.qual6.map((q) => (
              <div
                key={q.title}
                className="space-y-1.5 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] p-3"
              >
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold text-[var(--fg)]">{q.title}</span>
                  <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                    {q.score}分
                  </span>
                </div>
                <p className="text-xs leading-relaxed text-[var(--muted)]">{q.note}</p>
              </div>
            ))}
          </div>
        )}

        {subTab === 'panel12' && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {INVESTOR_PANEL_12.map((inv, idx) => {
              const bullCutoff = h.panelVote[0]
              const holdCutoff = bullCutoff + h.panelVote[1]
              const stance = idx < bullCutoff ? '看多' : idx < holdCutoff ? '观望' : '分歧'
              const badgeCls =
                stance === '看多'
                  ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                  : stance === '观望'
                    ? 'bg-[color-mix(in_srgb,var(--fg)_7%,transparent)] text-[var(--muted)]'
                    : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
              return (
                <div key={inv.name} className="space-y-1 rounded-xl border border-[var(--border)] p-3">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-semibold text-[var(--fg)]">{inv.name}</span>
                    <span className={`rounded px-1.5 py-0.5 text-xs ${badgeCls}`}>{stance}</span>
                  </div>
                  <p className="text-xs text-[var(--muted)]">{inv.note}</p>
                </div>
              )
            })}
          </div>
        )}

        {subTab === 'evidence' && (
          <div className="space-y-2 rounded-xl border border-[var(--border)] p-3.5 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-[var(--fg)]">
                Prompt 上下文证据摘要 · {h.code} {h.name}
              </span>
              <span className="rounded border border-[var(--border)] px-2 py-0.5 text-[var(--muted)] tabular-mono">
                {h.promptChars.toLocaleString()} chars
              </span>
            </div>
            <p className="leading-relaxed text-[var(--muted)]">
              该标的研究包已锁定 PIT 锚点 <span className="text-[var(--fg)] tabular-mono">2026-11-29 EOD</span>
              ，整合近 8 个季度财务报表、机构调研纪要、产业链景气指标及 22 维标准化矩阵。
              {h.sourceGaps.length > 0 ? (
                <span className="font-medium text-[var(--warning)]">
                  {' '}
                  注意：{h.sourceGaps.join(' 与 ')} 字段当前标记为 source_gap，生成草稿委托时将强制要求人工勾选风险确认。
                </span>
              ) : (
                ' 全部维度均已完成归档校验。'
              )}
            </p>
          </div>
        )}
      </StaggerItem>
    </StaggerGroup>
  )
}
