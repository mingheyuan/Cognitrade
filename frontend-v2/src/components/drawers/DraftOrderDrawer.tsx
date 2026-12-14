import { useEffect, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { CheckCircle2, ShieldAlert, X } from 'lucide-react'
import { toast } from 'sonner'
import type { DraftOrderInput, HoldingItem } from '../../types/quant'
import { RollingNumber } from '../motion/RollingNumber'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'

interface DraftOrderDrawerProps {
  open: boolean
  holding: HoldingItem | null
  equity: number
  cash: number
  onClose: () => void
  onSaveToDesk: (draft: DraftOrderInput) => void
  onConfirmSubmit: (payload: {
    code: string
    name: string
    side: 'BUY' | 'SELL'
    qty: number
    price: number
    source: string
  }) => Promise<void>
}

export function DraftOrderDrawer({
  open,
  holding,
  equity,
  cash,
  onClose,
  onSaveToDesk,
  onConfirmSubmit,
}: DraftOrderDrawerProps) {
  const [priceStr, setPriceStr] = useState('')
  const [qtyStr, setQtyStr] = useState('')
  const [overrideChecked, setOverrideChecked] = useState(false)
  const [submitState, setSubmitState] = useState<ButtonMorphState>('idle')

  useEffect(() => {
    if (!holding || !open) return
    setPriceStr(holding.price.toFixed(2))
    setQtyStr(String(holding.suggestedQty))
    setOverrideChecked(false)
    setSubmitState('idle')
  }, [holding, open])

  if (!holding) return null

  const price = Math.max(0.01, parseFloat(priceStr) || holding.price)
  const qty = Math.max(100, parseInt(qtyStr, 10) || 100)
  const notional = price * qty
  const deltaWeight = (notional / Math.max(1, equity)) * 100
  const postWeight =
    holding.side === 'BUY' ? holding.weight + deltaWeight : Math.max(0, holding.weight - deltaWeight)

  const capOk = postWeight <= 12.0
  const cashOk = holding.side === 'SELL' || notional <= cash
  const lotOk = qty >= 100 && qty % 100 === 0
  const researchClean = holding.criticalCount === 0 && holding.sourceGaps.length === 0
  const needsOverride = !researchClean
  const canSubmit = capOk && cashOk && lotOk && (!needsOverride || overrideChecked)

  const checks = [
    {
      label: '1. 单票仓位上限校验 (≤ 12.0%)',
      ok: capOk,
      detail: `执行后 ${postWeight.toFixed(2)}%`,
    },
    {
      label: '2. PIT 时效与可用购买力校验',
      ok: cashOk && lotOk,
      detail: !lotOk ? '须为 100 股整手' : cashOk ? '资金与涨跌停板校验通过' : '超出可用现金',
    },
    {
      label: '3. UZI 研究完整度与 Critical 审计',
      ok: researchClean,
      detail: researchClean
        ? '0 Critical · 无缺口'
        : holding.sourceGaps.length > 0
          ? `缺口: ${holding.sourceGaps.join(', ')}`
          : `${holding.criticalCount} Critical`,
    },
  ]

  const handleConfirm = async () => {
    if (!canSubmit || submitState !== 'idle') return
    setSubmitState('loading')
    try {
      await onConfirmSubmit({
        code: holding.code,
        name: holding.name,
        side: holding.side,
        qty,
        price,
        source: researchClean ? 'AI 草稿 · 人工确认 #ZJM' : 'AI 草稿 · 人工覆盖风险确认',
      })
      setSubmitState('success')
      window.setTimeout(() => {
        onClose()
        setSubmitState('idle')
      }, 420)
    } catch (err) {
      setSubmitState('idle')
      toast.error('提交委托失败', {
        description: err instanceof Error ? err.message : '请检查 VeighNa 仿真通道或鉴权令牌',
      })
    }
  }

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.2 }}
          onClick={onClose}
          className="fixed inset-0 z-50 flex justify-end bg-black/55 backdrop-blur-sm"
        >
          <motion.aside
            role="dialog"
            aria-modal="true"
            aria-label="AI 草稿委托人工确认抽屉"
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'spring', stiffness: 360, damping: 36 }}
            onClick={(e) => e.stopPropagation()}
            className="flex h-full w-full max-w-lg flex-col justify-between overflow-y-auto border-l border-[var(--card-border)] bg-[var(--card)] p-5 shadow-2xl"
          >
            <div className="space-y-4">
              <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                      AI 草稿委托
                    </span>
                    <span className="rounded bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--warning)]">
                      人工复核门禁
                    </span>
                  </div>
                  <h2 className="mt-1.5 text-base font-bold text-[var(--fg)]">AI 草稿委托人工确认抽屉</h2>
                  <p className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">
                    Run 01M9J1FHYW · PIT 2026-11-29 EOD
                  </p>
                </div>

                <TactileButton size="sm" variant="secondary" onClick={onClose}>
                  <X className="h-3.5 w-3.5" />
                  <span>Esc</span>
                </TactileButton>
              </div>

              <SpotlightCard beam contentClassName="space-y-2 p-3.5">
                <div className="flex items-center justify-between">
                  <div>
                    <span className="text-sm font-bold text-[var(--fg)] tabular-mono">{holding.code}</span>
                    <span className="ml-1.5 text-sm font-semibold text-[var(--fg)]">{holding.name}</span>
                  </div>
                  <span
                    className={`rounded px-2 py-0.5 text-xs tabular-mono ${
                      holding.auditLevel === 'ok'
                        ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                        : 'bg-[color-mix(in_srgb,var(--warning)_14%,transparent)] text-[var(--warning)]'
                    }`}
                  >
                    UZI {holding.uziScore.toFixed(1)}
                  </span>
                </div>
                <div className="grid grid-cols-2 gap-2 text-xs text-[var(--muted)]">
                  <div>
                    Buy Zone:{' '}
                    <span className="text-[var(--fg)] tabular-mono">
                      ¥{holding.buyZone[0]}~¥{holding.buyZone[2]}
                    </span>
                  </div>
                  <div>
                    当前权重: <span className="text-[var(--fg)] tabular-mono">{holding.weight.toFixed(2)}%</span>
                  </div>
                </div>
                <div className="border-t border-[var(--border)] pt-1.5 text-xs text-[var(--muted)]">
                  信号依据：{holding.signalTag} · 证据 {holding.promptChars.toLocaleString()} 字
                </div>
              </SpotlightCard>

              <div className="linear-surface space-y-3 rounded-2xl p-3.5">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold text-[var(--fg)]">委托参数微调 (Editable Draft)</span>
                  <span
                    className={`rounded px-2 py-0.5 text-xs tabular-mono ${
                      holding.side === 'BUY'
                        ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                        : 'bg-[color-mix(in_srgb,var(--error)_14%,transparent)] text-[var(--error)]'
                    }`}
                  >
                    {holding.side === 'BUY' ? 'BUY 买入建议' : 'SELL 减仓建议'}
                  </span>
                </div>

                <div className="grid grid-cols-2 gap-3 text-xs">
                  <div>
                    <label htmlFor="draft-price-input" className="mb-1 block text-[var(--muted)]">
                      建议限价 (CNY)
                    </label>
                    <input
                      id="draft-price-input"
                      type="number"
                      step="0.01"
                      value={priceStr}
                      onChange={(e) => setPriceStr(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-sm text-[var(--fg)] tabular-mono outline-none"
                    />
                  </div>
                  <div>
                    <label htmlFor="draft-qty-input" className="mb-1 block text-[var(--muted)]">
                      委托股数 (100股/手)
                    </label>
                    <input
                      id="draft-qty-input"
                      type="number"
                      step="100"
                      min="100"
                      value={qtyStr}
                      onChange={(e) => setQtyStr(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-sm text-[var(--fg)] tabular-mono outline-none"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-2 pt-1 text-xs">
                  <div className="rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] p-2.5">
                    <div className="text-[var(--muted)]">预估委托金额</div>
                    <div className="mt-0.5 text-sm font-bold text-[var(--fg)]">
                      <RollingNumber value={notional} prefix="¥" decimals={2} />
                    </div>
                  </div>
                  <div className="rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] p-2.5">
                    <div className="text-[var(--muted)]">执行后预估权重</div>
                    <div className="mt-0.5 text-sm font-bold text-[var(--primary)]">
                      <RollingNumber value={postWeight} suffix="%" decimals={2} />
                    </div>
                  </div>
                </div>
              </div>

              <div className="linear-surface space-y-2.5 rounded-2xl p-3.5">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold text-[var(--fg)]">Pre-Trade Risk Guard · 3 项前置校验</span>
                  <span
                    className={`text-xs tabular-mono ${
                      canSubmit ? 'text-[var(--success)]' : 'text-[var(--warning)]'
                    }`}
                  >
                    {needsOverride && !overrideChecked ? '需勾选风险覆盖确认' : canSubmit ? '3/3 Ready' : '待调降参数'}
                  </span>
                </div>

                <div className="space-y-2 text-xs">
                  {checks.map((c) => (
                    <div
                      key={c.label}
                      className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] px-2.5 py-1.5"
                    >
                      <span className="text-[var(--fg)]">{c.label}</span>
                      <span
                        className={`tabular-mono ${
                          c.ok ? 'text-[var(--success)]' : 'font-semibold text-[var(--warning)]'
                        }`}
                      >
                        {c.ok ? 'PASS' : 'WARN'} · {c.detail}
                      </span>
                    </div>
                  ))}
                </div>

                {needsOverride && (
                  <label className="mt-2 flex cursor-pointer items-start gap-2.5 rounded-xl border border-[color-mix(in_srgb,var(--warning)_42%,transparent)] bg-[color-mix(in_srgb,var(--warning)_11%,transparent)] p-3 text-xs leading-relaxed text-[var(--fg)]">
                    <input
                      type="checkbox"
                      checked={overrideChecked}
                      onChange={(e) => setOverrideChecked(e.target.checked)}
                      className="mt-0.5 h-4 w-4 accent-[var(--warning)]"
                    />
                    <span>
                      <ShieldAlert className="mr-1 inline h-3.5 w-3.5 text-[var(--warning)]" />
                      {holding.sourceGaps.length > 0
                        ? `人工风控确认：${holding.code} 在 ${holding.sourceGaps.join('、')} 维度存在 source_gap，勾选确认后方可解禁提交。`
                        : `人工风控确认：${holding.code} 存在 ${holding.criticalCount} 项 Critical 审计提示，勾选确认后方可解禁提交。`}
                    </span>
                  </label>
                )}
              </div>
            </div>

            <div className="mt-4 space-y-2 border-t border-[var(--border)] pt-4">
              <TactileButton
                variant="primary"
                className="w-full py-2.5 font-semibold"
                disabled={!canSubmit}
                morphState={submitState}
                loadingLabel="写入 VeighNa 委托簿..."
                successLabel="已提交撮合"
                onClick={handleConfirm}
              >
                <CheckCircle2 className="h-4 w-4" />
                <span>人工确认 · 提交至 VeighNa 委托簿</span>
              </TactileButton>

              <TactileButton
                variant="secondary"
                className="w-full py-2"
                onClick={() => {
                  onSaveToDesk({
                    code: holding.code,
                    side: holding.side,
                    price,
                    qty,
                  })
                  onClose()
                }}
              >
                保存至交易台继续微调
              </TactileButton>
            </div>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
