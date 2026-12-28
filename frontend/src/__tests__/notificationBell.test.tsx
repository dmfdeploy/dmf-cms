/**
 * The shell notification bell (Constitution Art. 4 + §4 anti-pattern). It
 * must read the SAME floored, operator-language workspace-health signal as
 * "Current problems" (no info/advisory, no Watchdog), badge only firing
 * warning+ conditions, present as "Monitoring alerts" (not classified
 * conditions), link to the expert Monitoring page, and carry NO ack.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router'
import NotificationBell from '../components/NotificationBell'
import type { WorkspaceHealth } from '../api/types'

// status lets a test drive the query into an error (unreachable) branch.
function renderBell(health: WorkspaceHealth, status = 200) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = (typeof input === 'string' ? input : (input as Request).url).toString()
      if (url.endsWith('/api/workspace/health')) {
        return new Response(JSON.stringify(health), {
          status,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { 'Content-Type': 'application/json' } })
    }),
  )
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <NotificationBell />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function health(alerts: WorkspaceHealth['alerts']): WorkspaceHealth {
  return { configured: true, reachable: true, reason: '', watchdog_firing: true, alerts }
}

function alert(name: string, severity: string) {
  return {
    id: `fp-${name}`,
    name,
    state: 'firing',
    severity,
    instance: 'node-1',
    context: 'namespace=mxl',
    summary: '',
    description: '',
    runbook_url: '',
    active_at: '2026-07-05T12:00:00Z',
  }
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('NotificationBell', () => {
  it('badges the firing count from workspace-health and opens a "Monitoring alerts" panel', async () => {
    renderBell(health([alert('HostMemoryPressure', 'warning')]))
    // Badge shows the count.
    expect(await screen.findByText('1')).toBeTruthy()
    // Open the dropdown.
    screen.getByRole('button', { name: 'Monitoring alerts, 1' }).click()
    // Honest label — a monitoring affordance, not "Notifications"/classified.
    expect(await screen.findByText('Monitoring alerts')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Open Monitoring' })).toBeTruthy()
    // Operator-language condition title; raw rule name not shown.
    expect(screen.getByText('Host memory pressure')).toBeTruthy()
    expect(screen.queryByText('HostMemoryPressure')).toBeNull()
    // No ack/lifecycle machinery.
    expect(screen.queryByText(/ack/i)).toBeNull()
  })

  it('shows no badge and "All systems nominal" only when verified & reachable & quiet', async () => {
    renderBell(health([]))
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    expect(screen.queryByText('1')).toBeNull()
    btn.click()
    expect(await screen.findByText('All systems nominal')).toBeTruthy()
  })

  it('never renders a false green when monitoring is unreachable (Art. 1)', async () => {
    // 500 → react-query error → classifier "unknown".
    renderBell(health([]), 500)
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    btn.click()
    expect(await screen.findByText(/Monitoring unreachable/)).toBeTruthy()
    expect(screen.queryByText('All systems nominal')).toBeNull()
    expect(screen.queryByText('No active alerts')).toBeNull()
  })

  it('never renders a false green when the Watchdog signal is absent', async () => {
    renderBell({ configured: true, reachable: true, reason: 'watchdog-missing', watchdog_firing: false, alerts: [] })
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    btn.click()
    expect(await screen.findByText(/Cannot be verified as healthy/)).toBeTruthy()
    expect(screen.queryByText('All systems nominal')).toBeNull()
  })

  it('shows the not-configured state honestly, not nominal', async () => {
    renderBell({ configured: false, reachable: false, reason: 'prometheus-not-configured', watchdog_firing: false, alerts: [] })
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    btn.click()
    expect(await screen.findByText(/Monitoring not configured/)).toBeTruthy()
    expect(screen.queryByText('All systems nominal')).toBeNull()
  })

  // `state.stale` was already
  // correctly computed (classifyWorkspaceHealth's `stale = q.isError`,
  // unconditional) but never consulted for the 'not-configured' phase here
  // — same gap as HealthCore.tsx (see workspace.test.tsx's matching pin).
  // Hold-then-reject, not first-load.
  it('a settled failed refetch after a retained not-configured read adds a staleness notice', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/workspace/health')) {
          calls += 1
          if (calls === 1) {
            return new Response(
              JSON.stringify({
                configured: false,
                reachable: false,
                reason: 'prometheus-not-configured',
                watchdog_firing: false,
                alerts: [],
              }),
              { status: 200, headers: { 'Content-Type': 'application/json' } },
            )
          }
          return new Response('boom', { status: 500 })
        }
        return new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })
      }),
    )
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <NotificationBell />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    // First (successful, not-configured) read settles. Fake timers active,
    // so settle() + getBy*, never findBy* (findBy* waits on real timers).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    const btn = screen.getByRole('button', { name: 'Monitoring alerts' })
    act(() => {
      btn.click()
    })
    expect(screen.getByText('Monitoring not configured')).toBeTruthy()

    // Advance past useWorkspaceHealth's 30s refetchInterval so the
    // background refetch fires and rejects, while the retained (not-
    // configured) data stays in place.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })

    // Summary line and dropdown body both now acknowledge the failed read.
    expect(screen.getByText(/Monitoring not configured — unconfirmed just now/)).toBeTruthy()
    expect(screen.getByText(/could not be confirmed just now/)).toBeTruthy()
  })

  it('retained alerts read last-known in the summary and the panel after a failed refetch', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        calls += 1
        return calls === 1
          ? new Response(JSON.stringify(health([alert('HostMemoryPressure', 'warning')])), { status: 200 })
          : new Response('boom', { status: 500 })
      }),
    )
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <NotificationBell />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })
    act(() => {
      screen.getByRole('button', { name: 'Monitoring alerts, 1' }).click()
    })

    expect(screen.getByText('1 firing — last-known')).toBeTruthy()
    expect(screen.getByText('Alerts could not be refreshed, so this list may be out of date.')).toBeTruthy()
  })

  it('exposes disclosure state and links the trigger to its panel', async () => {
    renderBell(health([]))
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    expect(btn.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(btn)
    expect(btn.getAttribute('aria-expanded')).toBe('true')
    const panel = document.getElementById(btn.getAttribute('aria-controls') as string)
    expect(panel).not.toBeNull()
    expect(panel?.textContent).toContain('Monitoring alerts')
  })

  it('closes on Escape and returns focus to the trigger', async () => {
    renderBell(health([]))
    const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
    fireEvent.click(btn)
    const link = await screen.findByRole('link', { name: 'Open Monitoring' })
    link.focus()
    fireEvent.keyDown(document.activeElement ?? document, { key: 'Escape' })
    expect(screen.queryByRole('link', { name: 'Open Monitoring' })).toBeNull()
    expect(btn.getAttribute('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(btn)
  })

  it('ignores Escape pressed outside the bell and leaves focus alone', async () => {
    renderBell(health([]))
    const outside = document.createElement('input')
    document.body.appendChild(outside)
    try {
      const btn = await screen.findByRole('button', { name: 'Monitoring alerts' })
      fireEvent.click(btn)
      await screen.findByRole('link', { name: 'Open Monitoring' })
      outside.focus()
      fireEvent.keyDown(outside, { key: 'Escape' })
      expect(btn.getAttribute('aria-expanded')).toBe('true')
      expect(screen.queryByRole('link', { name: 'Open Monitoring' })).not.toBeNull()
      expect(document.activeElement).toBe(outside)
    } finally {
      outside.remove()
    }
  })
})
