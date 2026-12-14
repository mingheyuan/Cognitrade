import { useEffect, useState } from 'react'
import { CheckCircle2, Play, RefreshCw, RotateCcw, Search, ShieldAlert, XCircle } from 'lucide-react'
import { toast } from 'sonner'
import { cognitradeApi } from '../../lib/api'
import type {
  DraftOrderInput,
  HoldingItem,
  PaperEngineStatus,
  PaperEquityCurvePoint,
  PaperOrderItem,
  PaperPortfolioResponse,
  PaperPositionRecord,
  PaperStrategyBindingRecord,
  SecuritySearchResult,
  StrategyPaperOrderRecord,
  TradeSignalRecord,
} from '../../types/quant'
import { PaperEquityChart } from '../charts/PaperEquityChart'
import { StaggerGroup, StaggerItem } from '../motion/MotionPrimitives'
import { RollingNumber } from '../motion/RollingNumber'
import { SegmentedTabs } from '../motion/SegmentedTabs'
import { SpotlightCard } from '../motion/SpotlightCard'
import { TactileButton, type ButtonMorphState } from '../motion/TactileButton'
import { CustomSelect } from '../ui/CustomSelect'

type PaperAssetType = 'stock' | 'exchange_fund' | 'otc_fund'

interface PaperTradingDeskProps {
  holdings: HoldingItem[]
  equity: number
  cash: number
  orders: PaperOrderItem[]
  paperEngine?: PaperEngineStatus
  paperSummary?: PaperPortfolioResponse['summary']
  paperPositions?: PaperPositionRecord[]
  paperEquityCurve?: PaperEquityCurvePoint[]
  paperAsOf?: string
  paperFetching?: boolean
  paperBindings?: PaperStrategyBindingRecord[]
  strategyPaperOrders?: StrategyPaperOrderRecord[]
  signals?: TradeSignalRecord[]
  tunedDraft: DraftOrderInput | null
  onOpenDraft: (code: string) => void
  onSubmitOrder: (payload: {
    code: string
    name: string
    assetType?: PaperAssetType
    side: 'BUY' | 'SELL'
    qty?: number
    amount?: number
    shares?: number
    orderType?: 'market' | 'limit' | 'nav_subscribe' | 'nav_redeem'
    price: number
    source: string
  }) => Promise<void>
  onMatchOrders: (forceConfirmOtc?: boolean) => Promise<void>
  onCancelOrder: (orderId: string) => Promise<void>
  onResetAccount: (initialCash: number) => Promise<void>
  onRefreshPortfolio?: () => void
  onRefresh?: () => void
  connectionMode: 'live' | 'snapshot'
  theme: 'dark' | 'light'
  reducedMotion: boolean
}

const SIDE_OPTIONS = [
  { value: 'BUY' as const, label: 'BUY 买入' },
  { value: 'SELL' as const, label: 'SELL 卖出' },
]

const OTC_SIDE_OPTIONS = [
  { value: 'BUY' as const, label: '申购 (按金额)' },
  { value: 'SELL' as const, label: '赎回 (按份额)' },
]

const ASSET_TYPE_OPTIONS = [
  { value: 'stock' as const, label: 'A 股股票' },
  { value: 'exchange_fund' as const, label: '场内 ETF' },
  { value: 'otc_fund' as const, label: '场外基金' },
]

function assetTypeBadge(assetType?: string): string {
  if (assetType === 'exchange_fund') return '场内ETF'
  if (assetType === 'otc_fund') return '场外基金'
  return 'A股'
}

export function PaperTradingDesk({
  holdings,
  equity,
  cash,
  orders,
  paperEngine,
  paperSummary,
  paperPositions = [],
  paperEquityCurve = [],
  paperAsOf,
  paperFetching = false,
  paperBindings = [],
  strategyPaperOrders = [],
  signals = [],
  tunedDraft,
  onOpenDraft,
  onSubmitOrder,
  onMatchOrders,
  onCancelOrder,
  onResetAccount,
  onRefreshPortfolio,
  onRefresh,
  connectionMode,
  theme,
  reducedMotion,
}: PaperTradingDeskProps) {
  const [assetType, setAssetType] = useState<PaperAssetType>('stock')
  const [side, setSide] = useState<'BUY' | 'SELL'>(tunedDraft?.side || 'BUY')
  const [orderRoute, setOrderRoute] = useState<'manual' | 'strategy'>('manual')
  const [bindingId, setBindingId] = useState<string>(paperBindings[0]?.id || '')
  const [signalId, setSignalId] = useState<string>(signals[0]?.id || '')
  const [techReason, setTechReason] = useState<string>('UZI 信号 + Buy Zone 人工复核执行')
  const [code, setCode] = useState<string>(tunedDraft?.code || holdings[0]?.code || '002371.SZ')
  const [customName, setCustomName] = useState<string>(holdings[0]?.name || '北方华创')
  const [price, setPrice] = useState<string>((tunedDraft?.price || holdings[0]?.price || 412.8).toFixed(2))
  const [qty, setQty] = useState<string>(String(tunedDraft?.qty || holdings[0]?.suggestedQty || 100))
  const [otcAmount, setOtcAmount] = useState<string>('10000')
  const [otcShares, setOtcShares] = useState<string>('1000')
  const [submitState, setSubmitState] = useState<ButtonMorphState>('idle')
  const [matchState, setMatchState] = useState<ButtonMorphState>('idle')

  const [marketSearch, setMarketSearch] = useState('')
  const [searchResults, setSearchResults] = useState<SecuritySearchResult[]>([])

  useEffect(() => {
    if (!tunedDraft) return
    setAssetType('stock')
    setSide(tunedDraft.side)
    setCode(tunedDraft.code)
    const matched = holdings.find((h) => h.code === tunedDraft.code)
    setCustomName(matched?.name || tunedDraft.code)
    setPrice(tunedDraft.price.toFixed(2))
    setQty(String(tunedDraft.qty))
  }, [tunedDraft, holdings])

  useEffect(() => {
    if (connectionMode !== 'live') return
    const q = marketSearch.trim()
    if (!q) {
      setSearchResults([])
      return
    }
    const t = window.setTimeout(async () => {
      try {
        const res = await cognitradeApi.searchSecurities(q, 5)
        setSearchResults(res.results || [])
      } catch {
        setSearchResults([])
      }
    }, 260)
    return () => window.clearTimeout(t)
  }, [marketSearch, connectionMode])

  const selectedHolding = holdings.find((h) => h.code === code)
  const displayName = selectedHolding?.name || customName || code
  const parsedPrice = Math.max(0, parseFloat(price) || 0)
  const parsedQty = Math.max(0, parseInt(qty, 10) || 0)
  const parsedOtcAmount = Math.max(0, parseFloat(otcAmount) || 0)
  const parsedOtcShares = Math.max(0, parseFloat(otcShares) || 0)
  const notional =
    assetType === 'otc_fund'
      ? side === 'BUY'
        ? parsedOtcAmount
        : parsedOtcShares * parsedPrice
      : parsedPrice * parsedQty

  const handleFetchRealtimeQuote = async (targetCode: string, targetType: PaperAssetType) => {
    if (connectionMode !== 'live' || !targetCode.trim()) return
    try {
      const q = await cognitradeApi.getPaperRealtimeQuote(targetCode.trim(), targetType, true)
      const liveP = q.price ?? q.last_price ?? q.latest_price
      if (q.name) setCustomName(String(q.name))
      if (typeof liveP === 'number' && liveP > 0) {
        setPrice(liveP.toFixed(targetType === 'stock' ? 2 : 4))
        toast.success(`已获取 ${targetCode} ${targetType === 'otc_fund' ? '最新净值' : '实时价'}: ¥${liveP.toFixed(targetType === 'stock' ? 2 : 4)}`)
      }
    } catch (err) {
      toast.info(`未拉取到 ${targetCode} 实时价格，可先手动确认限价`, {
        description: err instanceof Error ? err.message : undefined,
      })
    }
  }

  const handleAssetTypeChange = (nextType: PaperAssetType) => {
    setAssetType(nextType)
    if (nextType === 'exchange_fund') {
      setCode('512480.SH')
      setCustomName('半导体ETF')
      setPrice('0.8070')
      setQty('1000')
      void handleFetchRealtimeQuote('512480.SH', 'exchange_fund')
    } else if (nextType === 'otc_fund') {
      setCode('020464')
      setCustomName('招商中证半导体产业ETF发起式联接A')
      setPrice('3.0747')
      void handleFetchRealtimeQuote('020464', 'otc_fund')
    } else {
      const first = holdings[0]
      if (first) {
        setCode(first.code)
        setCustomName(first.name)
        setPrice(first.price.toFixed(2))
        setQty(String(first.suggestedQty))
      }
    }
  }

  const handleSelectChange = (nextCode: string) => {
    setCode(nextCode)
    const found = holdings.find((h) => h.code === nextCode)
    if (found) {
      setCustomName(found.name)
      setPrice(found.price.toFixed(2))
      setQty(String(found.suggestedQty))
    }
  }

  const handlePickSearchedSecurity = async (item: SecuritySearchResult) => {
    setCode(item.symbol)
    setCustomName(item.name || item.symbol)
    setMarketSearch('')
    setSearchResults([])
    if (typeof item.latest_price === 'number' && item.latest_price > 0) {
      setPrice(item.latest_price.toFixed(2))
      return
    }
    await handleFetchRealtimeQuote(item.symbol, assetType)
  }

  const handleDirectOrder = async () => {
    if (submitState !== 'idle') return
    if (assetType === 'otc_fund') {
      if (side === 'BUY' && parsedOtcAmount < 10) {
        toast.error('场外基金申购金额无效', { description: '单笔申购金额须不少于 10 元' })
        return
      }
      if (side === 'BUY' && parsedOtcAmount > cash) {
        toast.error('可用现金不足', { description: '申购金额超出可用购买力' })
        return
      }
      if (side === 'SELL' && parsedOtcShares <= 0) {
        toast.error('场外基金赎回份额无效', { description: '赎回份额必须大于 0' })
        return
      }
    } else {
      if (parsedPrice <= 0 || parsedQty < 100 || parsedQty % 100 !== 0) {
        toast.error('委托参数不合法', { description: '场内限价委托须大于 0 且为 100 份/股整手' })
        return
      }
      if (side === 'BUY' && notional > cash) {
        toast.error('可用购买力不足', { description: '请调降委托数量或先通过风控抽屉检视' })
        return
      }
    }

    setSubmitState('loading')
    try {
      if (orderRoute === 'strategy') {
        if (connectionMode !== 'live' || !bindingId || !signalId) {
          throw new Error('策略绑定下单须在 Live 模式且具备生效的 Strategy Binding 与 Signal ID')
        }
        await cognitradeApi.submitStrategyPaperOrder(bindingId, {
          signal_id: signalId,
          side: side === 'SELL' ? 'sell' : 'buy',
          quantity: parsedQty,
          technical_reason: techReason.trim() || 'UZI manual confirmed signal order',
          order_type: 'limit',
          limit_price: parsedPrice,
        })
        onRefresh?.()
        toast.success('策略绑定信号单已提交至 VeighNa')
      } else {
        await onSubmitOrder({
          code: code.trim(),
          name: displayName,
          assetType,
          side,
          qty: assetType === 'otc_fund' ? undefined : parsedQty,
          amount: assetType === 'otc_fund' && side === 'BUY' ? parsedOtcAmount : undefined,
          shares: assetType === 'otc_fund' && side === 'SELL' ? parsedOtcShares : undefined,
          orderType:
            assetType === 'otc_fund'
              ? side === 'BUY'
                ? 'nav_subscribe'
                : 'nav_redeem'
              : 'limit',
          price: parsedPrice,
          source:
            assetType === 'otc_fund'
              ? 'OTC 净值申赎台'
              : assetType === 'exchange_fund'
                ? '场内 ETF 通道'
                : connectionMode === 'live'
                  ? 'Paper Desk 人工下单 (Live)'
                  : 'Paper Desk 人工下单',
        })
      }
      setSubmitState('success')
      window.setTimeout(() => setSubmitState('idle'), 950)
    } catch (err) {
      setSubmitState('idle')
      toast.error('提交委托失败', {
        description: err instanceof Error ? err.message : '请检查后端交易引擎连接状态',
      })
    }
  }

  const handleMatchClick = async (forceOtc = false) => {
    if (matchState !== 'idle') return
    setMatchState('loading')
    try {
      await onMatchOrders(forceOtc)
      setMatchState('success')
      window.setTimeout(() => setMatchState('idle'), 900)
    } catch (err) {
      setMatchState('idle')
      toast.error('触发撮合失败', { description: err instanceof Error ? err.message : '' })
    }
  }

  const baseOptions = holdings.map((item) => ({
    value: item.code,
    label: item.code,
    sublabel: item.name,
    badge: `¥${item.price.toFixed(2)}`,
    badgeTone: item.auditLevel === 'ok' ? ('neutral' as const) : ('warning' as const),
  }))
  const selectOptions =
    assetType === 'exchange_fund'
      ? [
          { value: '512480.SH', label: '512480.SH', sublabel: '半导体ETF', badge: 'ETF' },
          { value: '510300.SH', label: '510300.SH', sublabel: '沪深300ETF', badge: 'ETF' },
          { value: '159995.SZ', label: '159995.SZ', sublabel: '芯片ETF', badge: 'ETF' },
        ]
      : assetType === 'otc_fund'
        ? [
            { value: '020464', label: '020464', sublabel: '招商中证半导体产业ETF联接A', badge: '场外' },
            { value: '005827', label: '005827', sublabel: '易方达蓝筹精选混合', badge: '场外' },
          ]
        : selectedHolding
          ? baseOptions
          : [{ value: code, label: code, sublabel: displayName, badge: '自定义' }, ...baseOptions]

  const totalPnl = paperSummary?.total_pnl ?? 0
  const totalRet = paperSummary?.total_return_pct ?? 0
  const unrealizedPnl = paperSummary?.unrealized_pnl ?? 0
  const realizedPnl = paperSummary?.realized_pnl ?? 0
  const dayPnl = paperSummary?.day_pnl ?? 0
  const frozenCash = paperSummary?.frozen_cash ?? 0
  const pendingOtcCount = paperSummary?.pending_otc_count ?? 0

  return (
    <StaggerGroup className="space-y-5">
      <StaggerItem className="flex flex-col justify-between gap-3 sm:flex-row sm:items-center">
        <div>
          <h1 className="text-lg font-bold tracking-tight text-[var(--fg)] sm:text-xl">
            05 · VeighNa 仿真交易与委托审计台
          </h1>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            支持 A 股、场内 ETF（免印花税）、场外基金净值申赎（020464 等）与实时行情浮盈结算
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <TactileButton
            size="sm"
            variant="secondary"
            onClick={() => onRefreshPortfolio?.()}
          >
            <RefreshCw className={`h-3.5 w-3.5 ${paperFetching ? 'animate-spin' : ''}`} />
            <span>{paperFetching ? '刷新报价中...' : '刷新实时收益'}</span>
          </TactileButton>
          <span className="rounded-lg border border-[color-mix(in_srgb,var(--primary)_28%,transparent)] bg-[color-mix(in_srgb,var(--primary)_12%,transparent)] px-2.5 py-1 text-xs text-[var(--primary)] tabular-mono">
            {paperEngine?.versions?.vnpy
              ? `VeighNa v${paperEngine.versions.vnpy} · A股 + ETF + OTC`
              : connectionMode === 'live'
                ? 'VeighNa Live · /api/v2/finance/paper'
                : 'Binding: v2.4-alpha-gate → PaperAccount'}
          </span>
        </div>
      </StaggerItem>

      <StaggerItem className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">仿真账户总权益</div>
          <div className="mt-1 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={equity} prefix="¥" decimals={2} flashOnChange />
          </div>
          <div className={`mt-1 text-xs tabular-mono ${dayPnl >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}`}>
            当日估算盈亏 {dayPnl >= 0 ? '+' : ''}¥{dayPnl.toFixed(2)}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">累计总收益 / 收益率</div>
          <div className={`mt-1 text-2xl font-bold tabular-mono ${totalPnl >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}`}>
            {totalPnl >= 0 ? '+' : ''}¥{totalPnl.toFixed(2)}{' '}
            <span className="text-sm font-semibold">({totalRet ? `${totalRet >= 0 ? '+' : ''}${totalRet.toFixed(2)}%` : '0.00%'})</span>
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            浮盈 ¥{unrealizedPnl.toFixed(2)} · 已实现 ¥{realizedPnl.toFixed(2)}
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">可用购买力 (Cash)</div>
          <div className="mt-1 text-2xl font-bold text-[var(--success)]">
            <RollingNumber value={cash} prefix="¥" decimals={2} flashOnChange />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            冻结/在途资金 ¥{frozenCash.toFixed(2)} · 在途净值单 {pendingOtcCount} 笔
          </div>
        </SpotlightCard>

        <SpotlightCard className="p-4">
          <div className="text-xs text-[var(--muted)]">持仓 / 委托概览</div>
          <div className="mt-1 text-2xl font-bold text-[var(--fg)]">
            <RollingNumber value={orders.length} suffix=" 笔委托" decimals={0} />
          </div>
          <div className="mt-1 text-xs text-[var(--muted)] tabular-mono">
            持仓 {paperPositions.length} 只 · 估值锚 {paperAsOf ? paperAsOf.slice(11, 19) : '实时 15s 轮询'}
          </div>
        </SpotlightCard>
      </StaggerItem>

      {/* Positions & Equity Curve */}
      <StaggerItem className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="linear-surface space-y-3 rounded-2xl p-4 xl:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-[var(--fg)]">实时持仓与浮动盈亏</h2>
              <span className="text-xs text-[var(--muted)]">股票 · 场内 ETF · 场外基金统一按最新报价/净值估值</span>
            </div>
            <span className="text-xs text-[var(--muted)] tabular-mono">
              持仓市值 ¥{(paperSummary?.market_value ?? 0).toFixed(2)}
            </span>
          </div>

          {paperPositions.length > 0 ? (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[640px] border-collapse text-left text-xs">
                <thead>
                  <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                    <th className="py-2 pr-2 font-medium">标的 / 类型</th>
                    <th className="px-2 py-2 text-right font-medium">持仓(可卖)</th>
                    <th className="px-2 py-2 text-right font-medium">成本价</th>
                    <th className="px-2 py-2 text-right font-medium">最新价/净值</th>
                    <th className="px-2 py-2 text-right font-medium">持仓市值</th>
                    <th className="py-2 pl-2 text-right font-medium">浮动盈亏</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border)]">
                  {paperPositions.map((pos) => {
                    const pnl = pos.unrealized_pnl ?? 0
                    const pnlPct = pos.unrealized_pnl_pct ?? 0
                    const priceVal = pos.latest_price ?? pos.market_price ?? 0
                    const avgCost = pos.average_cost ?? pos.avg_cost ?? 0
                    return (
                      <tr key={pos.symbol} className="hover:bg-[color-mix(in_srgb,var(--primary)_5%,transparent)]">
                        <td className="py-2 pr-2">
                          <div className="flex items-center gap-1.5">
                            <span className="rounded bg-[color-mix(in_srgb,var(--primary)_12%,transparent)] px-1.5 py-0.5 text-[11px] text-[var(--primary)]">
                              {assetTypeBadge(pos.asset_type)}
                            </span>
                            <span className="font-semibold text-[var(--fg)]">{pos.name || pos.symbol}</span>
                          </div>
                          <div className="text-[var(--muted)] tabular-mono">{pos.symbol}</div>
                        </td>
                        <td className="px-2 py-2 text-right tabular-mono text-[var(--fg)]">
                          {pos.asset_type === 'otc_fund'
                            ? `${Number(pos.shares ?? pos.quantity).toFixed(2)}份 (${Number(pos.available_quantity ?? 0).toFixed(2)})`
                            : `${pos.quantity} (${pos.available_quantity ?? 0})`}
                        </td>
                        <td className="px-2 py-2 text-right tabular-mono text-[var(--muted)]">
                          ¥{Number(avgCost).toFixed(pos.asset_type === 'stock' ? 2 : 4)}
                        </td>
                        <td className="px-2 py-2 text-right tabular-mono text-[var(--fg)]">
                          <div>¥{Number(priceVal).toFixed(pos.asset_type === 'stock' ? 2 : 4)}</div>
                          {typeof pos.pct_change === 'number' && (
                            <div className={pos.pct_change >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}>
                              {pos.pct_change >= 0 ? '+' : ''}{pos.pct_change.toFixed(2)}%
                            </div>
                          )}
                        </td>
                        <td className="px-2 py-2 text-right tabular-mono text-[var(--fg)]">
                          ¥{pos.market_value.toFixed(2)}
                        </td>
                        <td className={`py-2 pl-2 text-right tabular-mono font-semibold ${pnl >= 0 ? 'text-[var(--success)]' : 'text-[var(--error)]'}`}>
                          <div>{pnl >= 0 ? '+' : ''}¥{pnl.toFixed(2)}</div>
                          <div>({pnlPct >= 0 ? '+' : ''}{pnlPct.toFixed(2)}%)</div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="rounded-xl border border-dashed border-[var(--border)] p-5 text-center text-xs text-[var(--muted)]">
              当前暂无模拟盘持仓；可在下方通过「A 股股票 / 场内 ETF / 场外基金」提交委托后自动生成实时估值与盈亏明细。
            </div>
          )}
        </div>

        <div className="linear-surface space-y-2.5 rounded-2xl p-4">
          <div>
            <h2 className="text-sm font-semibold text-[var(--fg)]">模拟盘实时权益曲线</h2>
            <span className="text-xs text-[var(--muted)]">按实时报价/净值动态记录净值快照</span>
          </div>
          <PaperEquityChart points={paperEquityCurve} theme={theme} reducedMotion={reducedMotion} />
        </div>
      </StaggerItem>

      <StaggerItem className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <SpotlightCard contentClassName="space-y-3.5 p-4">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-[var(--fg)]">委托下单面板</h2>
            <SegmentedTabs
              id="paper-side"
              options={assetType === 'otc_fund' ? OTC_SIDE_OPTIONS : SIDE_OPTIONS}
              value={side}
              onChange={setSide}
              ariaLabel="买卖方向"
            />
          </div>

          <SegmentedTabs
            id="paper-asset-type"
            options={ASSET_TYPE_OPTIONS}
            value={assetType}
            onChange={handleAssetTypeChange}
            ariaLabel="交易品种切换"
            className="w-full justify-between"
          />

          <div className="rounded-lg border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] px-2.5 py-1.5 text-xs text-[var(--muted)]">
            {assetType === 'exchange_fund' && '场内 ETF 规则：100 份一手 · T+1 · 免印花税与过户费'}
            {assetType === 'otc_fund' && '场外基金规则：7×24 提交净值单 · 15:00 截单 · 申购 T+1 / 赎回 T+2 确认份额'}
            {assetType === 'stock' && 'A 股股票规则：100 股一手 · T+1 · 买/卖万 2.5 佣金 + 卖出万 5 印花税'}
          </div>

          <div className="space-y-2.5 text-xs">
            {/* Switch between Manual Paper Order and Strategy Binding Signal Order */}
            {assetType !== 'otc_fund' && (
              <SegmentedTabs
                id="paper-order-route"
                options={[
                  { value: 'manual', label: '自由手动委托' },
                  { value: 'strategy', label: `策略绑定下单 (${strategyPaperOrders.length})` },
                ]}
                value={orderRoute}
                onChange={setOrderRoute}
                ariaLabel="下单通道切换"
                className="w-full justify-between"
              />
            )}

            {orderRoute === 'strategy' && assetType !== 'otc_fund' && (
              <div className="space-y-2 rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_3%,transparent)] p-2.5">
                <CustomSelect
                  id="paper-binding-select"
                  ariaLabel="Paper Strategy Binding"
                  value={bindingId}
                  onChange={setBindingId}
                  className="w-full"
                  options={
                    paperBindings.length > 0
                      ? paperBindings.map((b) => ({
                          value: b.id,
                          label: `基金 ${b.fund_code}`,
                          badge: b.status,
                        }))
                      : [{ value: '', label: '暂无已晋升的 Binding (请先在 04 门禁上线)' }]
                  }
                />
                <CustomSelect
                  id="paper-signal-select"
                  ariaLabel="关联信号 ID"
                  value={signalId}
                  onChange={setSignalId}
                  className="w-full"
                  options={
                    signals.length > 0
                      ? signals.slice(0, 12).map((s) => ({
                          value: s.id,
                          label: `${s.subject_code} (${s.as_of_date})`,
                          badge: s.state,
                        }))
                      : [{ value: '', label: '暂无关联信号' }]
                  }
                />
                <input
                  type="text"
                  value={techReason}
                  onChange={(e) => setTechReason(e.target.value)}
                  placeholder="technical_reason 审计理由"
                  className="w-full rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs text-[var(--fg)] outline-none"
                />
              </div>
            )}

            {/* Search or direct code input */}
            <div className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5">
              <div className="flex items-center gap-1.5">
                <Search className="h-3.5 w-3.5 text-[var(--muted)]" />
                <input
                  type="text"
                  value={marketSearch}
                  onChange={(e) => setMarketSearch(e.target.value)}
                  placeholder="代码/名称搜索，或下方直接输入 ETF/场外基金代码..."
                  className="w-full bg-transparent text-xs text-[var(--fg)] outline-none placeholder:text-[var(--placeholder)]"
                />
              </div>
              {searchResults.length > 0 && (
                <div className="mt-1.5 space-y-1 border-t border-[var(--border)] pt-1.5">
                  {searchResults.map((r) => (
                    <button
                      key={r.symbol}
                      type="button"
                      onClick={() => handlePickSearchedSecurity(r)}
                      className="flex w-full cursor-pointer items-center justify-between rounded px-1.5 py-1 text-left hover:bg-[color-mix(in_srgb,var(--primary)_10%,transparent)]"
                    >
                      <span className="font-semibold text-[var(--fg)] tabular-mono">{r.symbol}</span>
                      <span className="text-[var(--muted)]">{r.name}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <div>
                <label htmlFor="paper-ticker-select" className="mb-1 block text-[var(--muted)]">
                  快捷标的
                </label>
                <CustomSelect
                  id="paper-ticker-select"
                  ariaLabel="标的证券"
                  value={code}
                  onChange={(next) => {
                    handleSelectChange(next)
                    if (assetType !== 'stock') void handleFetchRealtimeQuote(next, assetType)
                  }}
                  className="w-full"
                  options={selectOptions}
                />
              </div>
              <div>
                <label htmlFor="paper-code-input" className="mb-1 block text-[var(--muted)]">
                  直接代码 (可手填查价)
                </label>
                <div className="flex gap-1">
                  <input
                    id="paper-code-input"
                    type="text"
                    value={code}
                    onChange={(e) => setCode(e.target.value)}
                    className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-2.5 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                  <TactileButton
                    size="sm"
                    variant="secondary"
                    onClick={() => void handleFetchRealtimeQuote(code, assetType)}
                  >
                    查价
                  </TactileButton>
                </div>
              </div>
            </div>

            {assetType === 'otc_fund' ? (
              <div className="grid grid-cols-2 gap-2.5">
                <div>
                  <label htmlFor="paper-price-input" className="mb-1 block text-[var(--muted)]">
                    参考单位净值 (CNY)
                  </label>
                  <input
                    id="paper-price-input"
                    type="number"
                    step="0.0001"
                    value={price}
                    onChange={(e) => setPrice(e.target.value)}
                    className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
                {side === 'BUY' ? (
                  <div>
                    <label htmlFor="paper-otc-amount" className="mb-1 block text-[var(--muted)]">
                      申购金额 (元, ≥10)
                    </label>
                    <input
                      id="paper-otc-amount"
                      type="number"
                      step="100"
                      min="10"
                      value={otcAmount}
                      onChange={(e) => setOtcAmount(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                    />
                  </div>
                ) : (
                  <div>
                    <label htmlFor="paper-otc-shares" className="mb-1 block text-[var(--muted)]">
                      赎回份额 (份)
                    </label>
                    <input
                      id="paper-otc-shares"
                      type="number"
                      step="10"
                      min="0.01"
                      value={otcShares}
                      onChange={(e) => setOtcShares(e.target.value)}
                      className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                    />
                  </div>
                )}
              </div>
            ) : (
              <div className="grid grid-cols-2 gap-2.5">
                <div>
                  <label htmlFor="paper-price-input" className="mb-1 block text-[var(--muted)]">
                    限价 (CNY)
                  </label>
                  <input
                    id="paper-price-input"
                    type="number"
                    step={assetType === 'exchange_fund' ? '0.001' : '0.01'}
                    value={price}
                    onChange={(e) => setPrice(e.target.value)}
                    className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
                <div>
                  <label htmlFor="paper-qty-input" className="mb-1 block text-[var(--muted)]">
                    {assetType === 'exchange_fund' ? '份额 (100整手)' : '股数 (100整手)'}
                  </label>
                  <input
                    id="paper-qty-input"
                    type="number"
                    step="100"
                    min="100"
                    value={qty}
                    onChange={(e) => setQty(e.target.value)}
                    className="w-full rounded-xl border border-[var(--border)] bg-[var(--surface)] px-3 py-2 text-xs text-[var(--fg)] tabular-mono outline-none"
                  />
                </div>
              </div>
            )}

            <div className="flex items-center justify-between rounded-xl border border-[var(--border)] bg-[color-mix(in_srgb,var(--fg)_4%,transparent)] p-2.5">
              <span className="text-[var(--muted)]">
                {assetType === 'otc_fund'
                  ? side === 'BUY'
                    ? '预计确认份额'
                    : '预计赎回金额'
                  : '预估成交金额'}
              </span>
              <span className="font-semibold text-[var(--fg)] tabular-mono">
                {assetType === 'otc_fund' && side === 'BUY' && parsedPrice > 0
                  ? `${((parsedOtcAmount * 0.9985) / parsedPrice).toFixed(2)} 份`
                  : <RollingNumber value={notional} prefix="¥" decimals={2} />}
              </span>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2 pt-1">
            <TactileButton variant="secondary" onClick={() => onOpenDraft(selectedHolding ? code : holdings[0].code)}>
              <ShieldAlert className="h-3.5 w-3.5" />
              <span>打开风控复核抽屉</span>
            </TactileButton>
            <TactileButton
              variant="primary"
              morphState={submitState}
              loadingLabel="写入委托簿..."
              successLabel="已提交"
              onClick={handleDirectOrder}
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              <span>{assetType === 'otc_fund' ? (side === 'BUY' ? '提交净值申购' : '提交净值赎回') : '人工确认下单'}</span>
            </TactileButton>
          </div>
        </SpotlightCard>

        <div className="linear-surface space-y-3 rounded-2xl p-4 xl:col-span-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-[var(--fg)]">VeighNa 仿真委托簿与审计日志</h2>
              <span className="text-xs text-[var(--muted)] tabular-mono">Order Book · Live State</span>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <TactileButton
                size="sm"
                variant="secondary"
                morphState={matchState}
                loadingLabel="撮合中..."
                successLabel="已撮合"
                onClick={() => handleMatchClick(false)}
              >
                <Play className="h-3.5 w-3.5 text-[var(--success)]" />
                <span>触发撮合</span>
              </TactileButton>
              {pendingOtcCount > 0 && (
                <TactileButton
                  size="sm"
                  variant="secondary"
                  onClick={() => handleMatchClick(true)}
                >
                  <CheckCircle2 className="h-3.5 w-3.5 text-[var(--primary)]" />
                  <span>确认在途净值单 ({pendingOtcCount})</span>
                </TactileButton>
              )}
              <TactileButton
                size="sm"
                variant="secondary"
                onClick={() => onResetAccount(1_000_000)}
              >
                <RotateCcw className="h-3.5 w-3.5" />
                <span>重置账户</span>
              </TactileButton>
            </div>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full min-w-[620px] border-collapse text-left text-sm">
              <thead>
                <tr className="border-b border-[var(--border)] text-xs text-[var(--muted)]">
                  <th className="py-2 pr-3 font-medium">委托编号</th>
                  <th className="px-3 py-2 font-medium">标的 / 品种</th>
                  <th className="px-3 py-2 font-medium">方向 / 数量</th>
                  <th className="px-3 py-2 font-medium">限价 / 净值</th>
                  <th className="px-3 py-2 font-medium">来源与风控签名</th>
                  <th className="px-3 py-2 font-medium">状态</th>
                  <th className="py-2 pl-3 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {orders.map((o) => {
                  const isBuy = o.side === 'BUY'
                  const lowerSt = o.status.toLowerCase()
                  const isFilled = lowerSt.includes('fill')
                  const isCancelled = lowerSt.includes('cancel')
                  const canCancel = !isFilled && !isCancelled
                  return (
                    <tr key={o.id} className="hover:bg-[color-mix(in_srgb,var(--primary)_5%,transparent)]">
                      <td className="py-2.5 pr-3 text-xs text-[var(--fg)] tabular-mono">{o.id}</td>
                      <td className="px-3 py-2.5">
                        <div className="flex items-center gap-1.5">
                          <span className="rounded bg-[color-mix(in_srgb,var(--fg)_6%,transparent)] px-1 py-0.5 text-[11px] text-[var(--muted)]">
                            {assetTypeBadge(o.assetType)}
                          </span>
                          <span className="text-xs font-semibold text-[var(--fg)]">{o.name}</span>
                        </div>
                        <div className="text-xs text-[var(--muted)] tabular-mono">{o.code}</div>
                      </td>
                      <td className="px-3 py-2.5">
                        <span
                          className={`rounded px-1.5 py-0.5 text-xs tabular-mono ${
                            isBuy
                              ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                              : 'bg-[color-mix(in_srgb,var(--error)_14%,transparent)] text-[var(--error)]'
                          }`}
                        >
                          {o.side}
                        </span>
                        <span className="ml-1.5 text-xs text-[var(--fg)] tabular-mono">
                          {o.assetType === 'otc_fund'
                            ? o.amount
                              ? `¥${o.amount.toFixed(0)}${o.shares ? ` (${o.shares.toFixed(2)}份)` : ''}`
                              : `${(o.shares ?? o.qty).toFixed(2)} 份`
                            : `${o.qty} ${o.assetType === 'exchange_fund' ? '份' : '股'}`}
                        </span>
                      </td>
                      <td className="px-3 py-2.5 text-xs text-[var(--fg)] tabular-mono">
                        ¥{Number(o.price).toFixed(o.assetType === 'stock' ? 2 : 4)}
                      </td>
                      <td className="px-3 py-2.5 text-xs text-[var(--muted)]">
                        <div>{o.source}</div>
                        {o.confirmDate && o.status === 'pending_nav' && (
                          <div className="tabular-mono">确认日 {o.confirmDate}</div>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        <span
                          className={`rounded px-2 py-0.5 text-xs tabular-mono ${
                            isFilled
                              ? 'bg-[color-mix(in_srgb,var(--success)_14%,transparent)] text-[var(--success)]'
                              : isCancelled
                                ? 'bg-[color-mix(in_srgb,var(--fg)_7%,transparent)] text-[var(--muted)]'
                                : 'bg-[color-mix(in_srgb,var(--primary)_14%,transparent)] text-[var(--primary)]'
                          }`}
                        >
                          {o.status}
                        </span>
                      </td>
                      <td className="py-2.5 pl-3 text-right">
                        {canCancel ? (
                          <TactileButton
                            size="sm"
                            variant="ghost"
                            aria-label={`撤单 ${o.id}`}
                            onClick={() => onCancelOrder(o.id)}
                          >
                            <XCircle className="h-3.5 w-3.5 text-[var(--error)]" />
                            <span>撤单</span>
                          </TactileButton>
                        ) : (
                          <span className="text-xs text-[var(--muted)]">—</span>
                        )}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      </StaggerItem>
    </StaggerGroup>
  )
}

