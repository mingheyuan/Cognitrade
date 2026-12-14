import { AnimatePresence, motion, type HTMLMotionProps } from 'motion/react'
import { type PointerEvent, type ReactNode, useCallback } from 'react'
import { createPortal } from 'react-dom'
import { SPRING_SMOOTH } from './motion-config'

type PageTransitionProps = {
  viewKey: string
  children: ReactNode
  className?: string
}

export function PageTransition({ viewKey, children, className }: PageTransitionProps) {
  return (
    <AnimatePresence mode="wait" initial={false}>
      <motion.div
        key={viewKey}
        className={className ? `ct-page-stage ${className}` : 'ct-page-stage'}
        initial={{ opacity: 0, y: 10 }}
        animate={{ opacity: 1, y: 0 }}
        exit={{ opacity: 0, y: -6 }}
        transition={{ duration: 0.24, ease: [0.22, 1, 0.36, 1] }}
      >
        {children}
      </motion.div>
    </AnimatePresence>
  )
}

type SpotlightCardProps = HTMLMotionProps<'div'> & {
  children: ReactNode
}

export function SpotlightCard({ children, className = '', onPointerMove, ...props }: SpotlightCardProps) {
  const handlePointerMove = useCallback(
    (event: PointerEvent<HTMLDivElement>) => {
      const rect = event.currentTarget.getBoundingClientRect()
      event.currentTarget.style.setProperty('--mx', `${event.clientX - rect.left}px`)
      event.currentTarget.style.setProperty('--my', `${event.clientY - rect.top}px`)
      onPointerMove?.(event)
    },
    [onPointerMove],
  )

  return (
    <motion.div
      className={`ct-spotlight-card ${className}`.trim()}
      onPointerMove={handlePointerMove}
      whileHover={{ y: -2 }}
      transition={SPRING_SMOOTH}
      {...props}
    >
      {children}
    </motion.div>
  )
}

type MotionModalProps = {
  open: boolean
  onClose: () => void
  ariaLabel: string
  className?: string
  backdropClassName?: string
  children: ReactNode
}

export function MotionModal({
  open,
  onClose,
  ariaLabel,
  className = '',
  backdropClassName = 'api-dialog-backdrop',
  children,
}: MotionModalProps) {
  return createPortal(
    <AnimatePresence>
      {open && (
        <motion.div
          className={backdropClassName}
          role="presentation"
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.18 }}
          onMouseDown={onClose}
        >
          <motion.div
            className={className}
            role="dialog"
            aria-modal="true"
            aria-label={ariaLabel}
            initial={{ opacity: 0, y: -12, scale: 0.96 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 8, scale: 0.97 }}
            transition={SPRING_SMOOTH}
            onMouseDown={(event) => event.stopPropagation()}
          >
            {children}
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body,
  )
}
