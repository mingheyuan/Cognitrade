import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import App from '../App'

describe('Cognitrade v2 Terminal', () => {
  afterEach(() => {
    window.history.replaceState(null, '', '/')
  })

  it('defaults to 01 Command Deck and supports collapsible sidebar toggle', () => {
    render(<App />)
    expect(screen.getByText('01 · AI 闭环量化指挥舱')).toBeInTheDocument()
    expect(screen.getAllByText('北方华创').length).toBeGreaterThan(0)
    expect(screen.getAllByText('688041.SH').length).toBeGreaterThan(0)

    const collapseBtn = screen.getByRole('button', { name: '收起侧边栏' })
    fireEvent.click(collapseBtn)
    expect(screen.getByRole('button', { name: '展开侧边栏' })).toBeInTheDocument()
  })

  it('opens NewTaskDrawer with 3 task tabs and RunInspectorDrawer cleanly', async () => {
    render(<App />)

    fireEvent.click(screen.getByRole('button', { name: '新建任务' }))
    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: '新建量化任务' })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('tab', { name: 'PIT 数据采集' }))
    expect(screen.getByLabelText('采集标的列表 (逗号或空格分隔)')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: '基金持仓研报' }))
    expect(screen.getByLabelText('6 位基金代码')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /Esc/i }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '新建量化任务' })).not.toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: '打开运行追踪与报告检视' }))
    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: '运行追踪与报告检视' })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: 'UZI 报告' }))
    expect(screen.getByRole('tab', { name: '战报图' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /加载 \/ 导出/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '返回工作台' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '运行追踪与报告检视' })).not.toBeInTheDocument()
    })

    // GovernanceDrawer 4 admin tabs
    fireEvent.click(screen.getByRole('button', { name: '风控与连接治理' }))
    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: '系统治理与实盘连接配置' })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: '运行审批流' }))
    expect(screen.getByRole('button', { name: '提交放行' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '领域包与记忆' }))
    expect(screen.getByText(/finance_ashare/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '诊断与运维' }))
    expect(screen.getByRole('button', { name: '运行 System Doctor' })).toBeInTheDocument()
  })

  it('switches workspaces cleanly, renders 4 PIT subtabs & 4-pillar UZI matrix, and uses zero native selects', async () => {
    const { container } = render(<App />)

    // 02 PIT Workspace 4 sub-tabs
    fireEvent.click(screen.getByRole('button', { name: /02.*PIT 数据基建/i }))
    await waitFor(() => {
      expect(screen.getByText('02 · PIT 数据基建与无未来函数审计')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('tab', { name: '采集任务' }))
    expect(screen.getByRole('button', { name: '创建采集任务' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '覆盖率核查' }))
    expect(screen.getByRole('button', { name: '查询维度覆盖率' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '数据源 & 订阅' }))
    expect(screen.getByText('外部数据源 Provider 巡检')).toBeInTheDocument()

    // 03 Research Desk
    fireEvent.click(screen.getByRole('button', { name: /03.*UZI 投研台/i }))
    await waitFor(() => {
      expect(screen.getByText('03 · UZI 22+6+12 深度投研工作台')).toBeInTheDocument()
    })
    expect(screen.getByText('四大支柱因子轮廓')).toBeInTheDocument()
    expect(container.querySelectorAll('select').length).toBe(0)

    const resCombobox = screen.getByRole('combobox', { name: '选择研究标的' })
    fireEvent.click(resCombobox)
    const listbox = await screen.findByRole('listbox', { name: '选择研究标的' })
    fireEvent.click(within(listbox).getByRole('option', { name: /688072\.SH/ }))
    await waitFor(() => {
      expect(screen.getByText('688072.SH 拓荆科技')).toBeInTheDocument()
    })

    // 04 Alpha Strategy Lab 4 subtabs + StrategyStudioDrawer
    fireEvent.click(screen.getByRole('button', { name: /04.*Alpha 策略实验室/i }))
    await waitFor(() => {
      expect(screen.getByText('04 · Alpha 策略版本化与回测验证')).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: '回测预检 Preflight' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '策略与基金指派' }))
    expect(screen.getByText(/策略指派至任意基金/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '日报编排与信号' }))
    expect(screen.getByText(/信号预览与重算/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: '门禁核验与上线' }))
    expect(screen.getByRole('button', { name: '上线绑定 Paper 账户' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '新建 / 编辑策略' }))
    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: '策略草稿编辑器与版本治理' })).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('button', { name: /Esc/i }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: '策略草稿编辑器与版本治理' })).not.toBeInTheDocument()
    })

    // 05 Paper Desk controls
    fireEvent.click(screen.getByRole('button', { name: /05.*仿真交易台 VeighNa/i }))
    await waitFor(() => {
      expect(screen.getByText('05 · VeighNa 仿真交易与委托审计台')).toBeInTheDocument()
    })
    expect(container.querySelectorAll('select').length).toBe(0)
    expect(screen.getByRole('button', { name: '触发撮合' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重置账户' })).toBeInTheDocument()
  })

  it('enforces mandatory risk-override checkbox on source_gap (688041.SH) and 1 Critical (688012.SH)', async () => {
    render(<App />)

    const row688041 = screen.getAllByText('688041.SH').map((el) => el.closest('tr')).find(Boolean)
    expect(row688041).toBeTruthy()
    fireEvent.click(within(row688041!).getByRole('button', { name: '生成草稿单' }))

    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: 'AI 草稿委托人工确认抽屉' })).toBeInTheDocument()
    })

    const submitBtn = screen.getByRole('button', { name: /人工确认 · 提交至 VeighNa 委托簿/ })
    expect(submitBtn).toBeDisabled()

    fireEvent.click(screen.getByRole('checkbox'))
    expect(submitBtn).not.toBeDisabled()

    fireEvent.click(screen.getByRole('button', { name: /Esc/i }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'AI 草稿委托人工确认抽屉' })).not.toBeInTheDocument()
    })

    const row688012 = screen.getAllByText('688012.SH').map((el) => el.closest('tr')).find(Boolean)
    expect(row688012).toBeTruthy()
    fireEvent.click(within(row688012!).getByRole('button', { name: '生成草稿单' }))

    await waitFor(() => {
      expect(screen.getByText(/人工风控确认：688012\.SH/)).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: /人工确认 · 提交至 VeighNa 委托簿/ })).toBeDisabled()
  })

  it('submits confirmed draft order for 688072.SH into VeighNa Order Book and matches orders', async () => {
    render(<App />)

    const row688072 = screen.getAllByText('688072.SH').map((el) => el.closest('tr')).find(Boolean)
    expect(row688072).toBeTruthy()
    fireEvent.click(within(row688072!).getByRole('button', { name: '生成草稿单' }))

    await waitFor(() => {
      expect(screen.getByRole('dialog', { name: 'AI 草稿委托人工确认抽屉' })).toBeInTheDocument()
    })

    const submitBtn = screen.getByRole('button', { name: /人工确认 · 提交至 VeighNa 委托簿/ })
    expect(submitBtn).not.toBeDisabled()
    fireEvent.click(submitBtn)

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'AI 草稿委托人工确认抽屉' })).not.toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /05.*仿真交易台 VeighNa/i }))
    await waitFor(() => {
      expect(screen.getByText('VN-20261129-004')).toBeInTheDocument()
    })
  })
})
