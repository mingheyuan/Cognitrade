import { MotionConfig } from 'motion/react'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { CognitradeProvider } from './CognitradeContext'
import { ThemeProvider } from './theme/ThemeContext'
import './styles.css'
import './styles/finance-components.css'
import './styles/market-data-center.css'
import './styles/theme-redesign.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <MotionConfig reducedMotion="user">
      <ThemeProvider>
        <CognitradeProvider>
          <App />
        </CognitradeProvider>
      </ThemeProvider>
    </MotionConfig>
  </StrictMode>,
)
