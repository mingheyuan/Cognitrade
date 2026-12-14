import { useEffect, useMemo, useRef, useState } from 'react'
import { AnimatePresence, motion } from 'motion/react'
import { Search } from 'lucide-react'
import type { HoldingItem, WorkspaceId } from '../../types/quant'

interface CommandPaletteProps {
  open: boolean
  holdings: HoldingItem[]
  onClose: () => void
  onSelectDraft: (code: string) => void
  onSwitchWorkspace: (ws: WorkspaceId) => void
}

export function CommandPalette({
  open,
  holdings,
  onClose,
  onSelectDraft,
  onSwitchWorkspace,
}: CommandPaletteProps) {
  const [query, setQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const inputRef = useRef<HTMLInputElement>(null)

  const items = useMemo(
    () => [
      ...holdings.map((h) => ({
        id: `draft-${h.code}`,
        type: '标的草稿单',
        title: `${h.code} ${h.name} · 生成草稿单`,
        sub: `UZI ${h.uziScore.toFixed(1)} · 现价 ¥${h.price.toFixed(2)}`,
        run: () => {
          onClose()
          onSelectDraft(h.code)
        },
      })),
      {
        id: 'ws-command',
        type: '工作台',
        title: '01 指挥舱 Command',
        sub: '默认主视角与闭环拓扑',
        run: () => {
          onClose()
          onSwitchWorkspace('command')
        },
      },
      {
        id: 'ws-pit',
        type: '工作台',
        title: '02 PIT 数据基建',
        sub: '快照锁与 Source Gap 审计',
        run: () => {
          onClose()
          onSwitchWorkspace('pit')
        },
      },
      {
        id: 'ws-research',
        type: '工作台',
        title: '03 UZI 投研台',
        sub: '22维量化 + 6维定性 + 12人圆桌',
        run: () => {
          onClose()
          onSwitchWorkspace('research')
        },
      },
      {
        id: 'ws-alpha',
        type: '工作台',
        title: '04 Alpha 策略实验室',
        sub: 'v2.4 验证门禁与回测曲线',
        run: () => {
          onClose()
          onSwitchWorkspace('alpha')
        },
      },
      {
        id: 'ws-paper',
        type: '工作台',
        title: '05 仿真交易台 VeighNa',
        sub: '委托簿与手动/草稿调参下单',
        run: () => {
          onClose()
          onSwitchWorkspace('paper')
        },
      },
    ],
    [holdings, onClose, onSelectDraft, onSwitchWorkspace],
  )

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    if (!q) return items
    return items.filter(
      (it) => it.title.toLowerCase().includes(q) || it.sub.toLowerCase().includes(q),
    )
  }, [items, query])

  useEffect(() => {
    if (open) {
      setQuery('')
      setActiveIndex(0)
      window.setTimeout(() => inputRef.current?.focus(), 20)
    }
  }, [open])

  useEffect(() => {
    setActiveIndex(0)
  }, [query])

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActiveIndex((prev) => (filtered.length ? (prev + 1) % filtered.length : 0))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActiveIndex((prev) => (filtered.length ? (prev - 1 + filtered.length) % filtered.length : 0))
    } else if (e.key === 'Enter' && filtered[activeIndex]) {
      e.preventDefault()
      filtered[activeIndex].run()
    }
  }

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.16 }}
          onClick={onClose}
          className="fixed inset-0 z-50 flex items-start justify-center bg-black/55 px-4 pt-16 backdrop-blur-sm"
        >
          <motion.div
            initial={{ opacity: 0, scale: 0.96, y: -8 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.96, y: -8 }}
            transition={{ type: 'spring', stiffness: 420, damping: 32 }}
            onClick={(e) => e.stopPropagation()}
            className="linear-surface w-full max-w-lg overflow-hidden rounded-2xl shadow-2xl"
          >
            <div className="flex items-center gap-2 border-b border-[var(--border)] px-4 py-3">
              <Search className="h-4 w-4 text-[var(--muted)]" />
              <input
                ref={inputRef}
                type="text"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder="搜索标的 (如 002371)、切换工作台或直达草稿单..."
                className="w-full bg-transparent text-sm text-[var(--fg)] outline-none placeholder:text-[var(--placeholder)]"
              />
              <kbd className="rounded border border-[var(--border)] px-1.5 py-0.5 text-xs text-[var(--muted)] tabular-mono">
                ESC
              </kbd>
            </div>

            <div className="max-h-72 space-y-1 overflow-y-auto p-2">
              {filtered.length > 0 ? (
                filtered.map((it, idx) => (
                  <button
                    key={it.id}
                    type="button"
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={it.run}
                    className={`flex w-full cursor-pointer items-center justify-between rounded-xl px-3 py-2 text-left transition-colors ${
                      idx === activeIndex
                        ? 'bg-[color-mix(in_srgb,var(--primary)_14%,transparent)]'
                        : 'hover:bg-[color-mix(in_srgb,var(--fg)_5%,transparent)]'
                    }`}
                  >
                    <div>
                      <div className="text-xs font-semibold text-[var(--fg)]">{it.title}</div>
                      <div className="text-xs text-[var(--muted)]">{it.sub}</div>
                    </div>
                    <span className="rounded border border-[var(--border)] px-1.5 py-0.5 text-xs text-[var(--muted)]">
                      {it.type}
                    </span>
                  </button>
                ))
              ) : (
                <div className="p-4 text-center text-xs text-[var(--muted)]">未找到匹配的标的或指令</div>
              )}
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
