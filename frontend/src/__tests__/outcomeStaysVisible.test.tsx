/**
 * Outcome persistence for deploy (Provision) and teardown (Finalise & Review)
 * — the two tests older issues #408 and #428 ask for, written against current
 * code with no fix applied.
 *
 * Each test drives a real write to a failed end state, then advances fake
 * timers past every clear timer (JobStatusLine's 2s hand-off, the operation
 * line's 3s error hand-off, and the 10s the issues ask about) and reads the
 * DOM. The claim is the text an operator can read, not which state holds it.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router'
import WorkloadSetup from '../pages/MediaWorkloads/WorkloadSetup'
import HeaderSlotProbe from './testUtils/HeaderSlotProbe'
import type { CatalogEntry, MediaWorkload } from '../api/types'

const REASON_PLACEHOLDER = 'Reason (required, recorded in the audit trail)'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const ENTRY = {
  key: 'crosspoint',
  display_name: 'MXL Crosspoint',
  summary: 'Routes media flows between sources and viewers.',
  lifecycle: 'bootstrapped',
  configure_awx_job_template: 'deploy-crosspoint',
  finalise_awx_job_template: 'teardown-crosspoint',
  dependencies: [],
} as unknown as CatalogEntry

function workload(lifecycle: MediaWorkload['lifecycle']): MediaWorkload {
  return {
    slug: 'studio-a',
    name: 'studio-a',
    lifecycle,
    health: 'ok',
    instances: [
      { instance: 'crosspoint-1', function_key: 'crosspoint', requested_state: 'active', observed_state: 'running' },
    ],
    functions: [{ function_key: 'crosspoint', count: 1, running: 0, reconcile_pending: 0 }],
  } as unknown as MediaWorkload
}

interface Scenario {
  workload: MediaWorkload
  lifecycle: CatalogEntry['lifecycle']
  /** Body of the deploy/teardown POST. */
  writeResult: Record<string, unknown>
  /** What GET /api/operations/op-1 answers, when the write returns an operation. */
  op?: Record<string, unknown>
  /** What GET /api/catalog/:key/status/:id answers. */
  jobStatus?: Record<string, unknown>
}

function mockBackend(s: Scenario) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = (typeof input === 'string' ? input : (input as Request).url).toString()
      if (url.endsWith('/api/me')) {
        return json({
          subject: 'ops', display_name: 'Ops', email: 'ops@dmf.example.com', role: 'engineer',
          real_role: 'engineer', view_as_active: false, groups: [], awx_configured: true,
          authentik_configured: true,
        })
      }
      if (url.endsWith('/api/catalog')) return json({ entries: [{ ...ENTRY, lifecycle: s.lifecycle }] })
      if (url.endsWith('/api/media-workloads/grouped')) {
        return json({ configured: true, degraded: false, scope: [], workloads: [s.workload], invalid_instances: [] })
      }
      if (url.match(/\/api\/catalog\/[^/]+\/(deploy|teardown)$/)) return json(s.writeResult)
      if (url.match(/\/api\/catalog\/[^/]+\/status\/\d+$/)) return json(s.jobStatus ?? {})
      if (url.match(/\/api\/operations\/[^/]+$/) && s.op) return json(s.op)
      return json({})
    }),
  )
}

function renderSetup() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/media-workloads/studio-a/setup']}>
        <Routes>
          <Route path="/media-workloads/:slug/setup" element={<WorkloadSetup />} />
        </Routes>
        <HeaderSlotProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function stageSection(label: string): HTMLElement {
  return screen.getByRole('heading', { name: label, level: 2 }).closest('[data-step-state]') as HTMLElement
}

async function selectStep(label: string): Promise<HTMLElement> {
  const rail = await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
  fireEvent.click(await within(rail).findByRole('button', { name: label }))
  return stageSection(label)
}

async function armAndConfirm(section: HTMLElement, action: '▶ Deploy' | '⏏ Teardown', confirm: string) {
  fireEvent.click(await within(section).findByRole('button', { name: action }))
  fireEvent.change(within(section).getByPlaceholderText(REASON_PLACEHOLDER), { target: { value: 'test reason' } })
  fireEvent.click(within(section).getByRole('button', { name: confirm }))
}

/** Advances fake time in 12 one-second steps so each timer, and the poll it triggers,
 *  runs in order: JobStatusLine's 2s hand-off, the 3s operation hand-off, and
 *  past the 10s the issues name. */
async function passTwelveSeconds() {
  for (let i = 0; i < 12; i += 1) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000)
    })
  }
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('#408: a deploy that ends failed in Provision', () => {
  it('still says the deploy failed 10 seconds after the job ended', async () => {
    // shouldAdvanceTime lets Testing Library's own waits run under fake timers.
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload('provision'),
      lifecycle: 'bootstrapped',
      writeResult: { job_id: 501, status: 'launched', request_id: 'req-deploy-1' },
      jobStatus: { job_id: 501, status: 'failed', is_done: true, is_running: false },
    })
    renderSetup()
    const section = await selectStep('Provision')
    await armAndConfirm(section, '▶ Deploy', 'Confirm deploy')

    // The failure is on screen while the job line is mounted.
    expect(await within(section).findByText('Failed')).toBeTruthy()

    await passTwelveSeconds()

    // The claim: an operator who looks now can still read that the deploy
    // failed. Any text in the stage that says so counts.
    expect(
      within(stageSection('Provision')).queryByText(/fail/i),
      'the deploy outcome (failed) is no longer anywhere in the Provision stage',
    ).not.toBeNull()
  })
})

describe('#428: a teardown whose wake failed', () => {
  it('still says "AWX wake failed" 10 seconds after the operation errored', async () => {
    // shouldAdvanceTime lets Testing Library's own waits run under fake timers.
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload('operate'),
      lifecycle: 'active',
      writeResult: { operation_id: 'op-1', status: 'launched', request_id: 'req-teardown-1' },
      op: { state: 'error', error: 'AWX wake failed' },
    })
    renderSetup()
    const section = await selectStep('Finalise & Review')
    await armAndConfirm(section, '⏏ Teardown', 'Confirm teardown')
    expect(await within(section).findByText(/AWX wake failed/)).toBeTruthy()

    await passTwelveSeconds()

    expect(
      within(stageSection('Finalise & Review')).queryByText(/Teardown of.*did not complete/),
      'the wake failure is no longer shown as the last outcome',
    ).not.toBeNull()
    expect(within(stageSection('Finalise & Review')).queryByText(/AWX wake failed/)).not.toBeNull()
  })
})

describe('an operation that ends with an unknown result', () => {
  it.each([
    ['Provision', 'bootstrapped', '▶ Deploy', 'Confirm deploy'],
    ['Finalise & Review', 'active', '⏏ Teardown', 'Confirm teardown'],
  ] as const)('%s says the result could not be confirmed, not that it did not complete', async (step, lifecycle, action, confirm) => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload(step === 'Provision' ? 'provision' : 'operate'),
      lifecycle,
      writeResult: { operation_id: 'op-1', status: 'launched', request_id: 'req-1' },
      op: { state: 'run_status_unknown', error: null },
    })
    renderSetup()
    await armAndConfirm(await selectStep(step), action, confirm)
    await passTwelveSeconds()

    const section = within(stageSection(step))
    expect(section.queryByText(/The console could not confirm the result\. Check the current state before you retry\./)).not.toBeNull()
    expect(section.queryByText(/did not complete/)).toBeNull()
  })
})

describe('moving to another step and back', () => {
  it('Provision still says the deploy did not complete', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload('provision'),
      lifecycle: 'bootstrapped',
      writeResult: { job_id: 501, status: 'launched', request_id: 'req-deploy-1' },
      jobStatus: { job_id: 501, status: 'failed', is_done: true, is_running: false },
    })
    renderSetup()
    await armAndConfirm(await selectStep('Provision'), '▶ Deploy', 'Confirm deploy')
    await passTwelveSeconds()
    expect(within(stageSection('Provision')).queryByText(/Deploy of.*did not complete/)).not.toBeNull()

    await selectStep('Plan')
    await selectStep('Provision')

    expect(within(stageSection('Provision')).queryByText(/Deploy of.*did not complete/)).not.toBeNull()
  })

  it('Finalise still says the wake failed', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload('operate'),
      lifecycle: 'active',
      writeResult: { operation_id: 'op-1', status: 'launched', request_id: 'req-teardown-1' },
      op: { state: 'error', error: 'AWX wake failed' },
    })
    renderSetup()
    await armAndConfirm(await selectStep('Finalise & Review'), '⏏ Teardown', 'Confirm teardown')
    await passTwelveSeconds()
    expect(within(stageSection('Finalise & Review')).queryByText(/AWX wake failed/)).not.toBeNull()

    await selectStep('Plan')
    await selectStep('Finalise & Review')

    expect(within(stageSection('Finalise & Review')).queryByText(/Teardown of.*did not complete/)).not.toBeNull()
    expect(within(stageSection('Finalise & Review')).queryByText(/AWX wake failed/)).not.toBeNull()
  })
})

describe('a teardown that finished while inventory still says active', () => {
  it('keeps waiting for the inventory after moving to another step and back', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    mockBackend({
      workload: workload('operate'),
      lifecycle: 'active',
      writeResult: { operation_id: 'op-1', status: 'launched', request_id: 'req-teardown-1' },
      op: { state: 'run_complete', error: null },
    })
    renderSetup()
    await armAndConfirm(await selectStep('Finalise & Review'), '⏏ Teardown', 'Confirm teardown')
    await passTwelveSeconds()
    expect(within(stageSection('Finalise & Review')).queryByText(/Waiting for the inventory to confirm/)).not.toBeNull()

    await selectStep('Plan')
    await selectStep('Finalise & Review')

    const section = within(stageSection('Finalise & Review'))
    expect(section.queryByText(/Waiting for the inventory to confirm/)).not.toBeNull()
    expect(section.queryByText(/Teardown of.*completed/)).toBeNull()
  })
})
