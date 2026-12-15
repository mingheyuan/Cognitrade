import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import {
  ProvenanceTable,
  QueryManifestView,
  StructuredPayloadView,
  ValidationChecklist,
} from './StructuredPayloadView'

describe('StructuredPayloadView', () => {
  it('renders fund holdings payload as identity header, KPI cards, and filterable table with raw JSON switch', () => {
    const payload = {
      fund_code: '020464',
      fund_name: '招商中证半导体产业ETF发起式联接A',
      fund_type: '指数型-股票',
      asset_type: 'otc_fund',
      market: 'CN_FUND',
      holding_source: 'target_etf_lookthrough',
      is_fund_of_funds: true,
      requested_top_n: 10,
      analysis_as_of_date: '2026-11-29',
      disclosure_date: '2026-09-30',
      parent_allocation_weight_pct: 93.99,
      holdings: [
        {
          rank: 1,
          source_rank: 1,
          symbol: '688012.SH',
          code: '688012',
          name: '中微公司',
          asset_type: 'stock',
          market: 'CN_EQUITY',
          exchange: 'SH',
          status: 'available',
          fund_weight_pct: 14.201889,
          disclosed_weight_pct: 15.11,
          holding_source: 'target_etf_lookthrough',
          disclosure_date: '2026-09-30',
        },
        {
          rank: 2,
          source_rank: 2,
          symbol: '002371.SZ',
          code: '002371',
          name: '北方华创',
          asset_type: 'stock',
          market: 'CN_EQUITY',
          exchange: 'SZ',
          status: 'available',
          fund_weight_pct: 13.694343,
          disclosed_weight_pct: 14.57,
          holding_source: 'target_etf_lookthrough',
          disclosure_date: '2026-09-30',
        },
        {
          rank: 3,
          source_rank: 3,
          symbol: '688981.SH',
          code: '688981',
          name: '中芯国际',
          asset_type: 'stock',
          market: 'CN_EQUITY',
          exchange: 'SH',
          status: 'available',
          fund_weight_pct: 10.45,
          disclosed_weight_pct: 11.12,
          holding_source: 'target_etf_lookthrough',
          disclosure_date: '2026-09-30',
        },
        {
          rank: 4,
          source_rank: 4,
          symbol: '688041.SH',
          code: '688041',
          name: '海光信息',
          asset_type: 'stock',
          market: 'CN_EQUITY',
          exchange: 'SH',
          status: 'available',
          fund_weight_pct: 7.88,
          disclosed_weight_pct: 8.39,
          holding_source: 'target_etf_lookthrough',
          disclosure_date: '2026-09-30',
        },
      ],
    }

    render(<StructuredPayloadView payload={payload} />)

    expect(screen.getByText('020464')).toBeInTheDocument()
    expect(screen.getByText('招商中证半导体产业ETF发起式联接A')).toBeInTheDocument()
    expect(screen.getByText('93.99%')).toBeInTheDocument()
    expect(screen.getByText('中微公司')).toBeInTheDocument()
    expect(screen.getByText('688012.SH')).toBeInTheDocument()
    expect(screen.getByText('14.20%')).toBeInTheDocument()
    expect(screen.getByText('46.23%')).toBeInTheDocument()

    // Filter rows interactively
    fireEvent.change(screen.getByLabelText('筛选持仓明细'), { target: { value: '北方华创' } })
    expect(screen.getByText('北方华创')).toBeInTheDocument()
    expect(screen.queryByText('中微公司')).not.toBeInTheDocument()

    // Toggle to Raw JSON
    fireEvent.click(screen.getByRole('button', { name: '原始 JSON' }))
    expect(screen.getByText(/"fund_weight_pct": 14\.201889/)).toBeInTheDocument()
  })

  it('formats provenance, validation checklist, and query manifest cleanly', () => {
    render(
      <div>
        <ProvenanceTable provenance={{ price: { provider: 'akshare', grade: 'A' }, name: 'exchange' }} />
        <ValidationChecklist validation={{ passed: true, critical_count: 0 }} />
        <QueryManifestView manifest={{ returned_count: 0, query_window: { start: '2026-08-20', end: '2026-08-20' } }} />
      </div>,
    )

    expect(screen.getByText('akshare')).toBeInTheDocument()
    expect(screen.getByText('A 级')).toBeInTheDocument()
    expect(screen.getByText('通过')).toBeInTheDocument()
    expect(screen.getByText('returned_count')).toBeInTheDocument()
    expect(screen.getByText('查询窗口')).toBeInTheDocument()
  })
})
