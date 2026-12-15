import type { Transition } from 'motion/react'

/** 60fps.design inspired spring & easing physics */
export const SPRING_SMOOTH: Transition = {
  type: 'spring',
  stiffness: 340,
  damping: 32,
  mass: 0.85,
}

export const SPRING_BOUNCE: Transition = {
  type: 'spring',
  stiffness: 420,
  damping: 26,
  mass: 0.75,
}

export const EASE_SNAP: Transition = {
  duration: 0.26,
  ease: [0.22, 1, 0.36, 1],
}
