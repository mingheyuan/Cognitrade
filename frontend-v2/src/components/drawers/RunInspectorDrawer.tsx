import { useCallback, useEffect, useRef, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import {
  AlertTriangle,
  CheckCircle2,
  Database,
  Download,
  ExternalLink,
  FileCode2,
  Loader2,
  Maximize2,
  Minimize2,
  Play,
  RotateCcw,
  Square,
  X,
} from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi, subscribeRunEvents } from '../../lib/api'
import { cn } from '../../lib/cn'
import type { HoldingReportBatchRecord, RunEventItem, RunRecord, RunStepItem } from '../../types/quant'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { TactileButton } from '../motion/TactileButton'

interface RunInspectorDrawerProps {
  open: boolean
  runId: string
  runRecord?: RunRecord
  connectionMode: 'live' | 'snapshot'
  onClose: () => void
  onRefresh: () => void
}

type InspectorTab = 'events' | 'steps' | 'report' | 'batches'
type ReportFormat = 'html' | 'one-liner' | 'pdf' | 'share-card' | 'war-report'

interface ReportStockMeta {
  symbol: string
  name: string
  weight?: number
  score?: number
  verdict?: string
  reportAllowed: boolean
  blockReason?: string
  hasFrozenArchiveGap: boolean
}

const INSPECTOR_TABS = [
  { value: 'events' as const, label: '实时事件流' },
  { value: 'steps' as const, label: '执行步骤' },
  { value: 'report' as const, label: 'UZI 报告' },
  { value: 'batches' as const, label: '持仓批次' },
]

const REPORT_FORMATS = [
  { value: 'html' as const, label: 'HTML' },
  { value: 'one-liner' as const, label: '一句话' },
  { value: 'pdf' as const, label: 'PDF' },
  { value: 'share-card' as const, label: '分享卡' },
  { value: 'war-report' as const, label: '战报图' },
]

function parseResearchReportMeta(payload: Record<string, unknown>): {
  deliveryType: string
  portfolioName: string
  stocks: ReportStockMeta[]
} {
  const artifacts = Array.isArray(payload.artifacts)
    ? (payload.artifacts as Array<Record<string, unknown>>)
    : []
  const latestReport = [...artifacts]
    .reverse()
    .find((a) => a && typeof a.content === 'object' && a.content !== null)
  const content = (latestReport?.content as Record<string, unknown> | undefined) || {}

  const deliveryType = String(content.delivery_type || '')
  const portfolioName = String(content.portfolio_name || '')
  const holdingsRaw = Array.isArray(content.portfolio_holdings)
    ? (content.portfolio_holdings as Array<Record<string, unknown>>)
    : []

  const holdingMap = new Map<string, { name: string; weight?: number }>()
  for (const h of holdingsRaw) {
    const ticker = String(h.resolved_ticker || h.ticker || h.symbol || '').trim().toUpperCase()
    if (!ticker) continue
    const w = typeof h.weight === 'number' ? h.weight : undefined
    holdingMap.set(ticker, { name: String(h.name || ticker), weight: w })
    const rawTicker = String(h.ticker || '').trim().toUpperCase()
    if (rawTicker) holdingMap.set(rawTicker, { name: String(h.name || rawTicker), weight: w })
  }

  const assessment = (content.assessment as Record<string, unknown> | undefined) || {}
  const factors = Array.isArray(assessment.factors)
    ? (assessment.factors as Array<Record<string, unknown>>)
    : []

  const stocks: ReportStockMeta[] = []
  for (const f of factors) {
    const symbol = String(f.symbol || '').trim()
    if (!symbol) continue
    const info = holdingMap.get(symbol.toUpperCase())
    const reportAllowed = f.report_allowed === true
    const reviewLayers = (f.review_layers as Record<string, unknown> | undefined) || {}
    const execStatus = (reviewLayers.execution_status as Record<string, unknown> | undefined) || {}
    const failureRecords = Array.isArray(execStatus.failure_records)
      ? (execStatus.failure_records as Array<Record<string, unknown>>)
      : []
    const skillComp = (reviewLayers.native_skill_completion as Record<string, unknown> | undefined) || {}
    const skillIssues = Array.isArray(skillComp.issues)
      ? (skillComp.issues as Array<Record<string, unknown>>)
      : []
    const pyReview = (reviewLayers.native_python_review as Record<string, unknown> | undefined) || {}
    const pyIssues = Array.isArray(pyReview.issues)
      ? (pyReview.issues as Array<Record<string, unknown>>)
      : []

    const hasFrozenArchiveGap = failureRecords.some(
      (r) => r.error_type === 'FrozenEvidenceUnavailable' || r.kind === 'source_gap',
    )
    const hasUngroundedUrl = failureRecords.some(
      (r) =>
        Array.isArray(r.validation_reasons) &&
        (r.validation_reasons as Array<Record<string, unknown>>).some(
          (vr) => vr.code === 'qualitative_ungrounded_url',
        ),
    )

    let blockReason: string | undefined
    if (!reportAllowed) {
      if (hasFrozenArchiveGap && hasUngroundedUrl) {
        blockReason = '缺少 8_materials/9_futures 冻结研究引用，触发 URL 校验拦截'
      } else if (hasFrozenArchiveGap) {
        blockReason = '冻结快照缺少 8_materials/9_futures 研究引用归档'
      } else if (hasUngroundedUrl) {
        blockReason = '定性研究引用 URL 未通过证据校验'
      } else {
        const firstIssue = skillIssues[0]?.issue || pyIssues[0]?.issue
        blockReason = typeof firstIssue === 'string' && firstIssue ? firstIssue : '未通过 UZI 质量门'
      }
    }

    stocks.push({
      symbol,
      name: info?.name || symbol,
      weight: info?.weight,
      score: typeof f.overall_score === 'number' ? f.overall_score : undefined,
      verdict: typeof f.verdict === 'string' ? f.verdict : undefined,
      reportAllowed,
      blockReason,
      hasFrozenArchiveGap,
    })
  }

  return { deliveryType, portfolioName, stocks }
}

export function RunInspectorDrawer({
  open,
  runId,
  runRecord,
  connectionMode,
  onClose,
  onRefresh,
}: RunInspectorDrawerProps) {
  const [tab, setTab] = useState<InspectorTab>('events')
  const [events, setEvents] = useState<RunEventItem[]>([])
  const [steps, setSteps] = useState<RunStepItem[]>([])
  const [batches, setBatches] = useState<HoldingReportBatchRecord[]>([])
  const [reportFormat, setReportFormat] = useState<ReportFormat>('html')
  const [reportSymbol, setReportSymbol] = useState('')
  const [reportHtml, setReportHtml] = useState('')
  const [reportText, setReportText] = useState('')
  const [diagJson, setDiagJson] = useState('')
  const [sseActive, setSseActive] = useState(false)

  const [reportStocks, setReportStocks] = useState<ReportStockMeta[]>([])
  const [reportDeliveryType, setReportDeliveryType] = useState('')
  const [reportPortfolioName, setReportPortfolioName] = useState('')
  const [metaLoading, setMetaLoading] = useState(false)
  const [metaLoadedRunId, setMetaLoadedRunId] = useState('')
  const [reportLoading, setReportLoading] = useState(false)
  const [expandedReport, setExpandedReport] = useState(false)
  const [repairingArchive, setRepairingArchive] = useState(false)
  const reportReqSeqRef = useRef(0)

  useEffect(() => {
    reportReqSeqRef.current += 1
    setReportSymbol('')
    setReportHtml('')
    setReportText('')
    setReportStocks([])
    setReportDeliveryType('')
    setReportPortfolioName('')
    setMetaLoadedRunId('')
    setReportLoading(false)
  }, [runId])

  useEffect(() => {
    if (!open || !runId || connectionMode !== 'live') {
      setSseActive(false)
      return undefined
    }

    let cancelled = false
    setSseActive(true)

    ;(async () => {
      try {
        const [evRes, stRes, btRes] = await Promise.allSettled([
          cognitradeApi.getRunEvents(runId),
          cognitradeApi.getRunSteps(runId),
          cognitradeApi.listHoldingReportBatches(runId),
        ])
        if (cancelled) return
        if (evRes.status === 'fulfilled') {
          const list = Array.isArray(evRes.value) ? evRes.value : evRes.value.events || []
          setEvents(list.slice(-40))
        }
        if (stRes.status === 'fulfilled') {
          setSteps(stRes.value.steps || [])
        }
        if (btRes.status === 'fulfilled') {
          setBatches(btRes.value || [])
        }
      } catch {
        // ignore transient error
      }
    })()

    const unsub = subscribeRunEvents(runId, (evtType, payload) => {
      setEvents((prev) => [
        ...prev.slice(-60),
        {
          event_type: evtType,
          timestamp: new Date().toISOString(),
          message: typeof payload === 'string' ? payload : JSON.stringify(payload),
        },
      ])
    })

    return () => {
      cancelled = true
      setSseActive(false)
      unsub()
    }
  }, [open, runId, connectionMode])

  const loadReport = useCallback(
    async (symbolOverride?: string, formatOverride?: ReportFormat) => {
      if (connectionMode !== 'live') {
        toast.info('当前为快照模式', { description: '连接 Cognitrade API Token 后可加载后端渲染的真实 UZI 报告' })
        return
      }
      const symbolToUse = symbolOverride !== undefined ? symbolOverride : reportSymbol
      const fmt = formatOverride ?? reportFormat
      const seq = ++reportReqSeqRef.current
      setReportLoading(true)
      try {
        const res = await cognitradeApi.fetchRunReport(runId, fmt, symbolToUse)
        if (seq !== reportReqSeqRef.current) return
        if (res.text !== undefined) {
          if (fmt === 'html') {
            setReportHtml(res.text)
            setReportText('')
          } else {
            setReportText(res.text)
            setReportHtml('')
          }
          toast.success(symbolToUse ? `已加载 ${symbolToUse} 完整 UZI 报告` : 'UZI 报告已加载')
        } else if (res.blob) {
          const url = URL.createObjectURL(res.blob)
          const a = document.createElement('a')
          a.href = url
          const ext = fmt === 'pdf' ? 'pdf' : 'png'
          a.download = `uzi-${runId.slice(0, 10)}${symbolToUse ? `-${symbolToUse}` : ''}.${ext}`
          a.click()
          URL.revokeObjectURL(url)
          toast.success('报告文件已开始下载')
        }
      } catch (err) {
        if (seq !== reportReqSeqRef.current) return
        toast.error('报告加载失败', {
          description: err instanceof Error ? err.message : '该 Run 暂无可导出的 UZI 报告',
        })
      } finally {
        if (seq === reportReqSeqRef.current) {
          setReportLoading(false)
        }
      }
    },
    [connectionMode, reportFormat, reportSymbol, runId],
  )

  useEffect(() => {
    if (!open || tab !== 'report' || !runId || connectionMode !== 'live') return
    if (metaLoadedRunId === runId) return

    let cancelled = false
    setMetaLoading(true)

    ;(async () => {
      try {
        const payload = await cognitradeApi.getRunArtifacts(runId, 'research_report')
        if (cancelled) return
        const parsed = parseResearchReportMeta(payload)
        setReportStocks(parsed.stocks)
        setReportDeliveryType(parsed.deliveryType)
        setReportPortfolioName(parsed.portfolioName)
        setMetaLoadedRunId(runId)

        const passed = parsed.stocks.filter((s) => s.reportAllowed)
        const targetSymbol =
          parsed.deliveryType === 'uzi_portfolio_3_9_4' && passed.length > 0 ? passed[0].symbol : ''
        setReportSymbol(targetSymbol)
        void loadReport(targetSymbol, 'html')
      } catch {
        if (cancelled) return
        setMetaLoadedRunId(runId)
        void loadReport('', 'html')
      } finally {
        if (!cancelled) setMetaLoading(false)
      }
    })()

    return () => {
      cancelled = true
    }
  }, [open, tab, runId, connectionMode, metaLoadedRunId, loadReport])

  const handleLoadReport = () => loadReport()

  const handleOpenInNewTab = () => {
    if (!reportHtml) return
    const blob = new Blob([reportHtml], { type: 'text/html;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    window.open(url, '_blank', 'noopener,noreferrer')
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
  }

  const handleDownloadHtml = () => {
    if (!reportHtml) return
    const blob = new Blob([reportHtml], { type: 'text/html;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `uzi-${runId.slice(0, 10)}${reportSymbol ? `-${reportSymbol}` : ''}.html`
    a.click()
    URL.revokeObjectURL(url)
  }

  const passedStocks = reportStocks.filter((s) => s.reportAllowed)
  const blockedStocks = reportStocks.filter((s) => !s.reportAllowed)
  const archiveGapSymbols = blockedStocks.filter((s) => s.hasFrozenArchiveGap).map((s) => s.symbol)

  const handleRepairArchive = async () => {
    if (repairingArchive || archiveGapSymbols.length === 0) return
    setRepairingArchive(true)
    try {
      const job = await cognitradeApi.createCollectionJob({
        symbols: archiveGapSymbols,
        asset_family: 'equity',
        start_date: '2026-11-29',
        end_date: '2026-11-29',
        dimensions: ['8_materials', '9_futures'],
        mode: 'force_all',
        publish_when_complete: false,
        include_research_archive: true,
      })
      toast.success('已创建研究归档补采任务', {
        description: `Job ${job.job_id.slice(0, 10)} · 为 ${archiveGapSymbols.length} 只标的补采 8_materials / 9_futures`,
      })
      onRefresh()
    } catch (err) {
      toast.error('创建补采任务失败', {
        description: err instanceof Error ? err.message : '请检查 PIT 数据中心状态',
      })
    } finally {
      setRepairingArchive(false)
    }
  }

  const handleRerunUziAnalyze = async () => {
    try {
      await cognitradeApi.rerunFromNode(runId, 'uzi_native_analyze_stock')
      toast.success('已触发 UZI 节点重跑', { description: `Run ${runId.slice(0, 10)}` })
      onRefresh()
    } catch (err) {
      toast.error('重跑触发失败', {
        description: err instanceof Error ? err.message : '',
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
            aria-label="运行追踪与报告检视"
            initial={{ x: '100%' }}
            animate={{ x: 0 }}
            exit={{ x: '100%' }}
            transition={{ type: 'spring', stiffness: 360, damping: 36 }}
            onClick={(e) => e.stopPropagation()}
            className={cn(
              'flex h-full w-full flex-col justify-between overflow-y-auto border-l border-[var(--card-border)] bg-[var(--card)] p-5 shadow-2xl transition-[max-width] duration-200',
              tab === 'report' && expandedReport ? 'max-w-[92vw]' : 'max-w-2xl',
            )}
          >
            <div className="space-y-4">
              <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--primary)] tabular-mono">
                      Run {runId.slice(0, 12)}
                    </span>
                    <span className="rounded bg-[color-mix(in_srgb,var(--success)_14%,transparent)] px-2 py-0.5 text-xs text-[var(--success)]">
                      {runRecord?.status || (sseActive ? 'SSE Connected' : 'Snapshot')}
                    </span>
                  </div>
                  <h2 className="mt-1.5 text-base font-bold text-[var(--fg)]">运行追踪、节点重跑与 UZI 报告检视</h2>
                  <p className="mt-0.5 text-xs text-[var(--muted)]">
                    {runRecord?.display_summary || runRecord?.intent || '实时订阅 /events/stream · 支持节点重跑与多格式报告导出'}
                  </p>
                </div>

                <TactileButton size="sm" variant="secondary" onClick={onClose}>
                  <X className="h-3.5 w-3.5" />
                </TactileButton>
              </div>

              <SegmentedTabs
                id="inspector-tabs"
                options={INSPECTOR_TABS}
                value={tab}
                onChange={setTab}
                ariaLabel="运行检视视图切换"
              />

              {/* TAB 1: SSE EVENTS */}
              {tab === 'events' && (
                <div className="space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                    <span className="text-[var(--muted)]">
                      {sseActive ? '已挂载 /events/stream 实时通道' : '快照预览模式 (鉴权后自动推送实时事件)'}
                    </span>
                    <div className="flex flex-wrap gap-1.5">
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          if (connectionMode !== 'live') {
                            toast.info('连接 Live API 后可拉取 /replay 回放')
                            return
                          }
                          try {
                            const d = await cognitradeApi.getRunReplay(runId)
                            setDiagJson(JSON.stringify(d, null, 2))
                          } catch (err) {
                            toast.error('获取 Replay 失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        Replay
                      </TactileButton>
                      <TactileButton
                        size="sm"
                        variant="secondary"
                        onClick={async () => {
                          if (connectionMode !== 'live') {
                            toast.info('连接 Live API 后可拉取 /metrics 与 /trace')
                            return
                          }
                          try {
                            const [m, t] = await Promise.all([
                              cognitradeApi.getRunMetrics(runId),
                              cognitradeApi.getRunTrace(runId),
                            ])
                            setDiagJson(JSON.stringify({ metrics: m, trace: t }, null, 2))
                          } catch (err) {
                            toast.error('获取指标失败', { description: err instanceof Error ? err.message : '' })
                          }
                        }}
                      >
                        Metrics & Trace
                      </TactileButton>
                      {connectionMode === 'live' && (
                        <TactileButton
                          size="sm"
                          variant="secondary"
                          onClick={async () => {
                            try {
                              await cognitradeApi.cancelRun(runId)
                              onRefresh()
                              toast.warning('已发送取消运行指令', { description: runId })
                            } catch (err) {
                              toast.error('取消失败', { description: err instanceof Error ? err.message : '' })
                            }
                          }}
                        >
                          <Square className="h-3 w-3 text-[var(--error)]" />
                          <span>终止运行</span>
                        </TactileButton>
                      )}
                    </div>
                  </div>

                  {diagJson && (
                    <pre className="max-h-44 overflow-auto rounded-xl border border-[var(--border)] bg-[var(--surface)] p-2.5 text-xs text-[var(--fg)] tabular-mono">
                      {diagJson}
                    </pre>
                  )}

                  <div className="max-h-[430px] space-y-2 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs">
                    {events.length > 0 ? (
                      events.map((ev, idx) => (
                        <div key={`${ev.event_id || idx}`} className="border-b border-[var(--border)] pb-2 last:border-none">
                          <div className="flex items-center justify-between text-[var(--muted)] tabular-mono">
                            <span className="font-semibold text-[var(--primary)]">{ev.event_type || ev.type || 'event'}</span>
                            <span>{ev.timestamp ? ev.timestamp.slice(11, 19) : ''}</span>
                          </div>
                          <div className="mt-1 break-all text-[var(--fg)] tabular-mono">
                            {ev.message || JSON.stringify(ev.payload || ev)}
                          </div>
                        </div>
                      ))
                    ) : (
                      <div className="py-6 text-center text-[var(--muted)]">
                        {connectionMode === 'live'
                          ? '正在等待该 Run 产生新事件，或该 Run 已处于静默完成态。'
                          : '示例流水线：S1 PIT 快照 → S2 UZI 22+6+12 → S3 Alpha v2.4 → S4 等待人工复核。'}
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* TAB 2: STEPS & NODE RERUN */}
              {tab === 'steps' && (
                <div className="space-y-2 text-xs">
                  {(steps.length > 0
                    ? steps
                    : [
                        { node_id: 'query_normalizer', capability: 'finance.query.normalize', status: 'completed' },
                        { node_id: 'stock_snapshot_collector', capability: 'finance.ashare.snapshot.collect', status: 'completed' },
                        { node_id: 'uzi_native_analyzer', capability: 'finance.uzi.native.analyze_stock', status: 'completed' },
                        { node_id: 'uzi_portfolio_composer', capability: 'finance.uzi.portfolio.report.compose', status: 'running' },
                      ]
                  ).map((st) => (
                    <div
                      key={st.node_id}
                      className="flex items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2.5"
                    >
                      <div>
                        <div className="font-semibold text-[var(--fg)] tabular-mono">{st.node_id}</div>
                        <div className="text-[var(--muted)]">{st.capability || st.executor || 'step'}</div>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="rounded bg-[color-mix(in_srgb,var(--primary)_12%,transparent)] px-2 py-0.5 text-[var(--primary)] tabular-mono">
                          {st.status}
                        </span>
                        {connectionMode === 'live' && (
                          <TactileButton
                            size="sm"
                            variant="secondary"
                            onClick={async () => {
                              try {
                                await cognitradeApi.rerunFromNode(runId, st.node_id)
                                onRefresh()
                                toast.success(`已从节点 ${st.node_id} 触发重跑`)
                              } catch (err) {
                                toast.error('重跑请求失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <RotateCcw className="h-3 w-3" />
                            <span>重跑</span>
                          </TactileButton>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {/* TAB 3: UZI REPORT */}
              {tab === 'report' && (
                <div className="space-y-3 text-xs">
                  {/* Stock Switcher Strip */}
                  {(metaLoading || reportStocks.length > 0) && (
                    <div className="space-y-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-medium text-[var(--fg)]">
                          {reportDeliveryType === 'uzi_portfolio_3_9_4'
                            ? `${reportPortfolioName || '组合批量报告'} · 已生成完整单股 ${passedStocks.length}/${reportStocks.length}`
                            : '报告标的检视'}
                        </span>
                        {metaLoading && (
                          <span className="inline-flex items-center gap-1 text-[var(--muted)]">
                            <Loader2 className="h-3 w-3 animate-spin" />
                            <span>正在读取本 Run 标的报告清单...</span>
                          </span>
                        )}
                      </div>

                      {reportStocks.length > 0 && (
                        <div className="flex flex-wrap gap-1.5">
                          <button
                            type="button"
                            onClick={() => {
                              setReportSymbol('')
                              void loadReport('', reportFormat)
                            }}
                            className={cn(
                              'cursor-pointer rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors',
                              reportSymbol === ''
                                ? 'border-[var(--primary)] bg-[color-mix(in_srgb,var(--primary)_16%,transparent)] text-[var(--primary)]'
                                : 'border-[var(--border)] bg-[var(--card)] text-[var(--muted)] hover:text-[var(--fg)]',
                            )}
                          >
                            组合汇总 ({passedStocks.length}/{reportStocks.length})
                          </button>
                          {passedStocks.map((s) => {
                            const active = reportSymbol.toUpperCase() === s.symbol.toUpperCase()
                            return (
                              <button
                                key={s.symbol}
                                type="button"
                                onClick={() => {
                                  setReportSymbol(s.symbol)
                                  void loadReport(s.symbol, reportFormat)
                                }}
                                className={cn(
                                  'inline-flex cursor-pointer items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors tabular-mono',
                                  active
                                    ? 'border-[var(--primary)] bg-[color-mix(in_srgb,var(--primary)_16%,transparent)] text-[var(--primary)]'
                                    : 'border-[color-mix(in_srgb,var(--success)_30%,var(--border))] bg-[color-mix(in_srgb,var(--success)_8%,transparent)] text-[var(--fg)] hover:border-[var(--primary)]',
                                )}
                              >
                                <CheckCircle2 className="h-3 w-3 text-[var(--success)]" />
                                <span>{s.symbol}</span>
                                <span className="font-sans">{s.name}</span>
                                {s.score !== undefined && (
                                  <span className="text-[var(--muted)]">· {s.score.toFixed(1)}</span>
                                )}
                              </button>
                            )
                          })}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Blocked Holdings Diagnostic & One-Click Repair Banner */}
                  {blockedStocks.length > 0 && (
                    <div className="space-y-2 rounded-xl border border-[color-mix(in_srgb,var(--warning)_35%,var(--border))] bg-[color-mix(in_srgb,var(--warning)_8%,transparent)] p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5 font-medium text-[var(--warning)]">
                          <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                          <span>{blockedStocks.length} 只标的未通过 UZI 质量门（已拦截完整报告）</span>
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          {archiveGapSymbols.length > 0 && (
                            <TactileButton
                              size="sm"
                              variant="secondary"
                              disabled={repairingArchive}
                              onClick={handleRepairArchive}
                            >
                              <Database className="h-3 w-3" />
                              <span>{repairingArchive ? '提交补采中...' : '补采缺失研究归档 (8_materials/9_futures)'}</span>
                            </TactileButton>
                          )}
                          <TactileButton size="sm" variant="secondary" onClick={handleRerunUziAnalyze}>
                            <RotateCcw className="h-3 w-3" />
                            <span>重跑 UZI 分析节点</span>
                          </TactileButton>
                        </div>
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {blockedStocks.map((s) => (
                          <span
                            key={s.symbol}
                            title={s.blockReason}
                            className="inline-flex items-center gap-1 rounded-md border border-[color-mix(in_srgb,var(--warning)_28%,var(--border))] bg-[var(--card)] px-2 py-0.5 text-[11px] text-[var(--muted)] tabular-mono"
                          >
                            <span>{s.symbol}</span>
                            <span className="font-sans text-[var(--fg)]">{s.name}</span>
                          </span>
                        ))}
                      </div>
                      <div className="space-y-0.5 text-[11px] text-[var(--muted)]">
                        {blockedStocks.slice(0, 3).map((s) => (
                          <div key={`reason-${s.symbol}`}>
                            <span className="tabular-mono text-[var(--fg)]">{s.symbol}</span>：{s.blockReason}
                          </div>
                        ))}
                        {blockedStocks.length > 3 && (
                          <div>其余 {blockedStocks.length - 3} 只标的拦截原因一致，鼠标悬停上方徽章可查看。</div>
                        )}
                      </div>
                    </div>
                  )}

                  {/* Format & Symbol Controls */}
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <SegmentedTabs
                      id="report-format-tabs"
                      options={REPORT_FORMATS}
                      value={reportFormat}
                      onChange={setReportFormat}
                      ariaLabel="报告导出格式"
                    />
                    <div className="flex items-center gap-2">
                      <input
                        type="text"
                        value={reportSymbol}
                        onChange={(e) => setReportSymbol(e.target.value)}
                        placeholder="留空看汇总 · 填代码看完整单股"
                        className="w-44 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] tabular-mono outline-none"
                      />
                      <TactileButton size="sm" variant="primary" disabled={reportLoading} onClick={handleLoadReport}>
                        <FileCode2 className="h-3.5 w-3.5" />
                        <span>{reportLoading ? '加载中...' : '加载 / 导出'}</span>
                      </TactileButton>
                    </div>
                  </div>

                  {/* HTML Action Bar */}
                  {reportHtml && (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-[var(--fg)]">
                          {reportSymbol ? `完整单股 UZI 报告 · ${reportSymbol}` : '组合汇总报告'}
                        </span>
                        <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-1.5 py-0.5 text-[11px] text-[var(--primary)] tabular-mono">
                          {Math.round(reportHtml.length / 1024)} KB
                        </span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <TactileButton
                          size="sm"
                          variant="secondary"
                          onClick={() => setExpandedReport((v) => !v)}
                        >
                          {expandedReport ? <Minimize2 className="h-3 w-3" /> : <Maximize2 className="h-3 w-3" />}
                          <span>{expandedReport ? '还原宽度' : '宽屏预览'}</span>
                        </TactileButton>
                        <TactileButton size="sm" variant="secondary" onClick={handleOpenInNewTab}>
                          <ExternalLink className="h-3 w-3" />
                          <span>新标签页全屏</span>
                        </TactileButton>
                        <TactileButton size="sm" variant="secondary" onClick={handleDownloadHtml}>
                          <Download className="h-3 w-3" />
                          <span>下载 HTML</span>
                        </TactileButton>
                      </div>
                    </div>
                  )}

                  {reportLoading ? (
                    <div className="flex h-[320px] flex-col items-center justify-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-6 text-center text-[var(--muted)]">
                      <Loader2 className="h-5 w-5 animate-spin text-[var(--primary)]" />
                      <span>正在渲染完整 UZI 原生报告（单股约 700KB+，预计 5~15 秒）...</span>
                    </div>
                  ) : reportHtml ? (
                    <iframe
                      title="UZI Native Report Preview"
                      sandbox="allow-scripts"
                      srcDoc={reportHtml}
                      className={cn(
                        'w-full rounded-xl border border-[var(--border)] bg-[#070b14]',
                        expandedReport ? 'h-[76vh]' : 'h-[520px]',
                      )}
                    />
                  ) : reportText ? (
                    <pre className="max-h-[460px] overflow-auto whitespace-pre-wrap rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-xs text-[var(--fg)]">
                      {reportText}
                    </pre>
                  ) : (
                    <div className="rounded-xl border border-dashed border-[var(--border)] p-8 text-center text-[var(--muted)]">
                      点击上方「加载 / 导出」或直接选择已通过质量门的标的芯片，即可渲染完整 22 维 + 评委原生 UZI HTML 报告
                    </div>
                  )}
                </div>
              )}

              {/* TAB 4: HOLDING BATCHES */}
              {tab === 'batches' && (
                <div className="space-y-2 text-xs">
                  {batches.length > 0 ? (
                    batches.map((b) => (
                      <div key={b.batch_id} className="space-y-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3">
                        <div className="flex items-center justify-between">
                          <span className="font-semibold text-[var(--fg)] tabular-mono">
                            基金 {b.fund_code} · Batch {b.batch_id.slice(0, 10)}
                          </span>
                          <span className="rounded bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] px-2 py-0.5 text-[var(--primary)]">
                            {b.status}
                          </span>
                        </div>
                        <div className="flex flex-wrap gap-2">
                          <TactileButton
                            size="sm"
                            variant="secondary"
                            onClick={async () => {
                              try {
                                await cognitradeApi.retryHoldingReportBatch(b.batch_id)
                                toast.success('已重试失败标的')
                              } catch (err) {
                                toast.error('重试失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <RotateCcw className="h-3 w-3" />
                            <span>重试失败</span>
                          </TactileButton>
                          <TactileButton
                            size="sm"
                            variant="secondary"
                            onClick={async () => {
                              try {
                                await cognitradeApi.continueHoldingReportBatch(b.batch_id)
                                toast.success('已继续执行批次')
                              } catch (err) {
                                toast.error('继续失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <Play className="h-3 w-3" />
                            <span>继续</span>
                          </TactileButton>
                          <TactileButton
                            size="sm"
                            variant="primary"
                            onClick={async () => {
                              try {
                                const blob = await cognitradeApi.downloadHoldingReportZip(b.batch_id)
                                const url = URL.createObjectURL(blob)
                                const a = document.createElement('a')
                                a.href = url
                                a.download = `holding-reports-${b.fund_code}.zip`
                                a.click()
                                URL.revokeObjectURL(url)
                              } catch (err) {
                                toast.error('下载 ZIP 失败', { description: err instanceof Error ? err.message : '' })
                              }
                            }}
                          >
                            <Download className="h-3 w-3" />
                            <span>下载 reports.zip</span>
                          </TactileButton>
                        </div>
                      </div>
                    ))
                  ) : (
                    <div className="rounded-xl border border-dashed border-[var(--border)] p-8 text-center text-[var(--muted)]">
                      该 Run 暂未挂载基金持仓批量研报；可在「+ 新建任务 → 基金持仓研报」中为任意 6 位基金代码生成批次。
                    </div>
                  )}
                </div>
              )}
            </div>

            <TactileButton variant="secondary" className="mt-4 w-full" onClick={onClose}>
              返回工作台
            </TactileButton>
          </motion.aside>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
