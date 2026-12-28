/**
 * Actions that used to fail without a word now leave one line: invite,
 * delete permanently, view as, reset the view, and copy the enrollment link.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router'
import { axe } from 'vitest-axe'
import ActionOutcome from '../components/ActionOutcome'
import Admin from '../pages/Admin'
import Settings from '../pages/Settings'
import Topbar from '../components/Topbar'
import WorkloadSetup from '../pages/MediaWorkloads/WorkloadSetup'
import HeaderSlotProbe from './testUtils/HeaderSlotProbe'
import { useAuthStore } from '../store/auth'
import { REQUEST_FORBIDDEN_TEXT, REQUEST_NETWORK_TEXT } from '../lib/requestFailureText'
import type { MediaWorkload, UserIdentity } from '../api/types'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function identity(overrides: Partial<UserIdentity> = {}): UserIdentity {
  return {
    subject: 'ops', display_name: 'Ops', email: 'ops@dmf.example.com', role: 'admin', real_role: 'admin',
    view_as_active: false, groups: [], awx_configured: true, authentik_configured: true, ...overrides,
  }
}

const forbidden = () => json({ error: 'forbidden' }, 403)
const networkDown = () => { throw new TypeError('Failed to fetch') }

function wrap(ui: React.ReactNode, entries = ['/']) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={entries}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  )
}

// The outcome stays through a later render, until Dismiss is pressed.
async function expectStaysUntilDismissed(line: string | RegExp) {
  const status = () => screen.getAllByRole('status').find((el) => within(el).queryByRole('button', { name: 'Dismiss message' }))!
  expect(status().textContent).toMatch(line)
  await act(async () => { await new Promise((r) => setTimeout(r, 50)) })
  expect(status().textContent).toMatch(line)
  fireEvent.click(screen.getByRole('button', { name: 'Dismiss message' }))
  expect(screen.queryByRole('button', { name: 'Dismiss message' })).toBeNull()
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  useAuthStore.getState().setUser(null as unknown as UserIdentity)
})

describe('ActionOutcome', () => {
  it('has no axe violations', async () => {
    const { container } = render(<ActionOutcome outcome={{ label: 'Reset', text: 'Failed.' }} onDismiss={() => {}} />)
    expect((await axe(container, { rules: { 'color-contrast': { enabled: false } } })).violations).toEqual([])
  })
})

describe('a rejected action leaves a line', () => {
  it('invite', async () => {
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(typeof input === 'string' ? input : (input as Request).url)
      if (url.endsWith('/api/admin/invitations') && init?.method === 'POST') return forbidden()
      if (url.endsWith('/api/admin/users')) return json({ users: [] })
      if (url.endsWith('/api/admin/groups')) return json({ groups: [] })
      return json({})
    }))
    wrap(<Admin />)
    fireEvent.click(await screen.findByRole('button', { name: '+ Invite new user' }))
    await screen.findByText(`Invite new user: ${REQUEST_FORBIDDEN_TEXT}`)
    await expectStaysUntilDismissed(REQUEST_FORBIDDEN_TEXT)
  })

  it('view as and reset', async () => {
    useAuthStore.getState().setUser(identity())
    vi.stubGlobal('fetch', vi.fn(async () => forbidden()))
    wrap(<Topbar />)
    fireEvent.click(screen.getByRole('button', { name: /account menu/ }))
    fireEvent.click(screen.getByRole('button', { name: 'operator' }))
    const line = await screen.findByText(`View as operator: ${REQUEST_FORBIDDEN_TEXT}`)
    // The line sits below the header, not inside it.
    expect(line.closest('header')).toBeNull()
    // The menu closed; the line is still there.
    expect(screen.queryByRole('button', { name: 'operator' })).toBeNull()
    await expectStaysUntilDismissed(REQUEST_FORBIDDEN_TEXT)

    act(() => { useAuthStore.getState().setUser(identity({ role: 'operator', view_as_active: true })) })
    fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
    await screen.findByText(`Reset: ${REQUEST_FORBIDDEN_TEXT}`)
    await expectStaysUntilDismissed(REQUEST_FORBIDDEN_TEXT)
  })

  it('copy link', async () => {
    const writeText = vi.fn().mockRejectedValueOnce(new Error('denied')).mockResolvedValueOnce(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(typeof input === 'string' ? input : (input as Request).url)
      if (url.endsWith('/api/me')) return json(identity())
      if (url.endsWith('/api/admin/invitations') && init?.method === 'POST') {
        return json({ enrollment_url: 'https://auth.example.com/enroll?t=1', expires: '2026-12-01T00:00:00Z' })
      }
      return json({})
    }))
    wrap(<Settings />)
    fireEvent.click(await screen.findByRole('button', { name: 'Create new device invitation' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Copy' }))
    await screen.findByText('Could not copy the link. Select and copy it from the field.')
    expect((screen.getByRole('textbox', { name: 'Enrollment link' }) as HTMLInputElement).value).toBe(
      'https://auth.example.com/enroll?t=1',
    )
    await expectStaysUntilDismissed(/Could not copy the link/)
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    await screen.findByText('Link copied.')
  })

  it('delete permanently', async () => {
    const wl: MediaWorkload = {
      slug: 'studio-a', name: 'studio-a', lifecycle: 'provision', health: 'ok',
      instances: [{
        instance: 'studio-a-1', netbox_id: 1, function_key: 'crosspoint', requested_state: 'bootstrapped',
        observed_state: 'unknown', reconcile_pending: false,
        placement: { node: 'node-1', ports: [], protocol: null }, workload_assignment: 'ok',
      }],
      functions: [{ function_key: 'crosspoint', count: 1, running: 0, reconcile_pending: 0 }],
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(typeof input === 'string' ? input : (input as Request).url)
      if (url.endsWith('/api/me')) return json(identity({ role: 'operator', real_role: 'operator' }))
      if (url.endsWith('/api/catalog')) return json({ entries: [] })
      if (url.endsWith('/api/media-workloads/grouped')) {
        return json({ configured: true, degraded: false, scope: [], workloads: [wl], invalid_instances: [] })
      }
      if (url.endsWith('/api/media-workloads/studio-a/purge') && init?.method === 'POST') return networkDown()
      return json({})
    }))
    wrap(
      <><Routes><Route path="/media-workloads/:slug/setup" element={<WorkloadSetup />} /></Routes><HeaderSlotProbe /></>,
      ['/media-workloads/studio-a/setup'],
    )
    const rail = await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
    fireEvent.click(await waitFor(() => within(rail).getByRole('button', { name: 'Finalise & Review' })))
    const finalise = screen.getByRole('heading', { name: 'Finalise & Review', level: 2 }).closest('[data-step-state]') as HTMLElement
    fireEvent.click(await within(finalise).findByRole('button', { name: 'Delete permanently' }))
    fireEvent.change(within(finalise).getByPlaceholderText(/Reason \(required/), { target: { value: 'go' } })
    fireEvent.change(within(finalise).getByPlaceholderText('studio-a'), { target: { value: 'studio-a' } })
    fireEvent.click(within(finalise).getByRole('button', { name: 'Delete permanently' }))
    await within(finalise).findByText(REQUEST_NETWORK_TEXT)
    // Cancelling the form removes its own error; the line takes over and stays.
    fireEvent.click(within(finalise).getByRole('button', { name: 'Cancel' }))
    await within(finalise).findByText(`Delete permanently: ${REQUEST_NETWORK_TEXT}`)
    await expectStaysUntilDismissed(REQUEST_NETWORK_TEXT)
  })
})
