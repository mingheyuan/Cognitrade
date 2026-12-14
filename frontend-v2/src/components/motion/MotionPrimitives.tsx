import React from 'react'
import { motion } from 'motion/react'
import { cn } from '../../lib/cn'

export function StaggerGroup({
  children,
  className,
}: {
  children: React.ReactNode
  className?: string
}) {
  return (
    <motion.div
      initial="hidden"
      animate="visible"
      variants={{
        hidden: {},
        visible: {
          transition: {
            staggerChildren: 0.038,
          },
        },
      }}
      className={className}
    >
      {children}
    </motion.div>
  )
}

export function StaggerItem({
  children,
  className,
}: {
  children: React.ReactNode
  className?: string
}) {
  return (
    <motion.div
      variants={{
        hidden: { opacity: 0, y: 10 },
        visible: {
          opacity: 1,
          y: 0,
          transition: { duration: 0.3, ease: [0.22, 1, 0.36, 1] },
        },
      }}
      className={className}
    >
      {children}
    </motion.div>
  )
}

export function FlowConnector({
  colorVar = 'var(--primary)',
  className,
}: {
  colorVar?: string
  className?: string
}) {
  return (
    <div className={cn('hidden items-center justify-center md:flex shrink-0', className)} aria-hidden="true">
      <svg width="28" height="14" viewBox="0 0 28 14" className="overflow-visible">
        <line x1="2" y1="7" x2="22" y2="7" stroke={colorVar} strokeWidth="2" className="flow-dash" />
        <polygon points="20,3 27,7 20,11" fill={colorVar} />
      </svg>
    </div>
  )
}
