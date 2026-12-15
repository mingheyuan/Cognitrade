import { Sparkles, X } from 'lucide-react'
import { type FormEvent, useEffect, useRef, useState } from 'react'
import { MotionModal } from '../motion/MotionPrimitives'

type PromptModalProps = {
  open: boolean
  kicker?: string
  title: string
  description: string
  label: string
  placeholder?: string
  initialValue: string
  confirmLabel: string
  multiline?: boolean
  onCancel: () => void
  onConfirm: (value: string) => void
}

export function PromptModal({
  open,
  kicker = 'ACTION CONFIRMATION',
  title,
  description,
  label,
  placeholder,
  initialValue,
  confirmLabel,
  multiline = false,
  onCancel,
  onConfirm,
}: PromptModalProps) {
  const [value, setValue] = useState(initialValue)
  const inputRef = useRef<HTMLInputElement>(null)
  const areaRef = useRef<HTMLTextAreaElement>(null)

  useEffect(() => {
    if (!open) return
    queueMicrotask(() => setValue(initialValue))
    window.requestAnimationFrame(() => {
      if (multiline) areaRef.current?.focus()
      else inputRef.current?.focus()
    })
  }, [initialValue, multiline, open])

  const submit = (event: FormEvent) => {
    event.preventDefault()
    const trimmed = value.trim()
    if (!trimmed) return
    onConfirm(trimmed)
  }

  return (
    <MotionModal open={open} onClose={onCancel} ariaLabel={title} className="api-dialog ct-prompt-dialog">
      <form onSubmit={submit}>
        <div className="api-dialog-heading">
          <span className="stat-icon stat-icon--mint"><Sparkles size={17} /></span>
          <div>
            <span className="section-kicker">{kicker}</span>
            <h2>{title}</h2>
          </div>
          <button type="button" className="icon-button" onClick={onCancel} aria-label="关闭弹窗">
            <X size={16} />
          </button>
        </div>
        <p>{description}</p>
        <label>
          <span>{label}</span>
          {multiline ? (
            <textarea
              ref={areaRef}
              rows={3}
              value={value}
              onChange={(event) => setValue(event.target.value)}
              placeholder={placeholder}
              required
            />
          ) : (
            <input
              ref={inputRef}
              value={value}
              onChange={(event) => setValue(event.target.value)}
              placeholder={placeholder}
              required
            />
          )}
        </label>
        <div className="api-dialog-actions">
          <button type="button" className="secondary-button" onClick={onCancel}>取消</button>
          <button type="submit" className="primary-button" disabled={!value.trim()}>{confirmLabel}</button>
        </div>
      </form>
    </MotionModal>
  )
}
