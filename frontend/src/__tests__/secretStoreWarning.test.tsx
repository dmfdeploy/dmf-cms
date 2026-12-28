import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
vi.mock('qrcode.react', () => ({
  QRCodeSVG: ({ value }: { value: string }) => <svg data-testid="qr" data-value={value} />,
}))
import HealthCore from '../pages/Workspace/HealthCore'
import type { WorkspaceAlert } from '../api/types'

function alert(name: string): WorkspaceAlert {
  return {
    id: name, name, state: 'firing', severity: 'warning', instance: '', context: '',
    summary: 'raw summary', description: '', runbook_url: '', active_at: '',
  }
}

const USER = {
  subject: 'ops', display_name: 'Ops', email: 'ops@dmf.example.com', role: 'admin',
  real_role: 'admin', view_as_active: false, groups: [], awx_configured: true,
  authentik_configured: true, approval_enabled: true,
}
const TRUST = { approval_page_name: 'dmf-ab12.local' }
const SESSION = { session: 'SESSIONID123', code: '4F7K2QAB', expires_at: 4102444800 }

function reply(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderCore(name: string, user: object = USER, start: () => Response = () => reply(SESSION)) {
  const health = { configured: true, reachable: true, reason: '', watchdog_firing: true, alerts: [alert(name)] }
  const state = { health, gate: null as Promise<void> | null, healthReads: 0 }
  const posts: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (url.includes('/api/me')) return reply(user)
    if (url.includes('/api/platform-trust')) return reply(TRUST)
    if (url.includes('/api/approval/sessions')) {
      posts.push(String(init?.body))
      return start()
    }
    state.healthReads += 1
    if (state.gate) await state.gate
    return reply(state.health)
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter><HealthCore /></MemoryRouter>
    </QueryClientProvider>,
  )
  return Object.assign(posts, { state })
}

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

describe('secret store alerts', () => {
  it('shows the sealed line as a warning, with the detail behind the info symbol', async () => {
    renderCore('SecretStoreSealed')
    expect(await screen.findByText('The secret store is locked.')).toBeTruthy()
    expect(screen.getByText('warning')).toBeTruthy()
    expect(screen.queryByText('raw summary')).toBeNull()
    fireEvent.click(screen.getByText('About this problem'))
    expect(screen.getByText(/After a restart the secret store stays locked\. Running services keep working\. Upgrades, playbook reruns and password changes wait until it is unlocked\./)).toBeTruthy()
  })

  it('starts an unlock from the sealed row and shows the link and code', async () => {
    // Catches a button that sends another entry, or a link to another page screen.
    const posts = renderCore('SecretStoreSealed')
    fireEvent.click(await screen.findByRole('button', { name: 'Unlock with passkey' }))
    expect(await screen.findByTestId('approval-code')).toHaveProperty('textContent', SESSION.code)
    expect(posts.map((body) => JSON.parse(body))).toEqual([{ entry: 'unseal' }])
    expect(screen.getByTestId('qr').getAttribute('data-value')).toBe('https://dmf-ab12.local/#SESSIONID123.unseal')
  })

  it('clears the warning after the unlock without a reload', async () => {
    // Catches a card that starts the session and never asks again whether the store opened.
    const posts = renderCore('SecretStoreSealed')
    fireEvent.click(await screen.findByRole('button', { name: 'Unlock with passkey' }))
    await screen.findByTestId('approval-code')
    expect(posts).toHaveLength(1)
    posts.state.health = { ...posts.state.health, alerts: [] }
    expect(screen.getByText('The secret store is locked.')).toBeTruthy()
    await waitFor(() => expect(screen.queryByText('The secret store is locked.')).toBeNull(), { timeout: 7000 })
  }, 10000)

  it('lets a slow health reply finish instead of cancelling it at the next poll', async () => {
    // Catches a poll that discards the reply still on its way and starts another, so the
    // warning stays up for as long as the reply takes more than one interval.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    try {
      const posts = renderCore('SecretStoreSealed')
      fireEvent.click(await screen.findByRole('button', { name: 'Unlock with passkey' }))
      await screen.findByTestId('approval-code')
      let release = () => {}
      posts.state.gate = new Promise<void>((resolve) => { release = resolve })
      posts.state.health = { ...posts.state.health, alerts: [] }
      const before = posts.state.healthReads
      await vi.advanceTimersByTimeAsync(5000)
      expect(posts.state.healthReads).toBe(before + 1)
      await vi.advanceTimersByTimeAsync(5000)
      expect(posts.state.healthReads).toBe(before + 1)
      release()
      await waitFor(() => expect(screen.queryByText('The secret store is locked.')).toBeNull())
    } finally {
      vi.useRealTimers()
    }
  })

  it.each([
    ['the role is below admin', { ...USER, role: 'operator' }],
    ['the value is off', { ...USER, approval_enabled: false }],
  ])('offers no unlock when %s', async (_name, user) => {
    renderCore('SecretStoreSealed', user)
    await screen.findByText('The secret store is locked.')
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByRole('button', { name: /unlock/i })).toBeNull()
  })

  it('shows the service message when the start is refused', async () => {
    renderCore('SecretStoreSealed', USER, () => reply({ error: 'The approval service refused the console. Nothing was started.' }, 502))
    fireEvent.click(await screen.findByRole('button', { name: 'Unlock with passkey' }))
    expect((await screen.findByRole('alert')).textContent).toMatch(/refused the console/)
    expect(screen.queryByTestId('approval-code')).toBeNull()
  })

  it('shows the unreachable alert in plain words without unlock wording', async () => {
    renderCore('SecretStoreUnreachable')
    expect(await screen.findByText('The secret store does not answer.')).toBeTruthy()
    expect(screen.queryByText(/unlock/i)).toBeNull()
  })
})
