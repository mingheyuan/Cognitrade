import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import App from '../App'
import { StrategyStudioDrawer } from '../components/drawers/StrategyStudioDrawer'
import { cognitradeApi } from '../lib/api'

afterEach(() => vi.restoreAllMocks())

it('keeps stock inputs separate from fund codes in both selectors', async () => {
  render(<App />)
  fireEvent.click(screen.getByRole('button', { name: /04.*Alpha 策略实验室/ }))
  for (const name of ['回测模式', '指派模式']) {
    if (name === '指派模式') fireEvent.click(screen.getByRole('tab', { name: '策略与基金指派' }))
    fireEvent.click(await screen.findByRole('combobox', { name }))
    fireEvent.click(screen.getByRole('option', { name: 'single_stock · 单股回测' }))
    const input = screen.getByLabelText('股票代码')
    expect(input).toHaveValue('')
    expect(input).toHaveAttribute('placeholder', '688256.SH')
  }
})

it.each([true, false])('edits V2 modes and cap without changing other rules (draft=%s)', async (hasDraft) => {
  const document = {
    metadata: { schema_version: '2' },
    report_inputs: { research_profile: 'deep', enabled_backtest_modes: ['holdings_portfolio'] },
    execution: { max_single_stock_pct: 30 },
  }
  const version = { id: 'v1', version_number: 1, content_hash: 'hash' }
  const strategy = {
    id: 's1', name: '测试策略', lifecycle: 'published', version_count: 1,
    latest_version: version, versions: [version], draft_revision: hasDraft ? 2 : 0,
    draft: hasDraft ? { document } : null,
  }
  vi.spyOn(cognitradeApi, 'getFactorCatalog').mockResolvedValue({ total_count: 0, groups: [], factors: [] })
  vi.spyOn(cognitradeApi, 'getStrategy').mockResolvedValue(strategy)
  const load = vi.spyOn(cognitradeApi, 'getStrategyVersion').mockResolvedValue({ ...version, document })
  const save = vi.spyOn(cognitradeApi, 'updateStrategyDraft').mockResolvedValue(strategy)
  render(<StrategyStudioDrawer open strategyId="s1" strategies={[strategy]} connectionMode="live"
    onChanged={vi.fn()} onClose={vi.fn()} />)
  const cap = await screen.findByDisplayValue('30')
  expect(load).toHaveBeenCalledTimes(hasDraft ? 0 : 1)
  const stock = screen.getByRole('checkbox', { name: '单股回测' })
  const holdings = screen.getByRole('checkbox', { name: '持仓穿透' })
  expect(holdings).toBeDisabled()
  fireEvent.click(stock)
  fireEvent.click(holdings)
  expect(stock).toBeDisabled()
  fireEvent.change(cap, { target: { value: '101' } })
  expect(cap).toHaveValue(100)
  fireEvent.click(screen.getByRole('button', { name: '保存草稿' }))
  await waitFor(() => expect(save).toHaveBeenCalledWith('s1', {
    expected_revision: strategy.draft_revision,
    name: strategy.name,
    document: {
      ...document,
      report_inputs: { research_profile: 'deep', enabled_backtest_modes: ['single_stock'] },
      execution: { max_single_stock_pct: 100 },
    },
  }))
})
