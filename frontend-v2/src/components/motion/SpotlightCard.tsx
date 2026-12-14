import React, { useRef, useState } from 'react'
import { motion, useMotionTemplate, useMotionValue, useSpring } from 'motion/react'
import { cn } from '../../lib/cn'

interface SpotlightCardProps extends React.HTMLAttributes<HTMLDivElement> {
  children: React.ReactNode
  beam?: boolean
  spotlightRadius?: number
  className?: string
  contentClassName?: string
}

export function SpotlightCard({
  children,
  beam = false,
  spotlightRadius = 300,
  className,
  contentClassName,
  onPointerMove,
  onPointerEnter,
  onPointerLeave,
  ...rest
}: SpotlightCardProps) {
  const cardRef = useRef<HTMLDivElement>(null)
  const [hovered, setHovered] = useState(false)

  const rawX = useMotionValue(-999)
  const rawY = useMotionValue(-999)
  const springX = useSpring(rawX, { stiffness: 260, damping: 28, mass: 0.5 })
  const springY = useSpring(rawY, { stiffness: 260, damping: 28, mass: 0.5 })

  const spotlightBg = useMotionTemplate`radial-gradient(${spotlightRadius}px circle at ${springX}px ${springY}px, color-mix(in srgb, var(--primary) 9%, transparent), transparent 72%)`
  const borderGlow = useMotionTemplate`radial-gradient(${Math.round(spotlightRadius * 0.72)}px circle at ${springX}px ${springY}px, color-mix(in srgb, var(--primary) 30%, transparent), transparent 70%)`

  const handleMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const rect = cardRef.current?.getBoundingClientRect()
    if (rect) {
      rawX.set(e.clientX - rect.left)
      rawY.set(e.clientY - rect.top)
    }
    onPointerMove?.(e)
  }

  return (
    <div
      ref={cardRef}
      onPointerMove={handleMove}
      onPointerEnter={(e) => {
        setHovered(true)
        onPointerEnter?.(e)
      }}
      onPointerLeave={(e) => {
        setHovered(false)
        onPointerLeave?.(e)
      }}
      className={cn(
        'linear-surface relative overflow-hidden rounded-2xl transition-colors duration-200 hover:border-[color-mix(in_srgb,var(--primary)_36%,var(--card-border))]',
        className,
      )}
      {...rest}
    >
      {/* Spring pointer surface spotlight */}
      <motion.div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 z-[1] !m-0"
        style={{ background: spotlightBg }}
        animate={{ opacity: hovered ? 1 : 0 }}
        transition={{ duration: 0.22 }}
      />

      {/* Subtle border highlight following cursor */}
      <motion.div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 z-[1] !m-0 rounded-[inherit] p-[1px]"
        style={{
          background: borderGlow,
          WebkitMask: 'linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0)',
          WebkitMaskComposite: 'xor',
          maskComposite: 'exclude',
        }}
        animate={{ opacity: hovered ? 1 : 0 }}
        transition={{ duration: 0.22 }}
      />

      {/* Optional perimeter conic border beam */}
      {beam && <div aria-hidden="true" className="border-beam-ring !m-0" />}

      <div className={cn('relative z-[2] h-full', contentClassName)}>{children}</div>
    </div>
  )
}
