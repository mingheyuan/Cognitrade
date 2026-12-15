import { afterEach, describe, expect, it, vi } from 'vitest'
import { cognitradeApi, getStoredApiBase, setStoredApiBase, setStoredToken, subscribeRunEvents } from '../lib/api'

const variable = 'VITE_COGNITRADE_API_BASE_URL'
const root = 'https://offline-example.invalid/gateway'

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  setStoredApiBase('')
  setStoredToken('')
})

describe('Pages API configuration', () => {
  it.each([
    [undefined, ''],
    ['/api/v1', ''],
    [root, root],
    [`  ${root}/api/v1/  `, root],
  ])('uses the right versioned paths for %s', async (configured, expected) => {
    vi.stubEnv(variable, configured)
    const fetchMock = vi.fn(async () => Response.json({}))
    vi.stubGlobal('fetch', fetchMock)
    await cognitradeApi.getSystemStatus()
    await cognitradeApi.getPaperEngine()
    expect(fetchMock).toHaveBeenNthCalledWith(1, `${expected}/api/v1/system/status`, expect.anything())
    expect(fetchMock).toHaveBeenNthCalledWith(2, `${expected}/api/v2/finance/paper/engine`, expect.anything())
  })

  it('uses the same configured origin for the authenticated event stream', () => {
    vi.stubEnv(variable, `${root}/api/v1`)
    setStoredToken('test')
    const fetchMock = vi.fn(async () => new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetchMock)
    const stop = subscribeRunEvents('run/12', vi.fn())
    stop()
    expect(fetchMock).toHaveBeenCalledWith(`${root}/api/v1/runs/run%2F12/events/stream`, expect.anything())
  })

  it('keeps a local override until the user clears it', () => {
    vi.stubEnv(variable, `${root}/api/v1`)
    setStoredApiBase(' https://user.invalid/ ')
    expect(getStoredApiBase()).toBe('https://user.invalid')
    setStoredApiBase('')
    expect(getStoredApiBase()).toBe(root)
  })

  it('keeps the build setting when browser storage is unavailable', () => {
    vi.stubEnv(variable, root)
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('Storage disabled', 'SecurityError')
    })
    expect(getStoredApiBase()).toBe(root)
  })
})
