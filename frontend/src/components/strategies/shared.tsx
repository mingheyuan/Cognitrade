import { BadgeCheck, Check, LoaderCircle, type LucideIcon } from 'lucide-react'
import { motion } from 'motion/react'
import { type ReactNode, useState } from 'react'
import { createPortal } from 'react-dom'
import type { StrategyDocument, StrategyRecord, TradeSignal } from '../../strategy-contracts'
import { isReportConditionsDocument } from '../../strategy-contracts'
import { SPRING_SMOOTH } from '../motion/motion-config'
import { factorLabel, formatPercent, formatScore } from './helpers'

export function PublishReview({
  detail,
  document,
  busy,
  onCancel,
  onPublish,
}: {
  detail: StrategyRecord
  document: StrategyDocument
  busy: boolean
  onCancel: () => void
  onPublish: () => void
}) {
  if (isReportConditionsDocument(document)) {
    return createPortal(
      <div className="strategy-modal-backdrop" role="presentation">
        <motion.section
          className="strategy-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="publish-review-title"
          initial={{ opacity: 0, y: -12, scale: 0.96 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          transition={SPRING_SMOOTH}
        >
          <header><h2 id="publish-review-title">确认发布不可变版本</h2><button className="secondary-button" onClick={onCancel}>取消</button></header>
          <div className="publish-review-grid">
            <article><strong>策略</strong><span>{detail.name}</span><small>V2 · 原生报告条件回放</small></article>
            <article><strong>原生来源</strong><code>{document.report_signal.source}</code><small>{document.pins.uzi_source_commit}</small></article>
            <article><strong>交易约定</strong><span>披露权重首批 50% · 有效 3 个交易日</span><small>收盘触发、次日开盘 · 单票上限 {document.execution.max_single_stock_pct}%</small></article>
            <article><strong>报告输入</strong><span>{document.report_inputs.research_profile} · 前 {document.report_inputs.top_n} 只持仓</span><small>冻结数据 · 完整 Agent · 仅持仓组合</small></article>
          </div>
          <details><summary>查看完整发布合同</summary><pre>{JSON.stringify(document, null, 2)}</pre></details>
          <footer><button className="primary-button" onClick={onPublish} disabled={busy}><BadgeCheck size={14} />确认发布</button></footer>
        </motion.section>
      </div>,
      window.document.body,
    )
  }

  return createPortal(
    <div className="strategy-modal-backdrop" role="presentation">
      <motion.section
        className="strategy-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="publish-review-title"
        initial={{ opacity: 0, y: -12, scale: 0.96 }}
        animate={{ opacity: 1, y: 0, scale: 1 }}
        transition={SPRING_SMOOTH}
      >
        <header>
          <div>
            <span className="section-kicker">CONTROLLED PUBLISH</span>
            <h2 id="publish-review-title">确认发布不可变版本</h2>
            <p>发布后该快照不可编辑或删除；已有 Assignment 在下一交易日切换。</p>
          </div>
          <button className="secondary-button" onClick={onCancel}>取消</button>
        </header>
        <div className="publish-review-grid">
          <article><strong>策略</strong><span>{detail.name}</span><small>draft revision {detail.draft_revision}</small></article>
          <article><strong>复合权重</strong><span>{Object.values(document.fund_composite).map((value) => `${value * 100}%`).join(' / ')}</span><small>缺失不重分配</small></article>
          <article><strong>质量门</strong><span>coverage {(document.quality_gates.minimum_coverage * 100).toFixed(0)}%–{(document.quality_gates.normal_coverage * 100).toFixed(0)}%</span><small>PIT 强制 · 持仓 UZI 强制</small></article>
          <article><strong>信号</strong><span>买入 {document.signal_thresholds.buy} · 观察 {document.signal_thresholds.watch}</span><small>沿用 {document.signal_thresholds.missing_report_carry_days} 个交易日</small></article>
          <article><strong>技术执行</strong><span>MA {document.execution.fast_period}/{document.execution.slow_period}</span><small>单票上限 {document.execution.max_single_stock_pct}%</small></article>
          <article><strong>基金建仓</strong><span>上限 {Number(document.asset_execution.otc_fund.max_position_pct ?? 100)}% · 单批 {Number(document.asset_execution.otc_fund.entry_tranche_pct ?? 100)}%</span><small>最多 {Number(document.asset_execution.otc_fund.max_entry_tranches ?? 1)} 次 · 间隔 {Number(document.asset_execution.otc_fund.minimum_entry_interval_days ?? 0)} 个估值日</small></article>
          <article><strong>数据 Pin</strong><span>UZI {document.pins.uzi_methodology_version}</span><small>{document.pins.model_id} · {document.pins.factor_extractor_version}</small></article>
        </div>
        <details><summary>查看完整发布合同</summary><pre>{JSON.stringify(document, null, 2)}</pre></details>
        <footer><button className="primary-button" onClick={onPublish} disabled={busy}>{busy ? <LoaderCircle className="is-spinning" size={14} /> : <BadgeCheck size={14} />}确认发布</button></footer>
      </motion.section>
    </div>,
    window.document.body,
  )
}

export function AssetFeeEditor<T extends StrategyDocument>({
  document,
  disabled,
  mutate,
}: {
  document: T
  disabled: boolean
  mutate: (fn: (next: T) => void) => void
}) {
  const fields: Array<{ group: keyof StrategyDocument['asset_execution']; key: string; label: string }> = [
    { group: 'stock', key: 'commission_rate', label: '股票佣金率' },
    { group: 'stock', key: 'minimum_commission', label: '股票最低佣金' },
    { group: 'stock', key: 'stamp_duty_rate', label: '股票印花税率' },
    { group: 'exchange_fund', key: 'commission_rate', label: '场内基金佣金率' },
    { group: 'exchange_fund', key: 'minimum_commission', label: '场内最低佣金' },
    { group: 'otc_fund', key: 'subscription_fee_rate_fallback', label: '场外申购费兜底' },
    { group: 'otc_fund', key: 'redemption_fee_rate_fallback', label: '场外赎回费兜底' },
  ]
  return (
    <div className="strategy-form-grid is-four">
      {fields.map((field) => (
        <NumberField
          key={`${field.group}-${field.key}`}
          label={field.label}
          value={Number(document.asset_execution[field.group][field.key] || 0)}
          min={0}
          max={100}
          step="any"
          disabled={disabled}
          onChange={(value) => mutate((next) => { next.asset_execution[field.group][field.key] = value })}
        />
      ))}
    </div>
  )
}

export function AdvancedDocumentEditor({
  document,
  onReplace,
}: {
  document: StrategyDocument
  onReplace: (value: StrategyDocument) => void
}) {
  const [raw, setRaw] = useState(() => JSON.stringify(document, null, 2))
  const [error, setError] = useState('')
  return (
    <details
      className="strategy-advanced-editor"
      onToggle={(event) => {
        if ((event.currentTarget as HTMLDetailsElement).open) setRaw(JSON.stringify(document, null, 2))
      }}
    >
      <summary>高级：编辑完整 JSON 合同</summary>
      <textarea aria-label="完整策略 JSON" value={raw} onChange={(event) => setRaw(event.target.value)} />
      <div>
        {error && <span>{error}</span>}
        <button
          className="secondary-button"
          onClick={() => {
            try {
              const parsed = JSON.parse(raw) as StrategyDocument
              setError('')
              onReplace(parsed)
            } catch (value) {
              setError(value instanceof Error ? value.message : 'JSON 无效')
            }
          }}
        >
          <Check size={13} />应用 JSON
        </button>
      </div>
    </details>
  )
}

export function SignalTable({ signals }: { signals: TradeSignal[] }) {
  return (
    <div className="strategy-signal-table">
      <table>
        <thead>
          <tr><th>层级/标的</th><th>状态 / 原生评级</th><th>分数 / 报告价位</th><th>coverage</th><th>confidence</th><th>来源</th></tr>
        </thead>
        <tbody>
          {signals.map((row) => (
            <tr key={row.id || `${row.kind}-${row.subject_code}`}>
              <td><strong>{row.kind === 'fund' ? '基金' : '个股'} · {row.subject_code}</strong><small>{row.as_of_date}</small></td>
              <td>
                <span className={`signal-state is-${row.state.toLowerCase()}`}>{row.state}</span>
                {row.execution_plan && <small>{row.execution_plan.native_verdict_label || row.execution_plan.native_verdict || '原生评级缺失'}</small>}
              </td>
              <td>
                {row.execution_plan ? (
                  <>
                    <strong>入场 {formatScore(row.execution_plan.prices.entry)} · 止损 {formatScore(row.execution_plan.prices.stop)} · 目标 {formatScore(row.execution_plan.prices.target)}</strong>
                    <small>{row.execution_plan.executable ? row.execution_plan.entry_permitted ? '原生允许条件入场' : '原生无新入场信号' : '报告条件不可执行'}</small>
                    <small>{row.execution_plan.errors.join('；')}</small>
                  </>
                ) : (
                  <>{formatScore(row.score_lower_bound)}–{formatScore(row.score_upper_bound)}</>
                )}
              </td>
              <td>{formatPercent(row.coverage)}</td>
              <td>{formatPercent(row.confidence)}</td>
              <td>
                <code>{row.source_report_set_id}</code>
                {row.execution_plan && (
                  <>
                    <small>r{row.execution_plan.source_report_revision} · {row.execution_plan.source_field}</small>
                    <code>{row.execution_plan.source_artifact_id}</code>
                    <small>{row.execution_plan.source_content_hash}</small>
                  </>
                )}
              </td>
            </tr>
          ))}
          {!signals.length && <tr><td colSpan={6}>选择真实日报后预演；这里不会生成演示信号。</td></tr>}
        </tbody>
      </table>
    </div>
  )
}

export function RuleSection({
  index,
  title,
  description,
  children,
}: {
  index: string
  title: string
  description: string
  children: ReactNode
}) {
  return (
    <section className="strategy-rule-section">
      <header><span>{index}</span><div><h3>{title}</h3><p>{description}</p></div></header>
      {children}
    </section>
  )
}

export function PanelTitle({
  kicker,
  title,
  description,
}: {
  kicker: string
  title: string
  description: string
}) {
  return <header className="strategy-panel-title"><div><span className="section-kicker">{kicker}</span><h3>{title}</h3><p>{description}</p></div></header>
}

export function Field({ label, wide, children }: { label: string; wide?: boolean; children: ReactNode }) {
  return <label className={`strategy-field ${wide ? 'is-wide' : ''}`}><span>{label}</span>{children}</label>
}

export function NumberField({
  label,
  value,
  min,
  max,
  step = 1,
  disabled = false,
  onChange,
}: {
  label: string
  value: number
  min: number
  max: number
  step?: number | 'any'
  disabled?: boolean
  onChange: (value: number) => void
}) {
  return (
    <Field label={label}>
      <input type="number" value={value} min={min} max={max} step={step} disabled={disabled} onChange={(event) => onChange(Number(event.target.value))} />
    </Field>
  )
}

export function PercentField({
  label,
  value,
  disabled,
  onChange,
}: {
  label: string
  value: number
  disabled: boolean
  onChange: (value: number) => void
}) {
  return (
    <Field label={label}>
      <div className="strategy-percent-input">
        <input type="number" min="0" max="100" step="1" value={Number((value * 100).toFixed(4))} disabled={disabled} onChange={(event) => onChange(Number(event.target.value) / 100)} />
        <span>%</span>
      </div>
    </Field>
  )
}

export function CheckField({
  label,
  checked,
  disabled = false,
  onChange = () => undefined,
}: {
  label: string
  checked: boolean
  disabled?: boolean
  onChange?: (value: boolean) => void
}) {
  return (
    <label className="strategy-check-field">
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
      <span><i><Check size={10} /></i>{label}</span>
    </label>
  )
}

export function FactorGroup({
  title,
  weights,
  disabled,
  onChange,
}: {
  title: string
  weights: Record<string, number>
  disabled: boolean
  onChange: (key: string, value: number) => void
}) {
  const total = Object.values(weights).reduce((sum, value) => sum + value, 0)
  return (
    <section className="strategy-factor-group">
      <header>
        <strong>{title}</strong>
        <span className={Math.abs(total - 1) < 0.0001 ? 'is-valid' : 'is-invalid'}>{(total * 100).toFixed(0)}%</span>
      </header>
      {Object.entries(weights).map(([key, value]) => (
        <label key={key}>
          <code>{factorLabel(key)}</code>
          <div className="strategy-percent-input">
            <input type="number" min="0" max="100" value={Number((value * 100).toFixed(4))} disabled={disabled} onChange={(event) => onChange(key, Number(event.target.value) / 100)} />
            <span>%</span>
          </div>
        </label>
      ))}
    </section>
  )
}

export function EmptyPanel({ icon: Icon, title, text }: { icon: LucideIcon; title: string; text: string }) {
  return <div className="strategy-empty-panel"><Icon size={24} /><strong>{title}</strong><p>{text}</p></div>
}
