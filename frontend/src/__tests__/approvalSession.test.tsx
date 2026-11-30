/**
 * The approval session card (D9): nothing shows while the value is off, a start sends an
 * entry name only, a failure shows one message, and a session never reaches a query or storage.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ApprovalSessionCard from '../components/ApprovalSessionCard'
import type { UserIdentity } from '../api/types'

const USER: UserIdentity = {
  subject: 'ops', display_name: 'Ops', email: 'ops@dmf.example.com', role: 'admin',
  real_role: 'admin', view_as_active: false, groups: [], awx_configured: true,
  authentik_configured: true, approval_enabled: true,
}
const TRUST = {
  network_mode: 'lan', approval_page_name: 'dmf-ab12.local', ca_fingerprint_sha256: '',
  ca_not_after: '', sandbox: true,
}
const SESSION = { session: 'SESSIONID123', code: '4F7K2QAB', expires_at: 4102444800 }
const UNREACHABLE =
  "The approval service didn't answer. If a session started, it ends by itself within 10 minutes. Try again."

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function stubApi(user: Partial<UserIdentity>, start: () => Response = () => json(SESSION)) {
  const calls: { url: string; body: string }[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    calls.push({ url, body: String(init?.body ?? '') })
    if (url.includes('/api/me')) return json({ ...USER, ...user })
    if (url.includes('/api/platform-trust')) return json(TRUST)
    if (url.includes('/api/approval/sessions')) return start()
    return json({})
  }))
  return calls
}

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(<QueryClientProvider client={queryClient}><ApprovalSessionCard /></QueryClientProvider>)
  return { queryClient, ...view }
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  window.localStorage.clear()
  window.sessionStorage.clear()
})

describe('while the value is off', () => {
  it.each([
    ['the value is off', { approval_enabled: false }],
    ['the flag is absent', { approval_enabled: undefined }],
    ['the role is below admin', { role: 'operator' as const }],
  ])('shows nothing and sends no request when %s', async (_name, user) => {
    // Catches a card or a request that doesn't wait for the value.
    const calls = stubApi(user)
    const { container } = renderCard()
    await waitFor(() => expect(calls.some((c) => c.url.includes('/api/me'))).toBe(true))
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
    expect(container.textContent).toBe('')
    expect(screen.queryByText('Enroll a passkey')).toBeNull()
    expect(calls.filter((c) => c.url.includes('/api/approval'))).toEqual([])
  })
})

describe('session start', () => {
  it('sends the entry name only and shows the link, code, address and expiry', async () => {
    // Catches a body with a second field, and a card that omits one of the four shown values.
    const calls = stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Remove a passkey'))
    expect(await screen.findByTestId('approval-code')).toHaveProperty('textContent', SESSION.code)
    const post = calls.find((c) => c.url.includes('/api/approval/sessions'))
    expect(JSON.parse(post!.body)).toEqual({ entry: 'remove' })
    expect(screen.getByText('dmf-ab12.local')).toBeTruthy()
    const link = screen.getByRole('link')
    expect(link.getAttribute('href')).toBe('https://dmf-ab12.local/#SESSIONID123')
    expect(screen.getByText('Expires').nextSibling?.textContent).toBeTruthy()
    expect(document.querySelector('svg')).not.toBeNull()
  })

  it('sends enroll for the enrollment button', async () => {
    const calls = stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    const post = calls.find((c) => c.url.includes('/api/approval/sessions'))
    expect(JSON.parse(post!.body)).toEqual({ entry: 'enroll' })
  })

  it('shows no bootstrap code, copy or PRF value, even if the answer carries them', async () => {
    // Catches a card that renders more of the answer than the four named values.
    stubApi({}, () => json({ ...SESSION, bootstrap_code: 'BOOTCODE', copy: 'COPYBYTES', prf: 'PRFVALUE' }))
    const { container } = renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    for (const secret of ['BOOTCODE', 'COPYBYTES', 'PRFVALUE']) {
      expect(container.innerHTML).not.toContain(secret)
    }
  })

  it.each([
    [409, 'The approval service can\'t start this now. Nothing was started.'],
    [502, 'The approval service refused the console. Nothing was started.'],
    [503, UNREACHABLE],
  ])('shows one message for a %s and no session', async (status, message) => {
    // Catches a failure that shows nothing, two messages, or a leftover session.
    const calls = stubApi({}, () => json({ error: message }, status))
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toBe(message)
    expect(screen.queryByTestId('approval-code')).toBeNull()
    expect(calls.filter((c) => c.url.includes('/api/approval/sessions'))).toHaveLength(1)
  })

  it('shows the unreachable message when the request itself fails, and does not retry', async () => {
    const calls = stubApi({}, () => { throw new TypeError('Failed to fetch') })
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    await act(async () => { await new Promise((r) => setTimeout(r, 30)) })
    expect(calls.filter((c) => c.url.includes('/api/approval/sessions'))).toHaveLength(1)
  })
})

describe('a second start that fails', () => {
  function stubSecondFails(first: { expires_at: number }) {
    let n = 0
    stubApi({}, () => (n++ === 0 ? json({ ...SESSION, ...first }) : json({ error: UNREACHABLE }, 503)))
  }

  it('leaves only the failure message after a live session', async () => {
    // Catches a failed start that leaves the previous QR code, link and code beside the alert.
    stubSecondFails({ expires_at: 4102444800 })
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    fireEvent.click(screen.getByRole('button', { name: 'Enroll a passkey' }))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    expect(screen.queryByTestId('approval-code')).toBeNull()
    expect(screen.queryByRole('link')).toBeNull()
    expect(document.querySelector('svg')).toBeNull()
  })

  it('leaves only the failure message after an expired session', async () => {
    // Catches a failed start that leaves the expiry status beside the alert.
    stubSecondFails({ expires_at: Math.floor(Date.now() / 1000) + 1 })
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    await screen.findByText('This session has expired. Start a new one.', {}, { timeout: 4000 })
    fireEvent.click(screen.getByText('Enroll a passkey'))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    expect(screen.queryByText('This session has expired. Start a new one.')).toBeNull()
  }, 8000)
})

describe('the shown session', () => {
  it('is replaced by one plain message when it expires', async () => {
    // Catches a card that keeps showing an expired QR code.
    stubApi({}, () => json({ ...SESSION, expires_at: Math.floor(Date.now() / 1000) + 2 }))
    renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    expect(await screen.findByText('This session has expired. Start a new one.', {}, { timeout: 4000 })).toBeTruthy()
    expect(screen.queryByTestId('approval-code')).toBeNull()
    expect(document.querySelector('svg')).toBeNull()
  }, 8000)

  it('is gone after a reload and never reaches a query, storage or the console log', async () => {
    // Catches a session ID or short code kept in the query cache, browser storage or a log line.
    const log = vi.spyOn(console, 'log').mockImplementation(() => {})
    stubApi({})
    const first = renderCard()
    fireEvent.click(await screen.findByText('Enroll a passkey'))
    await screen.findByTestId('approval-code')
    const cached = JSON.stringify(first.queryClient.getQueryCache().getAll().map((q) => q.state.data))
    expect(cached).not.toContain(SESSION.session)
    expect(cached).not.toContain(SESSION.code)
    const stored = JSON.stringify({ ...window.localStorage, ...window.sessionStorage })
    expect(stored).not.toContain(SESSION.session)
    expect(stored).not.toContain(SESSION.code)
    expect(log).not.toHaveBeenCalled()
    first.unmount()
    renderCard()
    await screen.findByText('Enroll a passkey')
    expect(screen.queryByTestId('approval-code')).toBeNull()
  })
})
