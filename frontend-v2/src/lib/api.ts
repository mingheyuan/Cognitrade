import type {
  BacktestMode,
  ChatThreadRecord,
  CollectionJobRecord,
  CoverageResponse,
  CreateCollectionJobPayload,
  CreateHoldingReportsPayload,
  CreateReportManifestPayload,
  CreateRunPayload,
  DailyReportSetRecord,
  DomainPackRecord,
  HoldingReportBatchRecord,
  MarketDataBundle,
  MarketDataProviderRecord,
  MarketDataSubscriptionRecord,
  MemoryRecord,
  PaperEngineStatus,
  PaperOrderBackendRecord,
  PaperPortfolioResponse,
  PaperStrategyBindingRecord,
  PlacePaperOrderPayload,
  QuoteResponse,
  ReportJobRecord,
  RunApprovalRecord,
  RunDetailResponse,
  RunEventItem,
  RunRecord,
  RunStepsResponse,
  SecuritySearchResult,
  StrategyAssignmentRecord,
  StrategyBacktestDetailRecord,
  StrategyBacktestRecord,
  StrategyDetailResponse,
  StrategyEventRecord,
  StrategyPaperOrderRecord,
  StrategyRecord,
  StrategyVerificationRecord,
  StrategyVersionRecord,
  SystemStatusResponse,
  TradeSignalRecord,
  UziFactorCatalogItem,
  UziFactorsResponse,
} from '../types/quant'

const TOKEN_STORAGE_KEY = 'cognitrade.api.token'
const BASE_STORAGE_KEY = 'cognitrade.v2.apiBase'

export function getStoredToken(): string {
  try {
    return sessionStorage.getItem(TOKEN_STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

export function setStoredToken(token: string): void {
  try {
    const trimmed = token.trim()
    if (trimmed) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, trimmed)
    } else {
      sessionStorage.removeItem(TOKEN_STORAGE_KEY)
    }
  } catch {
    // ignore storage restriction
  }
}

export function getStoredApiBase(): string {
  // Pages accepts an API v1 endpoint, while each request supplies its own version.
  const configured: string | undefined = import.meta.env.VITE_COGNITRADE_API_BASE_URL
  const root = configured?.trim().replace(/\/+$/, '').replace(/\/api\/v1$/, '') ?? ''
  try {
    return localStorage.getItem(BASE_STORAGE_KEY)?.trim().replace(/\/+$/, '') || root
  } catch {
    return root
  }
}

export function setStoredApiBase(baseUrl: string): void {
  try {
    const cleaned = baseUrl.trim().replace(/\/+$/, '')
    if (cleaned) {
      localStorage.setItem(BASE_STORAGE_KEY, cleaned)
    } else {
      localStorage.removeItem(BASE_STORAGE_KEY)
    }
  } catch {
    // ignore
  }
}

export class CognitradeApiError extends Error {
  status: number
  code: string

  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

async function requestRaw(path: string, init: RequestInit = {}): Promise<Response> {
  const base = getStoredApiBase()
  const token = getStoredToken()
  const headers = new Headers(init.headers || {})
  if (!headers.has('Content-Type') && init.body) {
    headers.set('Content-Type', 'application/json')
  }
  if (token) {
    headers.set('Authorization', `Bearer ${token}`)
  }

  const res = await fetch(`${base}${path}`, {
    ...init,
    headers,
  })

  if (!res.ok) {
    let code = `http_${res.status}`
    let msg = `请求失败 (${res.status})`
    try {
      const errBody = await res.json()
      code = String(errBody?.error?.code || errBody?.code || code)
      msg = String(errBody?.error?.message || errBody?.detail || errBody?.message || msg)
    } catch {
      // ignore non-json body
    }
    throw new CognitradeApiError(res.status, code, msg)
  }

  return res
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await requestRaw(path, init)
  return res.json() as Promise<T>
}

export const cognitradeApi = {
  // System
  getSystemStatus: () => requestJson<SystemStatusResponse>('/api/v1/system/status'),

  // Research Runs & Inspection
  listRuns: (limit = 20) => requestJson<RunRecord[]>(`/api/v1/runs?limit=${limit}`),
  createRun: (payload: CreateRunPayload) =>
    requestJson<{ run_id?: string; request_id?: string; status?: string; [k: string]: unknown }>(
      '/api/v1/runs',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  getRunDetail: (runId: string) =>
    requestJson<RunDetailResponse>(`/api/v1/runs/${encodeURIComponent(runId)}`),
  getRunSteps: (runId: string) =>
    requestJson<RunStepsResponse>(`/api/v1/runs/${encodeURIComponent(runId)}/steps`),
  getRunArtifacts: (runId: string, artifactType?: string) => {
    const qs = artifactType ? `?artifact_type=${encodeURIComponent(artifactType)}` : ''
    return requestJson<Record<string, unknown>>(
      `/api/v1/runs/${encodeURIComponent(runId)}/artifacts${qs}`,
    )
  },
  getRunEvents: (runId: string) =>
    requestJson<RunEventItem[] | { events: RunEventItem[] }>(
      `/api/v1/runs/${encodeURIComponent(runId)}/events`,
    ),
  getRunTrace: (runId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/runs/${encodeURIComponent(runId)}/trace`),
  getRunReplay: (runId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/runs/${encodeURIComponent(runId)}/replay`),
  getRunMetrics: (runId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/runs/${encodeURIComponent(runId)}/metrics`),
  cancelRun: (runId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
      method: 'POST',
    }),
  rerunFromNode: (runId: string, fromNode: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/runs/${encodeURIComponent(runId)}/reruns`, {
      method: 'POST',
      body: JSON.stringify({ from_node: fromNode }),
    }),
  fetchRunReport: async (
    runId: string,
    format: 'html' | 'one-liner' | 'pdf' | 'share-card' | 'war-report',
    symbol?: string,
  ): Promise<{ contentType: string; text?: string; blob?: Blob }> => {
    const qs = new URLSearchParams({ format })
    if (symbol?.trim()) qs.set('symbol', symbol.trim())
    const res = await requestRaw(`/api/v1/runs/${encodeURIComponent(runId)}/report?${qs.toString()}`)
    const ct = res.headers.get('content-type') || ''
    if (ct.includes('text/') || ct.includes('application/json') || format === 'html' || format === 'one-liner') {
      return { contentType: ct, text: await res.text() }
    }
    return { contentType: ct, blob: await res.blob() }
  },

  // Multi-turn Chat Threads
  listChatThreads: (limit = 20) =>
    requestJson<ChatThreadRecord[]>(`/api/v1/chat/threads?limit=${limit}`),
  createChatThread: () =>
    requestJson<ChatThreadRecord>('/api/v1/chat/threads', { method: 'POST' }),
  getChatThread: (threadId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/chat/threads/${encodeURIComponent(threadId)}`),
  renameChatThread: (threadId: string, threadLabel: string) =>
    requestJson<ChatThreadRecord>(`/api/v1/chat/threads/${encodeURIComponent(threadId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ thread_label: threadLabel }),
    }),
  submitChatResearch: (
    threadId: string,
    payload: { user_query: string; intent?: string | null; constraints?: Record<string, unknown> },
  ) =>
    requestJson<Record<string, unknown>>(
      `/api/v1/chat/threads/${encodeURIComponent(threadId)}/runs`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  forkChatThread: (threadId: string) =>
    requestJson<ChatThreadRecord>(`/api/v1/chat/threads/${encodeURIComponent(threadId)}/forks`, {
      method: 'POST',
    }),
  archiveChatThread: (threadId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/chat/threads/${encodeURIComponent(threadId)}/archive`, {
      method: 'POST',
    }),
  compactChatThread: (threadId: string) =>
    requestJson<Record<string, unknown>>(`/api/v1/chat/threads/${encodeURIComponent(threadId)}/compact`, {
      method: 'POST',
    }),

  // Fund Holding Reports
  createHoldingReports: (sourceRunId: string, payload: CreateHoldingReportsPayload) =>
    requestJson<HoldingReportBatchRecord>(
      `/api/v1/runs/${encodeURIComponent(sourceRunId)}/holding-reports`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    ),
  listHoldingReportBatches: (sourceRunId: string) =>
    requestJson<HoldingReportBatchRecord[]>(
      `/api/v1/runs/${encodeURIComponent(sourceRunId)}/holding-report-batches`,
    ),
  getHoldingReportBatch: (batchId: string) =>
    requestJson<HoldingReportBatchRecord>(
      `/api/v1/holding-report-batches/${encodeURIComponent(batchId)}`,
    ),
  retryHoldingReportBatch: (batchId: string, symbols: string[] = [], force = false) =>
    requestJson<HoldingReportBatchRecord>(
      `/api/v1/holding-report-batches/${encodeURIComponent(batchId)}/retry`,
      { method: 'POST', body: JSON.stringify({ symbols, force }) },
    ),
  continueHoldingReportBatch: (batchId: string, symbols: string[] = []) =>
    requestJson<HoldingReportBatchRecord>(
      `/api/v1/holding-report-batches/${encodeURIComponent(batchId)}/continue`,
      { method: 'POST', body: JSON.stringify({ symbols }) },
    ),
  cancelHoldingReportBatch: (batchId: string) =>
    requestJson<HoldingReportBatchRecord>(
      `/api/v1/holding-report-batches/${encodeURIComponent(batchId)}/cancel`,
      { method: 'POST' },
    ),
  downloadHoldingReportZip: async (batchId: string): Promise<Blob> => {
    const res = await requestRaw(
      `/api/v1/holding-report-batches/${encodeURIComponent(batchId)}/reports.zip`,
    )
    return res.blob()
  },

  // Securities Search, Live Quotes & Paper Trading
  searchSecurities: (query: string, limit = 8) =>
    requestJson<{ query: string; results: SecuritySearchResult[] }>(
      `/api/v2/finance/securities?query=${encodeURIComponent(query)}&limit=${limit}`,
    ),
  getQuote: (symbol: string, refresh = true) =>
    requestJson<QuoteResponse>(
      `/api/v2/finance/quotes/${encodeURIComponent(symbol)}?refresh=${refresh}`,
    ),
  getMarketData: (symbol: string, refresh = false) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/market-data/${encodeURIComponent(symbol)}?refresh=${refresh}`,
    ),
  getPaperRealtimeQuote: (symbol: string, assetType?: 'stock' | 'exchange_fund' | 'otc_fund', refresh = true) => {
    const qs = assetType
      ? `?asset_type=${encodeURIComponent(assetType)}&refresh=${refresh}`
      : `?refresh=${refresh}`
    return requestJson<QuoteResponse>(
      `/api/v2/finance/paper/quote/${encodeURIComponent(symbol)}${qs}`,
    )
  },
  getPaperEngine: () => requestJson<PaperEngineStatus>('/api/v2/finance/paper/engine'),
  getPaperPortfolio: (refresh = true) =>
    requestJson<PaperPortfolioResponse>(`/api/v2/finance/paper/portfolio?refresh=${refresh}`),
  resetPaperAccount: (initialCash = 1_000_000) =>
    requestJson<PaperPortfolioResponse>('/api/v2/finance/paper/account/reset', {
      method: 'POST',
      body: JSON.stringify({ initial_cash: initialCash }),
    }),
  listPaperOrders: (limit = 50) =>
    requestJson<{ orders: PaperOrderBackendRecord[]; total_count: number }>(
      `/api/v2/finance/paper/orders?limit=${limit}`,
    ),
  placePaperOrder: (payload: PlacePaperOrderPayload) =>
    requestJson<PaperOrderBackendRecord>('/api/v2/finance/paper/orders', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  matchPaperOrders: (forceConfirmOtc = false) =>
    requestJson<{ matched_count?: number; otc_settled_count?: number }>(
      `/api/v2/finance/paper/orders/match?refresh=true&force_confirm_otc=${forceConfirmOtc}`,
      {
        method: 'POST',
      },
    ),
  cancelPaperOrder: (orderId: string) =>
    requestJson<PaperOrderBackendRecord>(
      `/api/v2/finance/paper/orders/${encodeURIComponent(orderId)}/cancel`,
      { method: 'POST' },
    ),

  // Formal UZI Quantitative Factors
  getFactorCatalog: () =>
    requestJson<{
      total_count: number
      groups: Array<{ id: string; label: string }>
      factors: UziFactorCatalogItem[]
    }>('/api/v2/finance/factors/catalog'),
  getUziFactors: (runId?: string) =>
    requestJson<UziFactorsResponse>(
      runId
        ? `/api/v2/finance/factors/uzi?run_id=${encodeURIComponent(runId)}`
        : '/api/v2/finance/factors/uzi',
    ),

  // Market Data Center (PIT)
  listBundles: (limit = 50) =>
    requestJson<{ items: MarketDataBundle[]; total_count: number }>(
      `/api/v2/finance/market-data/bundles?limit=${limit}`,
    ),
  publishBundle: (payload: { symbol: string; as_of_date: string; market?: string }) =>
    requestJson<MarketDataBundle>('/api/v2/finance/market-data/bundles/publish', {
      method: 'POST',
      body: JSON.stringify({ market: 'cn_equity', ...payload }),
    }),
  createReportManifest: (payload: CreateReportManifestPayload) =>
    requestJson<Record<string, unknown>>('/api/v2/finance/market-data/report-manifests', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  listCollectionJobs: (limit = 20) =>
    requestJson<{ items: CollectionJobRecord[]; total_count?: number }>(
      `/api/v2/finance/market-data/collection-jobs?limit=${limit}`,
    ),
  getCollectionJob: (jobId: string) =>
    requestJson<CollectionJobRecord>(
      `/api/v2/finance/market-data/collection-jobs/${encodeURIComponent(jobId)}`,
    ),
  createCollectionJob: (payload: CreateCollectionJobPayload) =>
    requestJson<CollectionJobRecord>('/api/v2/finance/market-data/collection-jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  retryFailedCollectionJob: (jobId: string) =>
    requestJson<CollectionJobRecord>(
      `/api/v2/finance/market-data/collection-jobs/${encodeURIComponent(jobId)}/retry-failed`,
      { method: 'POST', body: JSON.stringify({}) },
    ),
  confirmCollectionFreeze: (jobId: string, proposalHash: string, acknowledgeDegraded = true) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/market-data/collection-jobs/${encodeURIComponent(jobId)}/confirm-freeze`,
      {
        method: 'POST',
        body: JSON.stringify({ proposal_hash: proposalHash, acknowledge_degraded: acknowledgeDegraded }),
      },
    ),
  startCollectionAgentRecovery: (jobId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/market-data/collection-jobs/${encodeURIComponent(jobId)}/agent-recovery`,
      { method: 'POST' },
    ),
  cancelCollectionJob: (jobId: string) =>
    requestJson<CollectionJobRecord>(
      `/api/v2/finance/market-data/collection-jobs/${encodeURIComponent(jobId)}/cancel`,
      { method: 'POST' },
    ),
  getCoverage: (symbol: string, asOfDate: string) =>
    requestJson<CoverageResponse>(
      `/api/v2/finance/market-data/coverage?symbol=${encodeURIComponent(symbol)}&as_of_date=${encodeURIComponent(asOfDate)}`,
    ),
  listProviders: () =>
    requestJson<{ items: MarketDataProviderRecord[] }>('/api/v2/finance/market-data/providers'),
  testProvider: (providerId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/market-data/providers/${encodeURIComponent(providerId)}/test`,
      { method: 'POST' },
    ),
  listSubscriptions: () =>
    requestJson<{ items: MarketDataSubscriptionRecord[]; total_count: number; scheduler_enabled?: boolean }>(
      '/api/v2/finance/market-data/subscriptions',
    ),
  upsertSubscription: (symbol: string, payload: { enabled: boolean; local_time?: string; market?: string }) =>
    requestJson<MarketDataSubscriptionRecord>(
      `/api/v2/finance/market-data/subscriptions/${encodeURIComponent(symbol)}`,
      {
        method: 'PUT',
        body: JSON.stringify({ market: 'cn_equity', local_time: '23:15', ...payload }),
      },
    ),

  // Signals, Strategies, Assignments, Backtests & Verifications (P1)
  listTradeSignals: () =>
    requestJson<{ signals: TradeSignalRecord[] }>('/api/v2/finance/trade-signals'),
  getTradeSignal: (signalId: string) =>
    requestJson<TradeSignalRecord>(`/api/v2/finance/trade-signals/${encodeURIComponent(signalId)}`),
  previewSignal: (payload: { assignment_id: string; report_set_id: string; draft_strategy_id?: string | null }) =>
    requestJson<Record<string, unknown>>('/api/v2/finance/signal-previews', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  recomputeTradeSignals: (payload: { assignment_id: string; report_set_id: string }) =>
    requestJson<Record<string, unknown>>('/api/v2/finance/trade-signals/recompute', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  listStrategies: (includeArchived = false) =>
    requestJson<{ strategies: StrategyRecord[] }>(`/api/v2/finance/strategies?include_archived=${includeArchived}`),
  getStrategyCatalog: () =>
    requestJson<{ strategies: StrategyRecord[] }>('/api/v2/finance/strategy-catalog'),
  createStrategy: (payload: {
    name: string
    description?: string
    document?: Record<string, unknown> | null
    from_strategy_id?: string | null
  }) =>
    requestJson<StrategyDetailResponse>('/api/v2/finance/strategies', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getStrategy: (strategyId: string) =>
    requestJson<StrategyDetailResponse>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}`),
  getStrategyVersion: (strategyId: string, versionId: string) =>
    requestJson<StrategyVersionRecord & { document: Record<string, unknown> }>(
      `/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/versions/${encodeURIComponent(versionId)}`,
    ),
  updateStrategyDraft: (
    strategyId: string,
    payload: { expected_revision: number; document: Record<string, unknown>; name?: string | null },
  ) =>
    requestJson<StrategyDetailResponse>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/draft`, {
      method: 'PATCH',
      headers: { 'If-Match': `W/"${payload.expected_revision}"` },
      body: JSON.stringify(payload),
    }),
  cloneStrategy: (strategyId: string, name?: string | null) =>
    requestJson<StrategyDetailResponse>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/clone`, {
      method: 'POST',
      body: JSON.stringify({ name: name || null }),
    }),
  publishStrategy: (strategyId: string) =>
    requestJson<StrategyVersionRecord>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/publish`, {
      method: 'POST',
    }),
  archiveStrategy: (strategyId: string) =>
    requestJson<Record<string, unknown>>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/archive`, {
      method: 'POST',
    }),
  restoreStrategy: (strategyId: string) =>
    requestJson<Record<string, unknown>>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/restore`, {
      method: 'POST',
    }),
  deleteStrategy: (strategyId: string) =>
    requestJson<Record<string, unknown>>(`/api/v2/finance/strategies/${encodeURIComponent(strategyId)}`, {
      method: 'DELETE',
    }),
  listStrategyVersions: (strategyId: string) =>
    requestJson<{ versions: StrategyVersionRecord[] }>(
      `/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/versions`,
    ),
  getStrategyVersionDiff: (strategyId: string, fromVersionId: string, toVersionId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/version-diff?from_version_id=${encodeURIComponent(fromVersionId)}&to_version_id=${encodeURIComponent(toVersionId)}`,
    ),
  listStrategyEvents: (strategyId: string, limit = 30) =>
    requestJson<{ events: StrategyEventRecord[] }>(
      `/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/events?limit=${limit}`,
    ),
  promoteStrategyVersion: (
    strategyId: string,
    versionId: string,
    payload: { account_id?: string; fund_code: string; mode: BacktestMode },
  ) =>
    requestJson<PaperStrategyBindingRecord>(
      `/api/v2/finance/strategies/${encodeURIComponent(strategyId)}/versions/${encodeURIComponent(versionId)}/promote`,
      {
        method: 'POST',
        body: JSON.stringify({ account_id: 'paper-default', ...payload }),
      },
    ),

  listAssignments: () =>
    requestJson<{ assignments: StrategyAssignmentRecord[] }>('/api/v2/finance/strategy-assignments'),
  createAssignment: (payload: {
    strategy_id: string
    fund_code: string
    fund_name?: string | null
    mode: BacktestMode
    enabled?: boolean
  }) =>
    requestJson<StrategyAssignmentRecord>('/api/v2/finance/strategy-assignments', {
      method: 'POST',
      body: JSON.stringify({ enabled: true, ...payload }),
    }),
  pauseAssignment: (assignmentId: string) =>
    requestJson<StrategyAssignmentRecord>(
      `/api/v2/finance/strategy-assignments/${encodeURIComponent(assignmentId)}/pause`,
      { method: 'POST' },
    ),
  resumeAssignment: (assignmentId: string) =>
    requestJson<StrategyAssignmentRecord>(
      `/api/v2/finance/strategy-assignments/${encodeURIComponent(assignmentId)}/resume`,
      { method: 'POST' },
    ),
  deleteAssignment: (assignmentId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/strategy-assignments/${encodeURIComponent(assignmentId)}`,
      { method: 'DELETE' },
    ),
  listPaperStrategyBindings: () =>
    requestJson<{ bindings: PaperStrategyBindingRecord[] }>('/api/v2/finance/paper-strategy-bindings'),

  listBacktests: () =>
    requestJson<{ backtests: StrategyBacktestRecord[] }>('/api/v2/finance/strategy-backtests'),
  getBacktest: (backtestId: string) =>
    requestJson<StrategyBacktestDetailRecord>(
      `/api/v2/finance/strategy-backtests/${encodeURIComponent(backtestId)}`,
    ),
  preflightBacktest: (payload: {
    strategy_version_id: string
    fund_code: string
    mode: BacktestMode
    start_date: string
    end_date: string
  }) =>
    requestJson<Record<string, unknown>>('/api/v2/finance/strategy-backtests/preflight', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  createBacktest: (payload: {
    strategy_version_id: string
    fund_code: string
    mode: BacktestMode
    start_date: string
    end_date: string
    initial_cash?: number
    report_policy?: 'existing_only' | 'require_complete'
  }) =>
    requestJson<StrategyBacktestRecord>('/api/v2/finance/strategy-backtests', {
      method: 'POST',
      body: JSON.stringify({ initial_cash: 1_000_000, report_policy: 'existing_only', ...payload }),
    }),
  retryBacktest: (backtestId: string) =>
    requestJson<StrategyBacktestRecord>(
      `/api/v2/finance/strategy-backtests/${encodeURIComponent(backtestId)}/retry`,
      { method: 'POST' },
    ),
  cancelBacktest: (backtestId: string) =>
    requestJson<StrategyBacktestRecord>(
      `/api/v2/finance/strategy-backtests/${encodeURIComponent(backtestId)}/cancel`,
      { method: 'POST' },
    ),

  listVerifications: () =>
    requestJson<{ verifications: StrategyVerificationRecord[] }>('/api/v2/finance/strategy-verifications'),
  createVerification: (payload: {
    strategy_version_id: string
    backtest_run_id: string
    thresholds?: Record<string, unknown>
  }) =>
    requestJson<StrategyVerificationRecord>('/api/v2/finance/strategy-verifications', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  confirmVerification: (verificationId: string) =>
    requestJson<StrategyVerificationRecord>(
      `/api/v2/finance/strategy-verifications/${encodeURIComponent(verificationId)}/confirm`,
      { method: 'POST' },
    ),

  listDailyReportSets: () =>
    requestJson<{ report_sets: DailyReportSetRecord[] }>('/api/v2/finance/daily-report-sets'),
  listReportJobs: (limit = 30) =>
    requestJson<{ jobs: ReportJobRecord[] }>(`/api/v2/finance/report-jobs?limit=${limit}`),
  createReportJob: (payload: {
    assignment_id: string
    as_of_date?: string
    start_date?: string
    end_date?: string
  }) =>
    requestJson<ReportJobRecord>('/api/v2/finance/report-jobs', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  estimateReportBackfill: (payload: { assignment_id: string; start_date: string; end_date: string }) =>
    requestJson<Record<string, unknown>>('/api/v2/finance/report-backfills/estimate', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  createReportBackfill: (payload: { assignment_id: string; start_date: string; end_date: string }) =>
    requestJson<ReportJobRecord>('/api/v2/finance/report-backfills', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  pauseReportJob: (jobId: string) =>
    requestJson<ReportJobRecord>(`/api/v2/finance/report-jobs/${encodeURIComponent(jobId)}/pause`, {
      method: 'POST',
    }),
  resumeReportJob: (jobId: string) =>
    requestJson<ReportJobRecord>(`/api/v2/finance/report-jobs/${encodeURIComponent(jobId)}/resume`, {
      method: 'POST',
    }),
  retryReportJob: (jobId: string) =>
    requestJson<ReportJobRecord>(`/api/v2/finance/report-jobs/${encodeURIComponent(jobId)}/retry`, {
      method: 'POST',
      body: JSON.stringify({}),
    }),
  getReportRepairPlan: (jobId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v2/finance/report-jobs/${encodeURIComponent(jobId)}/repair-plan`,
    ),

  listStrategyPaperOrders: (bindingId?: string) =>
    requestJson<{ orders: StrategyPaperOrderRecord[] }>(
      bindingId
        ? `/api/v2/finance/strategy-paper-orders?binding_id=${encodeURIComponent(bindingId)}`
        : '/api/v2/finance/strategy-paper-orders',
    ),
  submitStrategyPaperOrder: (
    bindingId: string,
    payload: {
      signal_id: string
      side: 'buy' | 'sell'
      quantity: number
      technical_reason: string
      order_type?: 'market' | 'limit'
      limit_price?: number
    },
  ) => {
    const key = `ctv2-sp-${Date.now()}`
    return requestJson<StrategyPaperOrderRecord>(
      `/api/v2/finance/paper-strategy-bindings/${encodeURIComponent(bindingId)}/orders`,
      {
        method: 'POST',
        headers: { 'Idempotency-Key': key },
        body: JSON.stringify({ client_order_id: key, order_type: 'limit', ...payload }),
      },
    )
  },

  // Phase 3 (P2): Governance, Approvals, Domain Packs, Memory & Diagnostics
  runSystemDoctor: () =>
    requestJson<Record<string, unknown>>('/api/v1/system/doctor', { method: 'POST' }),
  runSystemChecks: () =>
    requestJson<Record<string, unknown>>('/api/v1/admin/system/checks', { method: 'POST' }),
  runSchedulerTick: () =>
    requestJson<{ job_ids?: string[]; count?: number }>('/api/v2/finance/scheduler/tick', {
      method: 'POST',
      body: JSON.stringify({}),
    }),
  getDashboardView: (domainId: string, viewId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v1/dashboard/${encodeURIComponent(domainId)}/${encodeURIComponent(viewId)}`,
    ),
  listDomainPacks: () =>
    requestJson<DomainPackRecord[]>('/api/v1/admin/domain-packs'),
  getDomainPack: (domainId: string) =>
    requestJson<DomainPackRecord>(`/api/v1/admin/domain-packs/${encodeURIComponent(domainId)}`),
  listRunApprovals: (runId: string) =>
    requestJson<RunApprovalRecord[]>(`/api/v1/admin/runs/${encodeURIComponent(runId)}/approvals`),
  approveRunNode: (
    runId: string,
    payload: { node_id: string; capability: string; approval_id: string; reason: string },
  ) =>
    requestJson<Record<string, unknown>>(`/api/v1/admin/runs/${encodeURIComponent(runId)}/approvals`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  rejectRunApproval: (runId: string, approvalId: string, reason: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v1/admin/runs/${encodeURIComponent(runId)}/approvals/${encodeURIComponent(approvalId)}/reject`,
      {
        method: 'POST',
        body: JSON.stringify({ reason }),
      },
    ),
  listMemory: (limit = 25) =>
    requestJson<MemoryRecord[]>(`/api/v1/admin/memory?limit=${limit}`),
  expireMemory: () =>
    requestJson<Record<string, unknown>>('/api/v1/admin/memory/expire', { method: 'POST' }),
  promoteMemory: (memoryId: string) =>
    requestJson<Record<string, unknown>>(
      `/api/v1/admin/memory/${encodeURIComponent(memoryId)}/promote`,
      {
        method: 'POST',
        body: JSON.stringify({
          target_layer: 'semantic',
          evaluation_id: `eval-${Date.now()}`,
          evaluator: 'human-reviewer',
          verdict: 'approved',
        }),
      },
    ),
  revokeMemory: (memoryId: string, reason = '人工复核撤销记忆条目') =>
    requestJson<Record<string, unknown>>(
      `/api/v1/admin/memory/${encodeURIComponent(memoryId)}/revoke`,
      {
        method: 'POST',
        body: JSON.stringify({ reason }),
      },
    ),
  cleanupArtifacts: () =>
    requestJson<Record<string, unknown>>('/api/v1/admin/artifacts/cleanup', { method: 'POST' }),
  reindexQdrant: () =>
    requestJson<Record<string, unknown>>('/api/v1/admin/qdrant/reindex', { method: 'POST' }),
}

/**
 * Subscribe to Run SSE stream using fetch + Bearer header.
 */
export function subscribeRunEvents(
  runId: string,
  onEvent: (eventType: string, payload: unknown) => void,
  onError?: (err: unknown) => void,
): () => void {
  const controller = new AbortController()
  const base = getStoredApiBase()
  const token = getStoredToken()

  if (!runId || !token) {
    return () => controller.abort()
  }

  ;(async () => {
    try {
      const res = await fetch(`${base}/api/v1/runs/${encodeURIComponent(runId)}/events/stream`, {
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: 'text/event-stream',
        },
        signal: controller.signal,
      })
      if (!res.ok || !res.body) return
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''

      while (!controller.signal.aborted) {
        const { done, value } = await reader.read()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        const blocks = buf.split('\n\n')
        buf = blocks.pop() || ''
        for (const block of blocks) {
          let evtName = 'message'
          let dataLine = ''
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) evtName = line.slice(6).trim()
            if (line.startsWith('data:')) dataLine += line.slice(5).trim()
          }
          if (dataLine) {
            try {
              onEvent(evtName, JSON.parse(dataLine))
            } catch {
              onEvent(evtName, dataLine)
            }
          }
        }
      }
    } catch (err) {
      if (!controller.signal.aborted) {
        onError?.(err)
      }
    }
  })()

  return () => controller.abort()
}
