import { AlertTriangle, RotateCcw } from 'lucide-react'
import { Component, type ReactNode } from 'react'

type ErrorBoundaryProps = {
  children: ReactNode
  resetKey?: string
}

type ErrorBoundaryState = {
  hasError: boolean
  message: string
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false, message: '' }

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return {
      hasError: true,
      message: error?.message || '当前视图渲染发生意外异常。',
    }
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false, message: '' })
    }
  }

  render() {
    if (!this.state.hasError) return this.props.children
    return (
      <section className="ct-error-boundary" role="alert">
        <div className="ct-error-boundary__card">
          <span className="ct-error-boundary__icon"><AlertTriangle size={20} /></span>
          <div>
            <span className="section-kicker">VIEW RECOVERY</span>
            <h2>当前研究视图载入中断</h2>
            <p>{this.state.message}</p>
          </div>
          <button
            type="button"
            className="primary-button"
            onClick={() => this.setState({ hasError: false, message: '' })}
          >
            <RotateCcw size={14} />重新加载视图
          </button>
        </div>
      </section>
    )
  }
}
