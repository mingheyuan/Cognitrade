import { useCallback, useEffect, useState } from 'react'
import type { WorkspaceId } from '../types/quant'

const paths: Record<WorkspaceId, string> = {
  command: '',
  pit: 'market-data',
  research: 'uzi-methods',
  alpha: 'strategies',
  paper: 'paper-trading',
}

const workspaces = new Map<string, WorkspaceId>([
  [paths.command, 'command'],
  [paths.pit, 'pit'],
  [paths.research, 'research'],
  [paths.alpha, 'alpha'],
  [paths.paper, 'paper'],
  ['overview', 'command'],
  ['screening', 'command'],
  ['funds', 'research'],
  ['runs', 'research'],
])

function currentWorkspace(): WorkspaceId {
  const base = import.meta.env.BASE_URL
  const path = window.location.pathname
  const relative = path.startsWith(base) ? path.slice(base.length) : path
  return workspaces.get(relative.replace(/^\/+|\/+$/g, '')) ?? 'command'
}

export function useWorkspaceNavigation(): readonly [WorkspaceId, (id: WorkspaceId) => void] {
  const [active, setActive] = useState(currentWorkspace)

  useEffect(() => {
    const restore = () => setActive(currentWorkspace())
    window.addEventListener('popstate', restore)
    return () => window.removeEventListener('popstate', restore)
  }, [])

  const navigate = useCallback((id: WorkspaceId) => {
    const path = import.meta.env.BASE_URL + paths[id]
    if (window.location.pathname !== path) window.history.pushState(null, '', path)
    setActive(id)
  }, [])

  return [active, navigate]
}
