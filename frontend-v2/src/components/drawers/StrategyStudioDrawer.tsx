import { useEffect, useMemo, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { Archive, ChevronDown, ChevronRight, Copy, GitCompare, Plus, Rocket, Save, Trash2, X } from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import type { BacktestMode, StrategyRecord, StrategyVersionRecord, UziFactorCatalogItem } from '../../types/quant'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

const DEFAULT_UZI_FACTORS: Array<{ key: string; label: string }> = [
  { key: 'uzi_overall_score', label: 'UZI 综合评分' },
  { key: 'uzi_fundamental_score', label: '基本面总分' },
  { key: 'uzi_panel_consensus', label: '51评委加权共识' },
  { key: 'uzi_panel_net_sentiment', label: '多空净情绪' },
  { key: 'uzi_panel_bullish_ratio', label: '看多评委占比' },
  { key: 'uzi_panel_active_ratio', label: '有效投票评委占比' },
]

interface FactorRuleForm {
  factor_id: string
  op: '>=' | '>' | '<=' | '<'
  threshold: number
}

interface FactorPolicyForm {
  mode: 'native_verdict' | 'factor_all' | 'native_or_factor'
  rules: FactorRuleForm[]
  min_active_panel_ratio: number
  entry_price_mode: 'battle_plan_entry' | 'next_open_market'
}

interface StrategyStudioDrawerProps {
  open: boolean
  strategyId: string | null
  strategies: StrategyRecord[]
  connectionMode: 'live' | 'snapshot'
  onClose: () => void
  onChanged: (nextStrategyId?: string) => void
}

type StudioTab = 'draft' | 'versions' | 'create'

const STUDIO_TABS = [
  { value: 'draft' as const, label: '草稿编辑 & 发布' },
  { value: 'versions' as const, label: '版本历史 & Diff' },
  { value: 'create' as const, label: '新建 / 克隆策略' },
]

const V2_MODES = [
  { value: 'holdings_portfolio', label: '持仓穿透' },
  { value: 'single_stock', label: '单股回测' },
] as const

const SAMPLE_DOC = JSON.stringify(
  {
    metadata: { schema_version: '2' },
    report_inputs: { research_profile: 'medium', enabled_backtest_modes: ['holdings_portfolio'] },
    execution: { max_single_stock_pct: 20 },
  },
  null,
  2,
)

export function StrategyStudioDrawer({
  open,
  strategyId,
  strategies,
  connectionMode,
  onClose,
  onChanged,
}: StrategyStudioDrawerProps) {
  const [tab, setTab] = useState<StudioTab>('draft')
  const [saveState, setSaveState] = useState<ButtonMorphState>('idle')
  const [pubState, setPubState] = useState<ButtonMorphState>('idle')

  // Draft editor state
  const [draftName, setDraftName] = useState('')
  const [draftRevision, setDraftRevision] = useState(0)
  const [draftJson, setDraftJson] = useState(SAMPLE_DOC)
  const [lifecycle, setLifecycle] = useState('published')

  // Versions & Diff state
  const [versions, setVersions] = useState<StrategyVersionRecord[]>([])
  const [fromVerId, setFromVerId] = useState('')
  const [toVerId, setToVerId] = useState('')
  const [diffResult, setDiffResult] = useState<string>('')

  // Create / Clone state
  const [newName, setNewName] = useState('')
  const [newDesc, setNewDesc] = useState('基于 UZI 22+6+12 与行业景气共振的量化选股策略')
  const [templateId, setTemplateId] = useState('')

  // Factor entry policy panel state (for V2 strategy drafts)
  const [factorCatalog, setFactorCatalog] = useState<UziFactorCatalogItem[]>([])
  const [factorPanelOpen, setFactorPanelOpen] = useState(true)

  const parsedDraft = useMemo(() => {
    try {
      const obj = JSON.parse(draftJson)
      return obj && typeof obj === 'object' ? (obj as Record<string, unknown>) : null
    } catch {
      return null
    }
  }, [draftJson])

  const isV2Draft = useMemo(() => {
    const meta = parsedDraft?.metadata as Record<string, unknown> | undefined
    return meta?.schema_version === '2'
  }, [parsedDraft])

  const reportInputs = parsedDraft?.report_inputs as { enabled_backtest_modes?: BacktestMode[] } | undefined
  const enabledModes = reportInputs?.enabled_backtest_modes ?? ['holdings_portfolio']
  const execution = parsedDraft?.execution as { max_single_stock_pct?: number } | undefined

  const toggleMode = (mode: BacktestMode, checked: boolean) => {
    const modes = checked ? [...enabledModes, mode] : enabledModes.filter((m) => m !== mode)
    setDraftJson(JSON.stringify({
      ...parsedDraft,
      report_inputs: { ...reportInputs, enabled_backtest_modes: modes },
    }, null, 2))
  }

  const factorPolicy: FactorPolicyForm = useMemo(() => {
    const rs = (parsedDraft?.report_signal as Record<string, unknown> | undefined) ?? {}
    const fe = (rs.factor_entry as Record<string, unknown> | undefined) ?? {}
    const mode = (fe.mode as FactorPolicyForm['mode']) || 'native_verdict'
    const rawRules = Array.isArray(fe.rules) ? fe.rules : []
    const rules: FactorRuleForm[] = rawRules
      .filter((r): r is Record<string, unknown> => Boolean(r && typeof r === 'object'))
      .map((r) => ({
        factor_id: String(r.factor_id || 'uzi_overall_score'),
        op: (['>=', '>', '<=', '<'].includes(String(r.op)) ? String(r.op) : '>=') as FactorRuleForm['op'],
        threshold: typeof r.threshold === 'number' ? r.threshold : Number(r.threshold ?? 60),
      }))
    return {
      mode,
      rules,
      min_active_panel_ratio:
        typeof fe.min_active_panel_ratio === 'number' ? fe.min_active_panel_ratio : 60,
      entry_price_mode:
        fe.entry_price_mode === 'next_open_market' ? 'next_open_market' : 'battle_plan_entry',
    }
  }, [parsedDraft])

  const factorOptions = useMemo(() => {
    const uziItems = factorCatalog.filter((c) => c.group.startsWith('uzi_'))
    return uziItems.length > 0
      ? uziItems.map((c) => ({ key: c.key, label: `${c.label} (${c.key})` }))
      : DEFAULT_UZI_FACTORS.map((c) => ({ key: c.key, label: `${c.label} (${c.key})` }))
  }, [factorCatalog])

  const updateFactorPolicy = (next: FactorPolicyForm) => {
    if (!parsedDraft) return
    const cloned: Record<string, unknown> = structuredClone(parsedDraft)
    const rs =
      cloned.report_signal && typeof cloned.report_signal === 'object'
        ? { ...(cloned.report_signal as Record<string, unknown>) }
        : {}
    if (next.mode === 'native_verdict') {
      delete rs.factor_entry
    } else {
      const nextRules =
        next.rules.length > 0
          ? next.rules
          : [{ factor_id: 'uzi_overall_score', op: '>=' as const, threshold: 60 }]
      rs.factor_entry = {
        mode: next.mode,
        rules: nextRules,
        min_active_panel_ratio: next.min_active_panel_ratio,
        entry_price_mode: next.entry_price_mode,
      }
    }
    cloned.report_signal = rs
    setDraftJson(JSON.stringify(cloned, null, 2))
  }

  const activeStrategy = strategies.find((s) => s.id === strategyId) || strategies[0]
  const effectiveId = strategyId || activeStrategy?.id || ''

  useEffect(() => {
    if (!open) return
    setTab(strategyId ? 'draft' : 'create')
    setDiffResult('')
    if (strategies[0]?.id && !templateId) setTemplateId(strategies[0].id)
  }, [open, strategyId, strategies, templateId])

  useEffect(() => {
    if (!open || connectionMode !== 'live') return
    let cancelled = false
    cognitradeApi
      .getFactorCatalog()
      .then((res) => {
        if (!cancelled && Array.isArray(res.factors)) {
          setFactorCatalog(res.factors)
        }
      })
      .catch(() => {
        // fallback to DEFAULT_UZI_FACTORS
      })
    return () => {
      cancelled = true
    }
  }, [open, connectionMode])

  useEffect(() => {
    if (!open || !effectiveId || connectionMode !== 'live') {
      if (activeStrategy) {
        setDraftName(activeStrategy.name)
        setLifecycle(activeStrategy.lifecycle)
      }
      return
    }
    let cancelled = false
    ;(async () => {
      try {
        const detail = await cognitradeApi.getStrategy(effectiveId)
        const document = detail.draft
          ? detail.draft.document
          : (await cognitradeApi.getStrategyVersion(effectiveId, detail.latest_version!.id)).document
        if (cancelled) return
        setDraftName(detail.name)
        setLifecycle(detail.lifecycle)
        setDraftRevision(detail.draft_revision)
        setDraftJson(JSON.stringify(document, null, 2))
        setVersions(detail.versions)
        setFromVerId(detail.versions.at(-1)?.id ?? '')
        setToVerId(detail.versions[0]?.id ?? '')
      } catch {
        if (!cancelled) toast.error('读取策略规则失败')
      }
    })()
    return () => {
      cancelled = true
    }
  }, [open, effectiveId, connectionMode, activeStrategy])

  const handleSaveDraft = async () => {
    if (!effectiveId) return
    if (connectionMode !== 'live') {
      toast.warning('快照模式仅展示草稿结构，鉴权连接 Live API 后可保存至服务端')
      return
    }
    let parsed: Record<string, unknown>
    try {
      parsed = JSON.parse(draftJson)
    } catch {
      toast.error('JSON 语法无效', { description: '请检查策略文档括号与引号格式' })
      return
    }
    setSaveState('loading')
    try {
      const updated = await cognitradeApi.updateStrategyDraft(effectiveId, {
        expected_revision: draftRevision,
        document: parsed,
        name: draftName.trim() || undefined,
      })
      setDraftRevision(updated.draft_revision)
      setSaveState('success')
      onChanged(effectiveId)
      toast.success('策略草稿已保存', { description: `Revision #${updated.draft_revision ?? draftRevision + 1}` })
      window.setTimeout(() => setSaveState('idle'), 900)
    } catch (err) {
      setSaveState('idle')
      toast.error('保存草稿失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const handlePublish = async () => {
    if (!effectiveId || connectionMode !== 'live') {
      toast.warning('请先鉴权连接 Live API')
      return
    }
    setPubState('loading')
    try {
      await cognitradeApi.publishStrategy(effectiveId)
      setPubState('success')
      onChanged(effectiveId)
      toast.success('策略已发布不可变版本')
      window.setTimeout(() => setPubState('idle'), 900)
    } catch (err) {
      setPubState('idle')
      toast.error('发布版本失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const handleCreateOrClone = async (isClone: boolean) => {
    if (connectionMode !== 'live') {
      toast.warning('请先鉴权连接 Live API 后再创建或克隆策略')
      return
    }
    try {
      if (isClone && effectiveId) {
        const res = await cognitradeApi.cloneStrategy(effectiveId, newName.trim() || undefined)
        const nextId = res.id
        onChanged(nextId)
        toast.success('策略已克隆')
        if (nextId) setTab('draft')
        return
      }
      if (!newName.trim()) {
        toast.error('请输入新策略名称')
        return
      }
      const res = await cognitradeApi.createStrategy({
        name: newName.trim(),
        description: newDesc.trim(),
        from_strategy_id: templateId || undefined,
      })
      const nextId = res.id
      onChanged(nextId)
      toast.success(`新策略「${newName.trim()}」已创建`)
      setNewName('')
      setTab('draft')
    } catch (err) {
      toast.error('操作失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const handleCompareDiff = async () => {
    if (!effectiveId || !fromVerId || !toVerId) return
    if (connectionMode !== 'live') {
      toast.info('连接 Live API 后可对比服务端真实版本差异')
      return
    }
    try {
      const res = await cognitradeApi.getStrategyVersionDiff(effectiveId, fromVerId, toVerId)
      setDiffResult(JSON.stringify(res, null, 2))
    } catch (err) {
      toast.error('版本对比失败', { description: err instanceof Error ? err.message : '' })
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
            aria-label="策略草稿编辑器与版本治理"
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'spring', stiffness: 360, damping: 36 }}
            onClick={(e) => e.stopPropagation()}
            className="flex h-full w-full max-w-2xl flex-col justify-between overflow-y-auto border-l border-[var(--card-border)] bg-[var(--card)] p-5 shadow-2xl"
          >
            <div className="space-y-4">
              <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                      Strategy Studio
                    </span>
                    <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--success)]">
                      {lifecycle}
                    </span>
                  </div>
                  <h2 className="mt-1.5 text-base font-bold text-[var(--fg)]">策略草稿编辑器与版本治理</h2>
                  <p className="mt-0.5 text-xs text-[var(--muted)] tabular-mono">
                    {activeStrategy ? `${activeStrategy.name} · Rev #${draftRevision}` : '新建策略模板或克隆已有策略'}
                  </p>
                </div>

                <TactileButton size="sm" variant="secondary" onClick={onClose}>
                  <X className="h-3.5 w-3.5" />
                  <span>Esc</span>
                </TactileButton>
              </div>

              <SegmentedTabs
                id="strategy-studio-tabs"
                options={STUDIO_TABS}
                value={tab}
                onChange={setTab}
                ariaLabel="策略工作室切换"
              />

              {/* TAB 1: DRAFT EDITOR */}
              {tab === 'draft' && (
                <div className="space-y-3 text-xs">
                  <div>
                    <label htmlFor="strategy-draft-name" className="mb-1 block text-[var(--muted)]">
                      策略名称
                    </label>
                    <input
                      id="strategy-draft-name"
                      type="text"
                      value={draftName}
                      onChange={(e) => setDraftName(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] outline-none focus:border-[var(--primary)]"
                    />
                  </div>

                  {isV2Draft && (
                    <fieldset className="flex flex-wrap items-center gap-4 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3">
                      <legend className="px-1 font-medium text-[var(--fg)]">回测模式与仓位</legend>
                      {V2_MODES.map(({ value, label }) => (
                        <label key={value} className="flex items-center gap-1.5">
                          <input
                            type="checkbox"
                            checked={enabledModes.includes(value)}
                            disabled={enabledModes.length === 1 && enabledModes.includes(value)}
                            onChange={(e) => toggleMode(value, e.target.checked)}
                            className="accent-[var(--primary)]"
                          />
                          {label}
                        </label>
                      ))}
                      <label className="flex items-center gap-2">
                        单股仓位上限 (%)
                        <input
                          type="number"
                          min={0.01}
                          max={100}
                          step="any"
                          value={execution?.max_single_stock_pct ?? 20}
                          onChange={(e) => {
                            const pct = e.target.value === '' ? '' : Math.min(100, e.target.valueAsNumber)
                            setDraftJson(JSON.stringify({
                              ...parsedDraft,
                              execution: { ...execution, max_single_stock_pct: pct },
                            }, null, 2))
                          }}
                          className="w-20 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2 py-1.5 tabular-mono"
                        />
                      </label>
                    </fieldset>
                  )}

                  {isV2Draft && (
                    <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3">
                      <button
                        type="button"
                        onClick={() => setFactorPanelOpen((v) => !v)}
                        className="flex w-full items-center justify-between text-left font-medium text-[var(--fg)]"
                      >
                        <span>UZI 量化因子入场规则</span>
                        {factorPanelOpen ? (
                          <ChevronDown className="h-3.5 w-3.5 text-[var(--muted)]" />
                        ) : (
                          <ChevronRight className="h-3.5 w-3.5 text-[var(--muted)]" />
                        )}
                      </button>

                      {factorPanelOpen && (
                        <div className="mt-2.5 space-y-2.5 border-t border-[var(--border)] pt-2.5">
                          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                            <div className={factorPolicy.mode === 'native_verdict' ? 'sm:col-span-3' : undefined}>
                              <label className="mb-1 block text-[11px] text-[var(--muted)]">
                                入场判定模式
                              </label>
                              <CustomSelect
                                ariaLabel="入场判定模式"
                                value={factorPolicy.mode}
                                options={[
                                  { value: 'native_verdict', label: '原生文字评级 (默认)' },
                                  { value: 'factor_all', label: '全部满足因子规则' },
                                  { value: 'native_or_factor', label: '原生评级或因子任一满足' },
                                ]}
                                onChange={(val) =>
                                  updateFactorPolicy({
                                    ...factorPolicy,
                                    mode: val as FactorPolicyForm['mode'],
                                  })
                                }
                                className="w-full"
                                triggerClassName="rounded-lg px-2 py-1.5"
                              />
                            </div>

                            {factorPolicy.mode !== 'native_verdict' && (
                              <>
                                <div>
                                  <label className="mb-1 block text-[11px] text-[var(--muted)]">
                                    建仓成交方式
                                  </label>
                                  <CustomSelect
                                    ariaLabel="建仓成交方式"
                                    value={factorPolicy.entry_price_mode}
                                    options={[
                                      { value: 'battle_plan_entry', label: '触及作战计划买点' },
                                      { value: 'next_open_market', label: '满足条件次日开盘成交' },
                                    ]}
                                    onChange={(val) =>
                                      updateFactorPolicy({
                                        ...factorPolicy,
                                        entry_price_mode: val as FactorPolicyForm['entry_price_mode'],
                                      })
                                    }
                                    className="w-full"
                                    triggerClassName="rounded-lg px-2 py-1.5"
                                  />
                                </div>

                                <div>
                                  <label className="mb-1 block text-[11px] text-[var(--muted)]">
                                    最低有效评委占比 (%)
                                  </label>
                                  <input
                                    type="number"
                                    min={0}
                                    max={100}
                                    step={5}
                                    value={factorPolicy.min_active_panel_ratio}
                                    onChange={(e) =>
                                      updateFactorPolicy({
                                        ...factorPolicy,
                                        min_active_panel_ratio: Math.min(
                                          100,
                                          Math.max(0, Number(e.target.value || 0)),
                                        ),
                                      })
                                    }
                                    className="w-full rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                                  />
                                </div>
                              </>
                            )}
                          </div>

                          {factorPolicy.mode !== 'native_verdict' && (
                            <div className="space-y-1.5">
                              <div className="flex items-center justify-between">
                                <span className="text-[11px] text-[var(--muted)]">
                                  正式因子阈值条件 (全部满足)
                                </span>
                                <button
                                  type="button"
                                  onClick={() =>
                                    updateFactorPolicy({
                                      ...factorPolicy,
                                      rules: [
                                        ...factorPolicy.rules,
                                        { factor_id: 'uzi_overall_score', op: '>=', threshold: 60 },
                                      ],
                                    })
                                  }
                                  className="inline-flex items-center gap-1 rounded-md border border-[var(--border)] px-2 py-0.5 text-[11px] text-[var(--fg)] hover:border-[var(--primary)]"
                                >
                                  <Plus className="h-3 w-3" />
                                  <span>添加规则</span>
                                </button>
                              </div>

                              {factorPolicy.rules.map((rule, idx) => (
                                <div key={`${rule.factor_id}-${idx}`} className="flex items-center gap-1.5">
                                  <CustomSelect
                                    ariaLabel={`规则 ${idx + 1} 因子`}
                                    value={rule.factor_id}
                                    options={factorOptions.map((opt) => ({
                                      value: opt.key,
                                      label: opt.label,
                                    }))}
                                    onChange={(val) => {
                                      const nextRules = factorPolicy.rules.map((item, i) =>
                                        i === idx ? { ...item, factor_id: val } : item,
                                      )
                                      updateFactorPolicy({ ...factorPolicy, rules: nextRules })
                                    }}
                                    className="min-w-0 flex-1"
                                    triggerClassName="rounded-lg px-2 py-1"
                                  />
                                  <CustomSelect
                                    ariaLabel={`规则 ${idx + 1} 运算符`}
                                    value={rule.op}
                                    options={[
                                      { value: '>=', label: '>=' },
                                      { value: '>', label: '>' },
                                      { value: '<=', label: '<=' },
                                      { value: '<', label: '<' },
                                    ]}
                                    onChange={(val) => {
                                      const nextRules = factorPolicy.rules.map((item, i) =>
                                        i === idx
                                          ? { ...item, op: val as FactorRuleForm['op'] }
                                          : item,
                                      )
                                      updateFactorPolicy({ ...factorPolicy, rules: nextRules })
                                    }}
                                    className="w-20 shrink-0"
                                    triggerClassName="rounded-lg px-2 py-1 tabular-mono"
                                  />
                                  <input
                                    aria-label={`规则 ${idx + 1} 阈值`}
                                    type="number"
                                    step="0.5"
                                    value={rule.threshold}
                                    onChange={(e) => {
                                      const nextRules = factorPolicy.rules.map((item, i) =>
                                        i === idx
                                          ? { ...item, threshold: Number(e.target.value || 0) }
                                          : item,
                                      )
                                      updateFactorPolicy({ ...factorPolicy, rules: nextRules })
                                    }}
                                    className="w-20 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2 py-1 text-xs text-[var(--fg)] tabular-mono outline-none"
                                  />
                                  <button
                                    type="button"
                                    aria-label={`删除规则 ${idx + 1}`}
                                    disabled={factorPolicy.rules.length <= 1}
                                    onClick={() =>
                                      updateFactorPolicy({
                                        ...factorPolicy,
                                        rules: factorPolicy.rules.filter((_, i) => i !== idx),
                                      })
                                    }
                                    className="rounded-md p-1 text-[var(--muted)] hover:text-red-400 disabled:opacity-30"
                                  >
                                    <Trash2 className="h-3.5 w-3.5" />
                                  </button>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  )}

                  <div>
                    <label htmlFor="strategy-draft-json" className="mb-1 block text-[var(--muted)]">
                      策略规则 JSON 文档 (乐观锁 If-Match: W/"{draftRevision}")
                    </label>
                    <textarea
                      id="strategy-draft-json"
                      rows={12}
                      value={draftJson}
                      onChange={(e) => setDraftJson(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs leading-relaxed text-[var(--fg)] tabular-mono outline-none focus:border-[var(--primary)]"
                    />
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <TactileButton
                      variant="secondary"
                      morphState={saveState}
                      loadingLabel="保存草稿..."
                      successLabel="已保存"
                      onClick={handleSaveDraft}
                    >
                      <Save className="h-3.5 w-3.5" />
                      <span>保存草稿</span>
                    </TactileButton>
                    <TactileButton
                      variant="primary"
                      morphState={pubState}
                      loadingLabel="发布版本..."
                      successLabel="已发布"
                      onClick={handlePublish}
                    >
                      <Rocket className="h-3.5 w-3.5" />
                      <span>发布不可变版本</span>
                    </TactileButton>
                    {connectionMode === 'live' && effectiveId && (
                      <TactileButton
                        variant="ghost"
                        onClick={async () => {
                          try {
                            if (lifecycle === 'archived') {
                              await cognitradeApi.restoreStrategy(effectiveId)
                              toast.success('已恢复策略')
                            } else {
                              await cognitradeApi.archiveStrategy(effectiveId)
                              toast.info('已归档策略')
                            }
                            onChanged(effectiveId)
                          } catch (err) {
                            toast.error('操作失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        <Archive className="h-3.5 w-3.5" />
                        <span>{lifecycle === 'archived' ? '恢复策略' : '归档策略'}</span>
                      </TactileButton>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 2: VERSION HISTORY & DIFF */}
              {tab === 'versions' && (
                <div className="space-y-3 text-xs">
                  {versions.length >= 1 ? (
                    <>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <div>
                          <label className="mb-1 block text-[var(--muted)]">基准版本 (From)</label>
                          <CustomSelect
                            id="diff-from-ver"
                            ariaLabel="基准版本"
                            value={fromVerId}
                            onChange={setFromVerId}
                            className="w-full"
                            options={versions.map((v) => ({
                              value: v.id,
                              label: `v${v.version_number}`,
                              sublabel: v.content_hash.slice(0, 8),
                            }))}
                          />
                        </div>
                        <div>
                          <label className="mb-1 block text-[var(--muted)]">目标版本 (To)</label>
                          <CustomSelect
                            id="diff-to-ver"
                            ariaLabel="目标版本"
                            value={toVerId}
                            onChange={setToVerId}
                            className="w-full"
                            options={versions.map((v) => ({
                              value: v.id,
                              label: `v${v.version_number}`,
                              sublabel: v.content_hash.slice(0, 8),
                            }))}
                          />
                        </div>
                      </div>
                      <TactileButton size="sm" variant="primary" onClick={handleCompareDiff}>
                        <GitCompare className="h-3.5 w-3.5" />
                        <span>执行 Version Diff 对比</span>
                      </TactileButton>
                    </>
                  ) : (
                    <div className="rounded-xl border border-dashed border-[var(--border)] p-5 text-center text-[var(--muted)]">
                      连接 Live API 并选中已有多个已发布版本的策略后，可在此逐字段比对 Version Diff。
                    </div>
                  )}

                  {diffResult && (
                    <pre className="max-h-72 overflow-auto rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs text-[var(--fg)] tabular-mono">
                      {diffResult}
                    </pre>
                  )}
                </div>
              )}

              {/* TAB 3: CREATE OR CLONE */}
              {tab === 'create' && (
                <div className="space-y-3 text-xs">
                  <div>
                    <label htmlFor="new-strategy-name" className="mb-1 block text-[var(--muted)]">
                      新策略名称
                    </label>
                    <input
                      id="new-strategy-name"
                      type="text"
                      value={newName}
                      onChange={(e) => setNewName(e.target.value)}
                      placeholder="例如：半导体设备景气动量增强 V3"
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] outline-none focus:border-[var(--primary)]"
                    />
                  </div>
                  <div>
                    <label htmlFor="new-strategy-desc" className="mb-1 block text-[var(--muted)]">
                      策略说明
                    </label>
                    <input
                      id="new-strategy-desc"
                      type="text"
                      value={newDesc}
                      onChange={(e) => setNewDesc(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] outline-none"
                    />
                  </div>
                  {strategies.length > 0 && (
                    <div>
                      <label className="mb-1 block text-[var(--muted)]">复制模板来源 (可选)</label>
                      <CustomSelect
                        id="new-strategy-template"
                        ariaLabel="模板来源策略"
                        value={templateId}
                        onChange={setTemplateId}
                        className="w-full"
                        options={strategies.map((s) => ({
                          value: s.id,
                          label: s.name,
                          badge: s.lifecycle,
                        }))}
                      />
                    </div>
                  )}
                  <div className="flex flex-wrap gap-2 pt-1">
                    <TactileButton variant="primary" onClick={() => handleCreateOrClone(false)}>
                      <Plus className="h-3.5 w-3.5" />
                      <span>创建新策略</span>
                    </TactileButton>
                    {effectiveId && (
                      <TactileButton variant="secondary" onClick={() => handleCreateOrClone(true)}>
                        <Copy className="h-3.5 w-3.5" />
                        <span>直接克隆当前选中策略</span>
                      </TactileButton>
                    )}
                  </div>
                </div>
              )}
            </div>

            <TactileButton variant="secondary" className="mt-4 w-full" onClick={onClose}>
              关闭工作室
            </TactileButton>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
