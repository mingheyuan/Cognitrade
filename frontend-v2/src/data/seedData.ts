import type {
  AlphaVersionKey,
  HoldingItem,
  NavTimeframe,
  PaperOrderItem,
} from '../types/quant'

export const SEED_HOLDINGS: HoldingItem[] = [
  {
    code: '002371.SZ',
    name: '北方华创',
    weight: 10.42,
    price: 412.8,
    changePct: 2.34,
    uziScore: 78.4,
    auditStatus: '0 Critical · Completed',
    auditLevel: 'ok',
    criticalCount: 0,
    sourceGaps: [],
    buyZone: [370, 395, 425, 445],
    promptChars: 371368,
    side: 'BUY',
    suggestedQty: 100,
    signalTag: '刻蚀/PVD 设备景气共振 · 处于买点区间',
    panelVote: [9, 2, 1],
    qual6: [
      { title: '产业景气与壁垒', score: 86, note: '国内平台型设备龙头，国产替代斜率维持高位。' },
      { title: '订单与在手能见度', score: 82, note: '晶圆厂资本开支稳步落地，合同负债环比扩张。' },
      { title: '现金流与盈利质量', score: 77, note: '高研发投入下经营性净现金流持续覆盖扩产。' },
      { title: '治理结构与激励', score: 80, note: '股权激励考核目标清晰，研发交付执行力强。' },
      { title: '估值安全边际', score: 71, note: '当前处于 Buy Zone 中上沿，适合限价分批低吸。' },
      { title: '尾部风险可控性', score: 79, note: '关键零部件国产备份充分，供应链扰动缓释。' },
    ],
  },
  {
    code: '688256.SH',
    name: '寒武纪-U',
    weight: 9.85,
    price: 548.6,
    changePct: 4.18,
    uziScore: 73.2,
    auditStatus: '0 Critical · Completed',
    auditLevel: 'ok',
    criticalCount: 0,
    sourceGaps: [],
    buyZone: [460, 500, 535, 560],
    promptChars: 391641,
    side: 'BUY',
    suggestedQty: 100,
    signalTag: 'AI 算力芯片放量 · 临近上限警戒',
    panelVote: [8, 3, 1],
    qual6: [
      { title: '产业景气与壁垒', score: 84, note: '大模型推理与训推一体需求拉动国产算力渗透。' },
      { title: '订单与在手能见度', score: 76, note: '智算中心与互联网客户采购落地，季度交付爬坡。' },
      { title: '现金流与盈利质量', score: 62, note: '研发投入强度大，需持续验证规模化毛利兑现。' },
      { title: '治理结构与激励', score: 74, note: '核心架构团队稳定，软件生态栈兼容性完善。' },
      { title: '估值安全边际', score: 64, note: '现价接近 ¥560 上限警戒，建议回踩 ¥535 内低吸。' },
      { title: '尾部风险可控性', score: 70, note: '先进制程代工产能节奏需按月跟踪。' },
    ],
  },
  {
    code: '688072.SH',
    name: '拓荆科技',
    weight: 8.64,
    price: 186.4,
    changePct: 1.52,
    uziScore: 76.1,
    auditStatus: '0 Critical · Completed',
    auditLevel: 'ok',
    criticalCount: 0,
    sourceGaps: [],
    buyZone: [162, 175, 192, 208],
    promptChars: 422988,
    side: 'BUY',
    suggestedQty: 200,
    signalTag: 'PECVD 薄膜沉积放量 · 黄金买点区',
    panelVote: [9, 3, 0],
    qual6: [
      { title: '产业景气与壁垒', score: 83, note: '薄膜沉积与混合键合新品加速导入主流产线。' },
      { title: '订单与在手能见度', score: 81, note: '42.3万字证据显示新品验证机台转化率走高。' },
      { title: '现金流与盈利质量', score: 75, note: '规模效应逐步释放，存货周转效率改善。' },
      { title: '治理结构与激励', score: 78, note: '研发激励充分，专利矩阵护城河深厚。' },
      { title: '估值安全边际', score: 76, note: '处于 Buy Zone ¥175~¥192 核心区间，赔率较优。' },
      { title: '尾部风险可控性', score: 77, note: '无 Critical 风险项，客户结构持续多元化。' },
    ],
  },
  {
    code: '688012.SH',
    name: '中微公司',
    weight: 9.2,
    price: 194.2,
    changePct: -0.68,
    uziScore: 74.8,
    auditStatus: '1 Critical',
    auditLevel: 'warn',
    criticalCount: 1,
    sourceGaps: [],
    buyZone: [172, 185, 200, 215],
    promptChars: 417897,
    side: 'SELL',
    suggestedQty: 100,
    signalTag: '存在 1 项 Critical 审计提示 · 需人工覆核',
    panelVote: [6, 4, 2],
    qual6: [
      { title: '产业景气与壁垒', score: 85, note: 'CCP/ICP 刻蚀双轮驱动，先进节点技术对标国际一线。' },
      { title: '订单与在手能见度', score: 79, note: '刻蚀订单饱满，但 MOCVD 周期波动带来阶段扰动。' },
      { title: '现金流与盈利质量', score: 74, note: '主业扣非平稳，公允价值变动引发单季波动。' },
      { title: '治理结构与激励', score: 82, note: '创始人技术领军，核心骨干持股比例高。' },
      { title: '估值安全边际', score: 72, note: '估值处于合理中枢，受 Critical 提示影响需降档仓位。' },
      { title: '尾部风险可控性', score: 63, note: '1 Critical：海外供应链合规条款需人工确认覆盖。' },
    ],
  },
  {
    code: '688041.SH',
    name: '海光信息',
    weight: 8.95,
    price: 128.5,
    changePct: 0.94,
    uziScore: 68.5,
    auditStatus: 'source_gap (2维)',
    auditLevel: 'warn',
    criticalCount: 0,
    sourceGaps: ['8_materials', '9_futures'],
    buyZone: [110, 120, 132, 145],
    promptChars: 366836,
    side: 'BUY',
    suggestedQty: 200,
    signalTag: '8_materials / 9_futures 数据缺口 · 触发风控拦截',
    panelVote: [7, 3, 2],
    qual6: [
      { title: '产业景气与壁垒', score: 80, note: '国产 x86 服务器 CPU + DCU 生态兼容度领先。' },
      { title: '订单与在手能见度', score: 75, note: '金融与信创服务器招标复苏，DCU 二代出货增量大。' },
      { title: '现金流与盈利质量', score: 72, note: '备货周期较长导致预付账款偏高。' },
      { title: '治理结构与激励', score: 73, note: '战略协同稳定，研发费用率维持高位。' },
      { title: '估值安全边际', score: 67, note: '当前价位于 Buy Zone 中枢，但受缺口字段折价约束。' },
      { title: '尾部风险可控性', score: 61, note: '8_materials 与 9_futures 存在 PIT source_gap，强制人工复核。' },
    ],
  },
]

export const UZI_22_DIMS = [
  { key: '1_revenue_cagr', label: '01 营收增长' },
  { key: '2_profit_quality', label: '02 盈利质量' },
  { key: '3_gross_margin', label: '03 毛利率趋势' },
  { key: '4_roe_roic', label: '04 ROIC回报' },
  { key: '5_cash_conversion', label: '05 现金流转换' },
  { key: '6_rd_intensity', label: '06 研发强度' },
  { key: '7_capex_cycle', label: '07 资本开支' },
  { key: '8_materials', label: '08 上游材料' },
  { key: '9_futures', label: '09 期货映射' },
  { key: '10_inventory_days', label: '10 存货周转' },
  { key: '11_contract_liab', label: '11 合同负债' },
  { key: '12_val_pe_band', label: '12 PE分位' },
  { key: '13_val_pb_roe', label: '13 PB-ROE' },
  { key: '14_mom_20d', label: '14 20日动量' },
  { key: '15_mom_60d', label: '15 60日动量' },
  { key: '16_vol_adj', label: '16 波动率调整' },
  { key: '17_liquidity', label: '17 流动性深度' },
  { key: '18_northbound', label: '18 北向资金' },
  { key: '19_inst_holding', label: '19 机构持仓' },
  { key: '20_short_squeeze', label: '20 筹码集中度' },
  { key: '21_event_alpha', label: '21 事件Alpha' },
  { key: '22_tail_risk', label: '22 尾部风险' },
]

export const NAV_TIMEFRAME_DATA: Record<
  NavTimeframe,
  { times: string[]; portfolio: number[]; benchmark: number[]; excessLabel: string }
> = {
  '1M': {
    times: ['2026-11-01', '2026-11-05', '2026-11-09', '2026-11-13', '2026-11-17', '2026-11-21', '2026-11-25', '2026-11-29'],
    portfolio: [1.112, 1.124, 1.119, 1.142, 1.158, 1.151, 1.172, 1.184],
    benchmark: [1.086, 1.091, 1.082, 1.098, 1.104, 1.096, 1.109, 1.116],
    excessLabel: '区间超额 +6.84%',
  },
  '3M': {
    times: ['2026-09-01', '2026-09-15', '2026-09-30', '2026-10-15', '2026-10-30', '2026-11-14', '2026-11-29'],
    portfolio: [1.035, 1.062, 1.051, 1.095, 1.124, 1.155, 1.184],
    benchmark: [1.018, 1.034, 1.019, 1.046, 1.069, 1.092, 1.116],
    excessLabel: '季度超额 +6.84%',
  },
  '6M': {
    times: ['2026-06-01', '2026-07-01', '2026-08-01', '2026-09-01', '2026-10-01', '2026-11-01', '2026-11-29'],
    portfolio: [0.985, 1.012, 1.004, 1.035, 1.084, 1.118, 1.184],
    benchmark: [0.99, 1.001, 0.982, 1.018, 1.045, 1.085, 1.116],
    excessLabel: '半年超额 +6.84%',
  },
  YTD: {
    times: ['2026-01-05', '2026-03-01', '2026-05-01', '2026-07-01', '2026-09-01', '2026-11-01', '2026-11-29'],
    portfolio: [1.0, 1.028, 1.015, 1.064, 1.092, 1.138, 1.184],
    benchmark: [1.0, 1.012, 0.989, 1.025, 1.042, 1.088, 1.116],
    excessLabel: '年初至今 +6.84%',
  },
}

export const ALPHA_STRATEGY_DATA: Record<
  AlphaVersionKey,
  { cagr: string; sharpe: number; maxdd: string; gate: string; dates: string[]; curve: number[] }
> = {
  'v2.4-alpha-gate': {
    cagr: '+28.6%',
    sharpe: 1.94,
    maxdd: '-7.85%',
    gate: 'Verified Pass',
    dates: ['06-01', '06-15', '07-01', '07-15', '08-01', '08-15', '09-01', '09-15', '10-01', '10-15', '11-01', '11-15', '11-29'],
    curve: [1.0, 1.038, 1.015, 1.064, 1.098, 1.072, 1.114, 1.121, 1.033, 1.095, 1.168, 1.232, 1.286],
  },
  'v2.3-momentum': {
    cagr: '+23.1%',
    sharpe: 1.56,
    maxdd: '-11.40%',
    gate: 'Verified Pass',
    dates: ['06-01', '06-15', '07-01', '07-15', '08-01', '08-15', '09-01', '09-15', '10-01', '10-15', '11-01', '11-15', '11-29'],
    curve: [1.0, 1.028, 0.996, 1.052, 1.1, 0.9746, 1.038, 1.092, 1.065, 1.119, 1.16, 1.198, 1.231],
  },
  'v2.1-baseline': {
    cagr: '+16.4%',
    sharpe: 1.18,
    maxdd: '-14.90%',
    gate: 'Archived',
    dates: ['06-01', '06-15', '07-01', '07-15', '08-01', '08-15', '09-01', '09-15', '10-01', '10-15', '11-01', '11-15', '11-29'],
    curve: [1.0, 1.018, 0.985, 1.032, 1.06, 0.902, 0.958, 1.014, 0.992, 1.058, 1.098, 1.132, 1.164],
  },
}

export const INVESTOR_PANEL_12 = [
  { name: '景气成长派 · 席位1', note: '设备国产化率爬坡确认，维持核心超配' },
  { name: 'GARP 估值派 · 席位2', note: 'PEG 处于可接受区间，限价买入' },
  { name: '动量趋势派 · 席位3', note: '20/60日均线多头排列，资金承接强' },
  { name: '现金流审计派 · 席位4', note: '跟踪存货与预付款环比扩张速率' },
  { name: '事件驱动派 · 席位5', note: 'Q3 合同负债指引超市场一致预期' },
  { name: '宏观流动性派 · 席位6', note: '无风险利率低位利好高研发硬科技' },
  { name: '产业链草根派 · 席位7', note: '晶圆厂二期招标节奏符合前期验证' },
  { name: '逆向价值派 · 席位8', note: '等待回撤至 Buy Zone 下沿再加仓' },
  { name: '尾部风控官 · 席位9', note: 'Critical/Gap 标的须人工确认覆盖' },
  { name: '量化中性派 · 席位10', note: '残差动量因子显著正向暴露' },
  { name: '公募配置派 · 席位11', note: '020464 基准重仓映射匹配度高' },
  { name: 'VeighNa 执行官 · 席位12', note: '盘口深度充足，建议限价拆单成交' },
]

export const SEED_ORDERS: PaperOrderItem[] = [
  {
    id: 'VN-20261129-001',
    code: '002371.SZ',
    name: '北方华创',
    side: 'BUY',
    qty: 200,
    price: 410.5,
    source: 'AI 草稿 · 人工确认 #ZJM',
    status: 'Filled 全部成交',
  },
  {
    id: 'VN-20261129-002',
    code: '688072.SH',
    name: '拓荆科技',
    side: 'BUY',
    qty: 300,
    price: 185.0,
    source: 'AI 草稿 · 人工确认 #ZJM',
    status: 'Filled 全部成交',
  },
  {
    id: 'VN-20261129-003',
    code: '688256.SH',
    name: '寒武纪-U',
    side: 'BUY',
    qty: 100,
    price: 535.0,
    source: 'Paper Desk 人工复核',
    status: 'Working 挂单中',
  },
]

export function computeDimScores(holding: HoldingItem) {
  const base = holding.uziScore
  return UZI_22_DIMS.map((d, idx) => {
    const isGap = holding.sourceGaps.includes(d.key)
    if (isGap) {
      return { ...d, score: 26, isGap: true }
    }
    const delta = ((idx * 17 + holding.name.length * 7) % 24) - 10
    const score = Math.max(46, Math.min(94, Math.round(base + delta)))
    return { ...d, score, isGap: false }
  })
}
