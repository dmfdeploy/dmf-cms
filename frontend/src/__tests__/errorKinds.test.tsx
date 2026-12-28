/**
 * The typed failure contract (dmfdeploy/dmfdeploy#611): apiCall tells the
 * failure kinds apart, App redirects to login only for a 401, and the failure
 * text follows the kind.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router'
import App from '../App'
import ReasonConfirm from '../components/ReasonConfirm'
import { APIError, apiCall } from '../api/client'
import { REQUEST_INVALID_TEXT, REQUEST_NETWORK_TEXT, REQUEST_TIMEOUT_TEXT, REQUEST_UNAUTHENTICATED_TEXT, REQUEST_UNKNOWN_TEXT, requestFailureText } from '../lib/requestFailureText'

const ME = { subject: 'ops', display_name: 'Ops', email: 'o@x.example', role: 'engineer', real_role: 'engineer',
  view_as_active: false, groups: [], awx_configured: true, authentik_configured: true }

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

async function caught(respond: () => Response | Promise<Response>, options?: Parameters<typeof apiCall>[1]) {
  vi.stubGlobal('fetch', vi.fn(async () => respond()))
  return (await apiCall('/api/x', options).catch((e: unknown) => e)) as APIError
}

describe('apiCall kinds', () => {
  it('maps a non-JSON 502 to kind server', async () => {
    const e = await caught(() => new Response('<html>bad gateway</html>', { status: 502 }))
    expect(e).toBeInstanceOf(APIError)
    expect(e.kind).toBe('server')
    expect(e.status).toBe(502)
  })

  it('maps an upstream 401 passthrough to server, not a signed-out session', async () => {
    const e = await caught(() => json({ error: 'upstream request failed', upstream: 'awx', request_id: 'r1' }, 401))
    expect(e.kind).toBe('server')
    expect(requestFailureText(e)).toBe(REQUEST_UNKNOWN_TEXT)
    expect(requestFailureText(e)).not.toBe(REQUEST_UNAUTHENTICATED_TEXT)
  })

  it('maps a 2xx body that is not JSON to kind server', async () => {
    const e = await caught(() => new Response('ok', { status: 200 }))
    expect(e.kind).toBe('server')
  })

  it.each([
    [401, 'unauthenticated'], [403, 'forbidden'], [404, 'not-found'], [409, 'conflict'],
    [400, 'invalid'], [413, 'invalid'], [415, 'invalid'], [422, 'invalid'],
    [500, 'server'], [503, 'server'], [429, 'server'],
  ])('maps %i to %s', async (status, kind) => {
    expect((await caught(() => json({ error: 'x' }, status))).kind).toBe(kind)
  })

  it('maps a failed fetch to network, with the request treated as sent', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('Failed to fetch') }))
    const e = (await apiCall('/api/x').catch((err: unknown) => err)) as APIError
    expect(e.kind).toBe('network')
    expect(e.dispatched).toBe(true)
  })

  it('reports dispatched false when the caller signal was already aborted', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const e = (await apiCall('/api/x', { signal: AbortSignal.abort() }).catch((err: unknown) => err)) as APIError
    expect(e.dispatched).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('ends a stalled request in timeout', async () => {
    vi.useFakeTimers()
    vi.stubGlobal('fetch', vi.fn((_p: string, init: RequestInit) => new Promise((_res, rej) => {
      init.signal?.addEventListener('abort', () => rej(init.signal?.reason))
    })))
    const pending = apiCall('/api/x', { timeoutMs: 1000 }).catch((e: unknown) => e)
    await vi.advanceTimersByTimeAsync(1001)
    expect(((await pending) as APIError).kind).toBe('timeout')
  })

  it.each([
    [400, 'confirmation-required'],
    [422, 'confirmation-mismatch'],
  ])('gives purge %i %s kind invalid, and says nothing was changed', async (status, error) => {
    const e = await caught(() => json({ error }, status))
    expect(e.kind).toBe('invalid')
    expect(requestFailureText(e)).toMatch(/nothing was changed/)
  })
})

describe('failure text by kind', () => {
  it('a network error on a write says the outcome is unknown', () => {
    const text = requestFailureText(new APIError(0, '', 'Failed', 'network'))
    expect(text).toBe(REQUEST_NETWORK_TEXT)
    expect(text).toMatch(/may have run/)
    expect(text).not.toMatch(/nothing was changed/)
  })

  it.each([
    ['network', 0, REQUEST_NETWORK_TEXT],
    ['timeout', 0, REQUEST_TIMEOUT_TEXT],
    ['unauthenticated', 401, REQUEST_UNAUTHENTICATED_TEXT],
  ] as const)('ReasonConfirm gives a sent %s failure its own text, never "nothing was changed"', (kind, status, text) => {
    const error = new APIError(status, status ? JSON.stringify({ error: 'unauthorized' }) : '', 'x', kind)
    render(<ReasonConfirm title="T" description="D" error={error} onConfirm={vi.fn()} onCancel={() => {}} />)
    expect(screen.getByText(text)).toBeTruthy()
    expect(screen.queryByText(/nothing was changed/)).toBeNull()
  })

  it('ReasonConfirm says nothing was changed for an invalid request', () => {
    const error = new APIError(422, JSON.stringify({ error: 'confirmation-mismatch' }), 'x')
    render(<ReasonConfirm title="T" description="D" error={error} onConfirm={vi.fn()} onCancel={() => {}} />)
    expect(screen.getByText(REQUEST_INVALID_TEXT)).toBeTruthy()
  })
})

describe('App redirect on /api/me', () => {
  function renderApp(me: () => Response) {
    const href = vi.fn()
    const location = { ...window.location, pathname: '/', set href(v: string) { href(v) } }
    vi.stubGlobal('location', location)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = (typeof input === 'string' ? input : (input as Request).url).toString()
      return url.endsWith('/api/me') ? me() : json({})
    }))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter><App /></MemoryRouter>
      </QueryClientProvider>,
    )
    return { href, client }
  }

  it('does not redirect on a 500', async () => {
    const { href } = renderApp(() => json({ error: 'boom' }, 500))
    await screen.findByText(/could not load your session/)
    expect(href).not.toHaveBeenCalled()
  })

  it('redirects on a refetch 401 while a user is held', async () => {
    let calls = 0
    const { href, client } = renderApp(() => (++calls === 1 ? json(ME) : json({ error: 'unauthorized' }, 401)))
    await waitFor(() => expect(calls).toBe(1))
    await waitFor(() => expect(client.getQueryData(['user'])).toBeTruthy())
    expect(href).not.toHaveBeenCalled()
    await client.refetchQueries({ queryKey: ['user'] })
    await waitFor(() => expect(href).toHaveBeenCalledWith('/auth/login'))
  })
})
