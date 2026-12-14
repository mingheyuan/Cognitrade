import { useQuery, useQueryClient } from '@tanstack/react-query'
import { cognitradeApi, getStoredToken } from './api'
import { SEED_HOLDINGS, SEED_ORDERS } from '../data/seedData'
import type {
  HoldingItem,
  MarketDataBundle,
  PaperOrderBackendRecord,
  PaperOrderItem,
  RunRecord,
  StrategyBacktestRecord,
  StrategyRecord,
  SystemStatusResponse,
  TradeSignalRecord,
  UziFactorCatalogItem,
  UziFactorsResponse,
} from '../types/quant'

const KNOWN_EQUITY_CATALOG: Record<string, { name: string; weight: number }> = {
  '300604.SZ': { name: '长川科技', weight: 8.59 },
  '688120.SH': { name: '华海清科', weight: 7.26 },
  '688361.SH': { name: '中科飞测', weight: 6.91 },
  '688981.SH': { name: '中芯国际', weight: 4.43 },
  '688200.SH': { name: '华峰测控', weight: 4.2 },
}

function normalizeEquitySymbol(raw: string, bundles?: MarketDataBundle[]): string {
  const clean = raw.trim().toUpperCase()
  if (!clean) return ''
  if (clean.includes('.')) return clean
  const bare = clean.slice(0, 6)
  const matchedBundle = bundles?.find((b) => b.symbol.includes('.') && b.symbol.toUpperCase().startsWith(`${bare}.`))
  if (matchedBundle) return matchedBundle.symbol.toUpperCase()
  if (/^\d{6}$/.test(bare)) {
    if (bare.startsWith('6') || bare.startsWith('5') || bare.startsWith('9')) return `${bare}.SH`
    if (bare.startsWith('4') || bare.startsWith('8')) return `${bare}.BJ`
    return `${bare}.SZ`
  }
  return clean
}

function deriveBuyZone(
  entry?: number,
  stop?: number,
  fallback?: [number, number, number, number],
): [number, number, number, number] {
  if (typeof entry === 'number' && entry > 0) {
    const low =
      typeof stop === 'number' && stop > 0 && stop < entry ? Math.round(stop) : Math.round(entry * 0.92)
    const mid = Math.round((low + entry) / 2)
    const high = Math.round(entry)
    const cap = Math.round(entry * 1.08)
    return [low, mid, high, cap]
  }
  return fallback ?? [0, 0, 0, 0]
}

function parsePanelVote(
  verdictLabel: string | undefined,
  fallback: [number, number, number],
): [number, number, number] {
  if (!verdictLabel) return fallback
  const bullMatch = verdictLabel.match(/(\d+)\s*派看多/)
  const bearMatch = verdictLabel.match(/(\d+)\s*派看空/)
  if (!bullMatch && !bearMatch) return fallback
  const bull = bullMatch ? Number(bullMatch[1]) : 0
  const bear = bearMatch ? Number(bearMatch[1]) : 0
  const b = Math.min(12, Math.max(0, bull))
  const k = Math.min(12 - b, Math.max(0, bear))
  const n = Math.max(0, 12 - b - k)
  return [b, n, k]
}

function buildDynamicQual6(
  name: string,
  score: number,
  gaps: string[],
  verdict?: string,
): HoldingItem['qual6'] {
  const base = Math.round(score || 50)
  const clamp = (v: number) => Math.max(25, Math.min(95, v))
  const verdictText = verdict || '中性跟踪，关注季度基本面兑现节奏。'
  return [
    { title: '产业景气与壁垒', score: clamp(base + 14), note: `${name} 所属半导体核心环节，受益国产替代与晶圆厂扩产。` },
    { title: '订单与在手能见度', score: clamp(base + 10), note: `${verdictText}` },
    { title: '现金流与盈利质量', score: clamp(base + 5), note: '跟踪经营性净现金流与研发费用投入产出比。' },
    { title: '治理结构与激励', score: clamp(base + 8), note: '核心技术团队稳定，股权激励绑定长期增长。' },
    { title: '估值安全边际', score: clamp(base + 2), note: '结合 Buy Zone 与止损位动态评估赔率空间。' },
    {
      title: '尾部风险可控性',
      score: gaps.length > 0 ? clamp(base - 4) : clamp(base + 6),
      note:
        gaps.length > 0
          ? `存在 ${gaps.join(' / ')} 冻结引用缺口，须人工复核补采后确认。`
          : 'PIT 多源证据链完整，风险项可控。',
    },
  ]
}

function mapBackendOrder(o: PaperOrderBackendRecord): PaperOrderItem {
  const code = o.symbol
  const matched = SEED_HOLDINGS.find((h) => h.code.startsWith(code) || code.startsWith(h.code.slice(0, 6)))
  const norm = normalizeEquitySymbol(code)
  const catalog = KNOWN_EQUITY_CATALOG[norm]
  const atype = o.asset_type
  return {
    id: String(o.order_id || o.id || o.client_order_id || 'VN-LIVE'),
    code,
    name: o.name || matched?.name || catalog?.name || code,
    assetType: atype,
    side: o.side.toLowerCase() === 'sell' ? 'SELL' : 'BUY',
    qty: Number(o.quantity || 0),
    amount: o.amount ?? null,
    shares: o.shares ?? null,
    price: Number(o.fill_price || o.limit_price || o.avg_fill_price || matched?.price || 0),
    source: atype === 'otc_fund' ? 'OTC NAV Ledger' : atype === 'exchange_fund' ? 'VeighNa ETF' : 'VeighNa Live API',
    status: o.status,
    confirmDate: o.confirm_date,
    createdAt: o.created_at,
  }
}

function hydrateHoldingsWithLive(
  bundles: MarketDataBundle[] | undefined,
  signals: TradeSignalRecord[] | undefined,
): HoldingItem[] {
  const seenBareCodes = new Set<string>()

  const hydratedSeeds = SEED_HOLDINGS.map((seed) => {
    const bare = seed.code.slice(0, 6)
    seenBareCodes.add(bare)
    const liveBundle = bundles?.find((b) => b.symbol === seed.code || b.symbol.startsWith(`${bare}.`))
    const liveSignal = signals?.find((s) => s.subject_code === bare || s.subject_code === seed.code)

    const fallbackDims = liveBundle?.uzi_integrity?.fallback_dims?.map((d) => d.dim) || []
    const mergedGaps = fallbackDims.length > 0 ? fallbackDims : seed.sourceGaps
    const liveCrit = liveBundle?.uzi_integrity?.critical_count ?? seed.criticalCount
    const hasWarn = liveCrit > 0 || mergedGaps.length > 0

    const entryPrice = liveSignal?.execution_plan?.prices?.entry
    const stopPrice = liveSignal?.execution_plan?.prices?.stop
    const liveScore = liveSignal?.execution_plan?.native_overall_score
    const verdictLabel = liveSignal?.execution_plan?.native_verdict_label

    return {
      ...seed,
      sourceGaps: mergedGaps,
      criticalCount: liveCrit,
      auditLevel: hasWarn ? 'warn' : seed.auditLevel,
      auditStatus:
        liveBundle?.uzi_integrity?.ok === true && !hasWarn
          ? `${liveBundle.ready_dimension_count}/${liveBundle.expected_dimension_count} Ready`
          : hasWarn && mergedGaps.length > 0
            ? `source_gap (${mergedGaps.length}维)`
            : seed.auditStatus,
      uziScore: typeof liveScore === 'number' && liveScore > 0 ? liveScore : seed.uziScore,
      price: typeof entryPrice === 'number' && entryPrice > 0 ? entryPrice : seed.price,
      buyZone: deriveBuyZone(entryPrice, stopPrice, seed.buyZone),
      panelVote: parsePanelVote(verdictLabel, seed.panelVote),
      signalId: liveSignal?.id,
      signalTag: verdictLabel
        ? `${verdictLabel} (${liveSignal?.as_of_date || 'Live'})`
        : seed.signalTag,
    }
  })

  const extraSymbolsMap = new Map<string, string>()
  for (const b of bundles || []) {
    if (!b.symbol || !b.symbol.includes('.')) continue
    const bare = b.symbol.slice(0, 6)
    if (seenBareCodes.has(bare) || extraSymbolsMap.has(bare)) continue
    extraSymbolsMap.set(bare, normalizeEquitySymbol(b.symbol, bundles))
  }
  for (const s of signals || []) {
    if (!s.subject_code) continue
    const clean = s.subject_code.trim().toUpperCase()
    const bare = clean.slice(0, 6)
    if (!/^\d{6}$/.test(bare) || seenBareCodes.has(bare) || extraSymbolsMap.has(bare)) continue
    extraSymbolsMap.set(bare, normalizeEquitySymbol(clean, bundles))
  }

  const extraHoldings: HoldingItem[] = []
  for (const [bare, fullCode] of extraSymbolsMap.entries()) {
    const liveBundle = bundles?.find((b) => b.symbol === fullCode || b.symbol.startsWith(`${bare}.`))
    const liveSignal = signals?.find((s) => s.subject_code === bare || s.subject_code === fullCode)

    const fallbackDims = liveBundle?.uzi_integrity?.fallback_dims?.map((d) => d.dim) || []
    const liveCrit = liveBundle?.uzi_integrity?.critical_count ?? 0
    const hasWarn = liveCrit > 0 || fallbackDims.length > 0
    const readyCount = liveBundle?.ready_dimension_count ?? 0
    const expectedCount = liveBundle?.expected_dimension_count ?? 22

    const entryPrice = liveSignal?.execution_plan?.prices?.entry
    const stopPrice = liveSignal?.execution_plan?.prices?.stop
    const liveScore = liveSignal?.execution_plan?.native_overall_score
    const verdictLabel = liveSignal?.execution_plan?.native_verdict_label
    const verdict = liveSignal?.execution_plan?.native_verdict

    const score = typeof liveScore === 'number' && liveScore > 0 ? liveScore : 50
    const price = typeof entryPrice === 'number' && entryPrice > 0 ? entryPrice : 100
    const catalog = KNOWN_EQUITY_CATALOG[fullCode]
    const name = catalog?.name || fullCode
    const weight = catalog?.weight ?? 0

    const side: 'BUY' | 'SELL' =
      verdict?.toUpperCase().includes('SELL') || verdictLabel?.includes('看空') && !verdictLabel?.includes('谨慎')
        ? 'SELL'
        : 'BUY'

    extraHoldings.push({
      code: fullCode,
      name,
      weight,
      price,
      changePct: 0,
      uziScore: score,
      auditStatus:
        liveBundle?.uzi_integrity?.ok === true && !hasWarn
          ? `${readyCount}/${expectedCount} Ready`
          : fallbackDims.length > 0
            ? `source_gap (${fallbackDims.length}维)`
            : liveCrit > 0
              ? `${liveCrit} Critical`
              : `${readyCount || 21}/${expectedCount || 22} Ready`,
      auditLevel: hasWarn ? 'warn' : 'ok',
      criticalCount: liveCrit,
      sourceGaps: fallbackDims,
      buyZone: deriveBuyZone(entryPrice, stopPrice, [
        Math.round(price * 0.9),
        Math.round(price * 0.96),
        Math.round(price),
        Math.round(price * 1.08),
      ]),
      promptChars: 380000,
      side,
      suggestedQty: 100,
      signalId: liveSignal?.id,
      signalTag: verdictLabel
        ? `${verdictLabel} (${liveSignal?.as_of_date || 'Live'})`
        : liveSignal?.state || 'Live PIT 已同步',
      panelVote: parsePanelVote(verdictLabel, [3, 6, 3]),
      qual6: buildDynamicQual6(name, score, fallbackDims, verdictLabel),
    })
  }

  return [...hydratedSeeds, ...extraHoldings]
}

export function useQuantWorkspaceData() {
  const queryClient = useQueryClient()
  const hasToken = Boolean(getStoredToken())

  const statusQuery = useQuery<SystemStatusResponse>({
    queryKey: ['system-status'],
    queryFn: cognitradeApi.getSystemStatus,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const runsQuery = useQuery<RunRecord[]>({
    queryKey: ['runs'],
    queryFn: () => cognitradeApi.listRuns(8),
    enabled: hasToken,
    retry: false,
    staleTime: 20_000,
  })

  const bundlesQuery = useQuery<{ items: MarketDataBundle[]; total_count: number }>({
    queryKey: ['market-bundles'],
    queryFn: () => cognitradeApi.listBundles(50),
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const signalsQuery = useQuery<{ signals: TradeSignalRecord[] }>({
    queryKey: ['trade-signals'],
    queryFn: cognitradeApi.listTradeSignals,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const strategiesQuery = useQuery<{ strategies: StrategyRecord[] }>({
    queryKey: ['strategies'],
    queryFn: () => cognitradeApi.listStrategies(false),
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const backtestsQuery = useQuery<{ backtests: StrategyBacktestRecord[] }>({
    queryKey: ['backtests'],
    queryFn: cognitradeApi.listBacktests,
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const paperPortfolioQuery = useQuery({
    queryKey: ['paper-portfolio'],
    queryFn: () => cognitradeApi.getPaperPortfolio(true),
    enabled: hasToken,
    retry: false,
    staleTime: 10_000,
    refetchInterval: 15_000,
  })

  const paperOrdersQuery = useQuery({
    queryKey: ['paper-orders'],
    queryFn: () => cognitradeApi.listPaperOrders(50),
    enabled: hasToken,
    retry: false,
    staleTime: 15_000,
  })

  const chatThreadsQuery = useQuery({
    queryKey: ['chat-threads'],
    queryFn: () => cognitradeApi.listChatThreads(20),
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const paperEngineQuery = useQuery({
    queryKey: ['paper-engine'],
    queryFn: cognitradeApi.getPaperEngine,
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const collectionJobsQuery = useQuery({
    queryKey: ['collection-jobs'],
    queryFn: () => cognitradeApi.listCollectionJobs(20),
    enabled: hasToken,
    retry: false,
    staleTime: 20_000,
  })

  const providersQuery = useQuery({
    queryKey: ['market-providers'],
    queryFn: cognitradeApi.listProviders,
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const subscriptionsQuery = useQuery({
    queryKey: ['market-subscriptions'],
    queryFn: cognitradeApi.listSubscriptions,
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const assignmentsQuery = useQuery({
    queryKey: ['strategy-assignments'],
    queryFn: cognitradeApi.listAssignments,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const verificationsQuery = useQuery({
    queryKey: ['strategy-verifications'],
    queryFn: cognitradeApi.listVerifications,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const dailyReportSetsQuery = useQuery({
    queryKey: ['daily-report-sets'],
    queryFn: cognitradeApi.listDailyReportSets,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const reportJobsQuery = useQuery({
    queryKey: ['report-jobs'],
    queryFn: () => cognitradeApi.listReportJobs(30),
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const paperBindingsQuery = useQuery({
    queryKey: ['paper-bindings'],
    queryFn: cognitradeApi.listPaperStrategyBindings,
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const strategyPaperOrdersQuery = useQuery({
    queryKey: ['strategy-paper-orders'],
    queryFn: () => cognitradeApi.listStrategyPaperOrders(),
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const domainPacksQuery = useQuery({
    queryKey: ['admin-domain-packs'],
    queryFn: cognitradeApi.listDomainPacks,
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const memoriesQuery = useQuery({
    queryKey: ['admin-memories'],
    queryFn: () => cognitradeApi.listMemory(25),
    enabled: hasToken,
    retry: false,
    staleTime: 30_000,
  })

  const factorCatalogQuery = useQuery<{
    total_count: number
    groups: Array<{ id: string; label: string }>
    factors: UziFactorCatalogItem[]
  }>({
    queryKey: ['factor-catalog'],
    queryFn: cognitradeApi.getFactorCatalog,
    enabled: hasToken,
    retry: false,
    staleTime: 120_000,
  })

  const uziFactorsQuery = useQuery<UziFactorsResponse>({
    queryKey: ['uzi-factors'],
    queryFn: () => cognitradeApi.getUziFactors(),
    enabled: hasToken,
    retry: false,
    staleTime: 60_000,
  })

  const isLiveConnected = hasToken && statusQuery.isSuccess

  const holdings = hydrateHoldingsWithLive(
    bundlesQuery.data?.items,
    signalsQuery.data?.signals,
  )

  const latestRun = runsQuery.data?.[0] || statusQuery.data?.recent_runs?.[0]

  const liveOrders =
    isLiveConnected && paperOrdersQuery.data?.orders
      ? paperOrdersQuery.data.orders.map(mapBackendOrder)
      : null

  const liveCash =
    paperPortfolioQuery.data?.summary?.cash ?? paperPortfolioQuery.data?.account?.cash
  const liveEquity =
    paperPortfolioQuery.data?.summary?.equity ??
    paperPortfolioQuery.data?.summary?.total_equity ??
    paperPortfolioQuery.data?.account?.cash

  return {
    hasToken,
    isLiveConnected,
    connectionMode: isLiveConnected ? ('live' as const) : ('snapshot' as const),
    systemStatus: statusQuery.data,
    latestRun,
    runs: runsQuery.data || [],
    chatThreads: chatThreadsQuery.data || [],
    paperEngine: paperEngineQuery.data,
    paperPortfolio: paperPortfolioQuery.data,
    paperPortfolioFetching: paperPortfolioQuery.isFetching,
    paperPositions: paperPortfolioQuery.data?.positions || [],
    paperSummary: paperPortfolioQuery.data?.summary,
    paperEquityCurve: paperPortfolioQuery.data?.equity_curve || [],
    refreshPaperPortfolio: () => paperPortfolioQuery.refetch(),
    collectionJobs: collectionJobsQuery.data?.items || [],
    providers: providersQuery.data?.items || [],
    subscriptions: subscriptionsQuery.data?.items || [],
    assignments: assignmentsQuery.data?.assignments || [],
    verifications: verificationsQuery.data?.verifications || [],
    dailyReportSets: dailyReportSetsQuery.data?.report_sets || [],
    reportJobs: reportJobsQuery.data?.jobs || [],
    paperBindings: paperBindingsQuery.data?.bindings || [],
    strategyPaperOrders: strategyPaperOrdersQuery.data?.orders || [],
    factorCatalog: factorCatalogQuery.data?.factors || [],
    uziFactors: uziFactorsQuery.data,
    domainPacks: domainPacksQuery.data || [],
    memories: memoriesQuery.data || [],
    bundles: bundlesQuery.data?.items || [],
    bundlesTotal: bundlesQuery.data?.total_count ?? 45,
    signals: signalsQuery.data?.signals || [],
    strategies: strategiesQuery.data?.strategies || [],
    backtests: backtestsQuery.data?.backtests || [],
    holdings,
    liveOrders: liveOrders ?? SEED_ORDERS,
    hasLiveOrders: Boolean(liveOrders && liveOrders.length > 0),
    liveCash,
    liveEquity,
    refreshAll: () => queryClient.invalidateQueries(),
  }
}
