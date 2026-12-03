/**
 * The approval session card (D9, D9a): nothing shows while the value is off, a start sends an
 * entry name only, each screen renders its text, codes and controls, a failure shows one
 * message, and a session never reaches a query or storage.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
vi.mock('qrcode.react', () => ({
  QRCodeSVG: ({ value }: { value: string }) => <svg data-testid="qr" data-value={value} />,
}))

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
    expect(screen.queryByText('Add a device')).toBeNull()
    expect(calls.filter((c) => c.url.includes('/api/approval'))).toEqual([])
  })
})

describe('session start', () => {
  it('sends the entry name only and shows the code, address and expiry', async () => {
    // Catches a body with a second field, and a card that omits one of the four shown values.
    const calls = stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Remove a device'))
    expect(await screen.findByTestId('approval-code')).toHaveProperty('textContent', SESSION.code)
    const post = calls.find((c) => c.url.includes('/api/approval/sessions'))
    expect(JSON.parse(post!.body)).toEqual({ entry: 'remove' })
    expect(screen.getByText('dmf-ab12.local')).toBeTruthy()
    expect(screen.getByTestId('qr').getAttribute('data-value')).toBe('https://dmf-ab12.local/#SESSIONID123.remove')
    expect(screen.queryByText('Link')).toBeNull()
    expect(screen.getByText('Expires').nextSibling?.textContent).toBeTruthy()
    expect(document.querySelector('svg')).not.toBeNull()
  })

  it('sends enroll for the enrollment button', async () => {
    const calls = stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    const post = calls.find((c) => c.url.includes('/api/approval/sessions'))
    expect(JSON.parse(post!.body)).toEqual({ entry: 'enroll' })
  })

  it('shows no bootstrap code, copy or PRF value, even if the answer carries them', async () => {
    // Catches a card that renders more of the answer than the four named values.
    stubApi({}, () => json({ ...SESSION, bootstrap_code: 'BOOTCODE', copy: 'COPYBYTES', prf: 'PRFVALUE' }))
    const { container } = renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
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
    fireEvent.click(await screen.findByText('Add a device'))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toBe(message)
    expect(screen.queryByTestId('approval-code')).toBeNull()
    expect(calls.filter((c) => c.url.includes('/api/approval/sessions'))).toHaveLength(1)
  })

  it('shows the unreachable message when the request itself fails, and does not retry', async () => {
    const calls = stubApi({}, () => { throw new TypeError('Failed to fetch') })
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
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
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    fireEvent.click(screen.getByRole('button', { name: 'Add a device' }))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    expect(screen.queryByTestId('approval-code')).toBeNull()
    expect(screen.queryByRole('link')).toBeNull()
    expect(screen.queryByTestId('qr')).toBeNull()
  })

  it('leaves only the failure message after the second code showed', async () => {
    // Catches a failed start that leaves the second code, its sentence or the controls.
    stubSecondFails({ expires_at: 4102444800 })
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    fireEvent.click(screen.getByText('Use another device to approve'))
    expect(screen.getAllByTestId('qr')).toHaveLength(2)
    fireEvent.click(screen.getByRole('button', { name: 'Add a device' }))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    expect(screen.queryByTestId('qr')).toBeNull()
    expect(screen.queryByText('Continue on this device')).toBeNull()
    expect(screen.queryByText(/has a passkey for/)).toBeNull()
  })

  it('leaves only the failure message after an expired session', async () => {
    // Catches a failed start that leaves the expiry status beside the alert.
    stubSecondFails({ expires_at: Math.floor(Date.now() / 1000) + 1 })
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    await screen.findByText('This session has expired. Start a new one.', {}, { timeout: 4000 })
    fireEvent.click(screen.getByText('Add a device'))
    expect((await screen.findByRole('alert')).textContent).toBe(UNREACHABLE)
    expect(screen.queryByText('This session has expired. Start a new one.')).toBeNull()
  }, 8000)
})

describe('the shown session', () => {
  it('is replaced by one plain message when it expires', async () => {
    // Catches a card that keeps showing an expired QR code.
    stubApi({}, () => json({ ...SESSION, expires_at: Math.floor(Date.now() / 1000) + 2 }))
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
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
    fireEvent.click(await screen.findByText('Add a device'))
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
    await screen.findByText('Add a device')
    expect(screen.queryByTestId('approval-code')).toBeNull()
  })
})

describe('the card screens', () => {
  const NEW = 'https://dmf-ab12.local/#SESSIONID123.new'
  const APPROVE = 'https://dmf-ab12.local/#SESSIONID123.approve'
  const REMOVE = 'https://dmf-ab12.local/#SESSIONID123.remove'
  const qrValues = () => screen.getAllByTestId('qr').map((q) => q.getAttribute('data-value'))

  it('renders the first screen text and the two button texts', async () => {
    stubApi({})
    renderCard()
    expect(await screen.findByText('Add a device to this installation, or remove one. A session lasts 10 minutes.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Add a device' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Remove a device' })).toBeTruthy()
  })

  it('renders "Starting the session." while a start is pending and not after', async () => {
    let release: (r: Response) => void = () => {}
    const pending = new Promise<Response>((resolve) => { release = resolve })
    stubApi({}, () => pending as unknown as Response)
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    expect(await screen.findByText('Starting the session.')).toBeTruthy()
    await act(async () => { release(json(SESSION)) })
    await screen.findByTestId('approval-code')
    expect(screen.queryByText('Starting the session.')).toBeNull()
  })

  it('renders the add screen with a code for the new device and a continue control', async () => {
    stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    expect(screen.getByText('Scan this code with the new device.')).toBeTruthy()
    expect(qrValues()).toEqual([NEW])
    const link = screen.getByRole('link', { name: 'Continue on this device' })
    expect(link.getAttribute('href')).toBe(APPROVE)
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    expect(screen.getByRole('button', { name: 'Use another device to approve' })).toBeTruthy()
  })

  it('renders no second code before the press and one after it', async () => {
    stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    expect(screen.queryByText(/has a passkey for/)).toBeNull()
    expect(screen.getAllByTestId('qr')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Use another device to approve' }))
    expect(screen.getByText('Scan this code with a device that has a passkey for dmf-ab12.local.')).toBeTruthy()
    expect(qrValues()).toEqual([NEW, APPROVE])
    const [first, second] = qrValues() as string[]
    expect(first.replace('.new', '')).toBe(second.replace('.approve', ''))
    expect(screen.getByText('Scan this code with the new device.')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Continue on this device' })).toBeTruthy()
    expect((screen.getByRole('button', { name: 'Use another device to approve' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getAllByTestId('approval-code')).toHaveLength(1)
  })

  it('renders the remove screen with one code, a continue control and no second-device button', async () => {
    stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Remove a device'))
    await screen.findByTestId('approval-code')
    expect(screen.getByText('Scan this code with a device that already has a passkey, or continue here.')).toBeTruthy()
    expect(qrValues()).toEqual([REMOVE])
    expect(screen.getByRole('link', { name: 'Continue on this device' }).getAttribute('href')).toBe(REMOVE)
    expect(screen.queryByText('Use another device to approve')).toBeNull()
  })

  it('clears the second code when a new start succeeds', async () => {
    stubApi({})
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    fireEvent.click(screen.getByText('Use another device to approve'))
    expect(screen.getAllByTestId('qr')).toHaveLength(2)
    fireEvent.click(screen.getByRole('button', { name: 'Add a device' }))
    await waitFor(() => expect(screen.getAllByTestId('qr')).toHaveLength(1))
    expect(screen.queryByText(/has a passkey for/)).toBeNull()
    expect((screen.getByRole('button', { name: 'Use another device to approve' }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('drops the second code when the session expires', async () => {
    stubApi({}, () => json({ ...SESSION, expires_at: Math.floor(Date.now() / 1000) + 2 }))
    renderCard()
    fireEvent.click(await screen.findByText('Add a device'))
    await screen.findByTestId('approval-code')
    fireEvent.click(screen.getByText('Use another device to approve'))
    await screen.findByText('This session has expired. Start a new one.', {}, { timeout: 4000 })
    expect(screen.queryByTestId('qr')).toBeNull()
    expect(screen.queryByText(/has a passkey for/)).toBeNull()
  }, 8000)
})
