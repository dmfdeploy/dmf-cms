/**
 * Finalise & Review for a facility that an earlier operation blocks
 * (dmfdeploy/dmfdeploy#311, R74 case rows F1 to F10): the teardown 409
 * `facility-busy` body shows as sent, an administrator can acknowledge a
 * dirty blocker, and a tracked teardown that an administrator acknowledged
 * reads as acknowledged, not as a failed teardown.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router'
import WorkloadSetup from '../pages/MediaWorkloads/WorkloadSetup'
import HeaderSlotProbe from './testUtils/HeaderSlotProbe'
import type { CatalogEntry, MediaWorkload, MediaWorkloadsGroupedResponse, UserIdentity } from '../api/types'

const MESSAGE_DIRTY = 'An earlier operation that was not confirmed clean blocks this action.'
const DETAIL_DIRTY =
  'An administrator can acknowledge it. The console also forgets the operation when it restarts, ' +
  'or at its first check more than an hour after the operation last changed.'
const MESSAGE_RUNNING =
  'Another operation is still in progress on this facility, so this action did not start. Retry after it finishes.'
const MESSAGE_HIDDEN = 'Another operation blocks this facility, so this action did not start.'
const GENERIC_CONFLICT = 'The current state does not allow that, so nothing was changed. Refresh, then retry.'

const T6 =
  "Lifts this operation's block when it succeeds, and tries to write your reason to the activity log. " +
  'The console does not check that the facility is clean, so tear down before you deploy again.'
const T8 =
  'Checking whether this operation can be acknowledged. If the automation service has to start first, ' +
  'this can take many minutes.'
const T9 = 'This operation no longer blocks the facility.'
const T10 =
  'The automation job for this operation has not finished, so the operation was not acknowledged. ' +
  'Retry after it finishes.'
const T11 =
  'The automation job could not be checked, so the operation was not acknowledged. ' +
  'Check the automation service, then retry.'
const T12 = 'The operation changed during the check, so the console did not acknowledge it. Refresh, then retry.'
const T12B =
  'This operation is not in a state you can acknowledge, so nothing was changed. Refresh to see the current state.'
const T14 =
  'An administrator acknowledged this operation. The console did not check whether the facility was clean.'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function identity(role: UserIdentity['role'], realRole: UserIdentity['real_role'] = role): UserIdentity {
  return {
    subject: 'ops',
    display_name: 'Ops',
    email: 'ops@dmf.example.com',
    role,
    real_role: realRole,
    view_as_active: role !== realRole,
    groups: [],
    awx_configured: true,
    authentik_configured: true,
  }
}

function catalogEntry(key = 'crosspoint'): CatalogEntry {
  return {
    key,
    display_name: 'MXL Crosspoint',
    summary: '',
    ebu_layer: null,
    ebu_vertical: null,
    ebu_media_function_type: null,
    ebu_lifecycle_owner: null,
    lifecycle: 'active',
    provision_image: null,
    provision_netbox_service: null,
    configure_awx_job_template: 'deploy-crosspoint',
    finalise_awx_job_template: 'teardown-crosspoint',
    dependencies: [],
    ingress_url: null,
  }
}

function workload(second = false): MediaWorkload {
  return {
    slug: 'studio-a',
    name: 'studio-a',
    lifecycle: 'operate',
    health: 'ok',
    instances: [],
    functions: [
      { function_key: 'crosspoint', count: 1, running: 1, reconcile_pending: 0 },
      ...(second ? [{ function_key: 'other', count: 1, running: 1, reconcile_pending: 0 }] : []),
    ],
  }
}

const BLOCKER = {
  operation_id: 'op-blocker',
  action: 'deploy',
  target: 'crosspoint',
  state: 'rollback_incomplete',
  job_id: 77,
  error: null,
  created_at: 't0',
  updated_at: 't1',
}

function busyBody(overrides: Record<string, unknown> = {}) {
  return {
    error: 'facility-busy',
    advisory: true,
    request_id: 'req-busy',
    blocking_operation: BLOCKER,
    message: MESSAGE_DIRTY,
    message_detail: DETAIL_DIRTY,
    ...overrides,
  }
}

interface Options {
  role?: UserIdentity['role']
  realRole?: UserIdentity['real_role']
  teardown?: (key: string) => Response | Promise<Response>
  second?: boolean
  acknowledge?: () => Response | Promise<Response>
  operation?: Record<string, unknown>
}

interface Seen {
  paths: string[]
  acknowledgeBodies: unknown[]
}

function stubServer(opts: Options = {}): Seen {
  const seen: Seen = { paths: [], acknowledgeBodies: [] }
  const grouped: MediaWorkloadsGroupedResponse = {
    configured: true, degraded: false, scope: [], invalid_instances: [], workloads: [workload(opts.second)],
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = (typeof input === 'string' ? input : (input as Request).url).toString()
      seen.paths.push(url)
      if (url.endsWith('/api/me')) return json(identity(opts.role ?? 'admin', opts.realRole))
      if (url.endsWith('/api/catalog')) return json({ entries: opts.second ? [catalogEntry(), catalogEntry('other')] : [catalogEntry()] })
      if (url.endsWith('/api/media-workloads/grouped')) return json(grouped)
      const teardownKey = /\/api\/catalog\/([^/]+)\/teardown$/.exec(url)?.[1]
      if (teardownKey) {
        return (opts.teardown ?? (() => json(busyBody(), 409)))(teardownKey)
      }
      if (url.endsWith('/api/operations/op-blocker/acknowledge')) {
        seen.acknowledgeBodies.push(JSON.parse(String(init?.body ?? '{}')))
        return (opts.acknowledge ?? (() => json({ ...BLOCKER, state: 'run_failed', request_id: 'req-ack' })))()
      }
      if (url.endsWith('/api/operations/op-tracked')) return json(opts.operation ?? {})
      return json({})
    }),
  )
  return seen
}

let mountedClient: QueryClient

function mount() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } })
  mountedClient = queryClient
  return render(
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

function finaliseSection(): HTMLElement {
  return screen.getByRole('heading', { name: 'Finalise & Review', level: 2 }).closest('[data-step-state]') as HTMLElement
}

async function refuseTeardown(): Promise<HTMLElement> {
  mount()
  await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
  const finalise = finaliseSection()
  fireEvent.click((await within(finalise).findAllByRole('button', { name: /Teardown/ }))[0])
  fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'go' } })
  fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
  return finalise
}

async function refuseWith(body: Record<string, unknown>, role: UserIdentity['role'] = 'admin', realRole?: UserIdentity['real_role']) {
  stubServer({ role, realRole, teardown: () => json(body, 409) })
  const finalise = await refuseTeardown()
  await within(finalise).findByText(/blocks this action|Another operation|nothing was changed/)
  return finalise
}

const ACK_BUTTON = { name: 'Acknowledge operation' }

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Finalise & Review: a teardown that an earlier operation blocks', () => {
  it('F1: shows the sent sentences and the blocking operation, not the generic conflict text', async () => {
    const finalise = await refuseWith(busyBody())
    expect(within(finalise).getByText(MESSAGE_DIRTY)).toBeTruthy()
    const detail = within(finalise).getByText(DETAIL_DIRTY)
    expect(detail.className).toContain('text-muted')
    expect(within(finalise).getByText('Blocking operation')).toBeTruthy()
    for (const text of ['Action', 'Target', 'State', 'Operation ID', 'deploy', 'crosspoint', 'Rollback incomplete', 'op-blocker']) {
      expect(within(finalise).getAllByText(text, { exact: false }).length).toBeGreaterThan(0)
    }
    expect(within(finalise).queryByText(GENERIC_CONFLICT)).toBeNull()
  })

  it('F2: an administrator sees the acknowledge panel for a dirty blocker', async () => {
    const finalise = await refuseWith(busyBody())
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
    expect(within(finalise).getByRole('button', { name: 'Acknowledge' })).toBeTruthy()
    const ackPanel = within(finalise).getByText(T6).parentElement as HTMLElement
    expect(within(ackPanel).getByPlaceholderText('Reason (required, for the activity log)')).toBeTruthy()
  })

  it('F3: an engineer, or an administrator viewing as engineer, gets no panel (control: F2 fixture as admin)', async () => {
    let finalise = await refuseWith(busyBody(), 'admin')
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
    cleanup()
    finalise = await refuseWith(busyBody(), 'engineer')
    expect(within(finalise).getByText(MESSAGE_DIRTY)).toBeTruthy()
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
    cleanup()
    finalise = await refuseWith(busyBody(), 'engineer', 'admin')
    expect(within(finalise).getByText(MESSAGE_DIRTY)).toBeTruthy()
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
  })

  it('F4: a successful acknowledge closes the panel, clears the failure and arms teardown again', async () => {
    const seen = stubServer()
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'checked by hand' } })
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findByText(T9)
    expect(seen.acknowledgeBodies).toEqual([{ reason: 'checked by hand' }])
    expect(within(finalise).queryByText(T6)).toBeNull()
    expect(within(finalise).queryByText(MESSAGE_DIRTY)).toBeNull()
    expect(within(finalise).getAllByRole('button', { name: /Teardown/ }).length).toBeGreaterThan(0)
  })

  const refusals: [string, number, string][] = [
    ['job-running', 409, T10],
    ['job-unreadable', 409, T11],
    ['state-changed', 409, T12],
    ['not-dirty', 409, T12B],
    ['not-found', 404, 'The console could not find that item, so nothing was changed. Refresh to see the current state.'],
    ['forbidden', 403, "You don't have access to do that, so nothing was changed."],
  ]
  it.each(refusals)('F5: the refusal %s keeps the panel open with its text', async (token, status, text) => {
    stubServer({ acknowledge: () => json({ error: token, request_id: 'r' }, status) })
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'why' } })
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findByText(text)
    expect(within(finalise).getByText(T6)).toBeTruthy()
  })

  it('F6: a live blocker shows the in-flight sentence and no panel (control: F2 fixture)', async () => {
    let finalise = await refuseWith(busyBody())
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
    cleanup()
    finalise = await refuseWith(
      busyBody({
        message: MESSAGE_RUNNING,
        message_detail: undefined,
        blocking_operation: { ...BLOCKER, state: 'running' },
      }),
    )
    expect(within(finalise).getByText(MESSAGE_RUNNING)).toBeTruthy()
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
  })

  it('F7: no blocking_operation shows the sentence and no panel (control: F2 fixture)', async () => {
    let finalise = await refuseWith(busyBody())
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
    cleanup()
    finalise = await refuseWith(
      busyBody({ message: MESSAGE_HIDDEN, message_detail: undefined, blocking_operation: undefined }),
    )
    expect(within(finalise).getByText(MESSAGE_HIDDEN)).toBeTruthy()
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
  })

  it('F11: a retried teardown that names a running blocker closes the open panel (control: dirty blocker)', async () => {
    const replies = [busyBody(), busyBody({
      message: MESSAGE_RUNNING,
      message_detail: undefined,
      blocking_operation: { ...BLOCKER, state: 'running' },
    })]
    stubServer({ teardown: () => json(replies.shift() ?? replies[0], 409) })
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
    fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
    await within(finalise).findByText(MESSAGE_RUNNING)
    expect(within(finalise).queryByText(T6)).toBeNull()
  })

  it('F12: a role that changes to engineer closes the open panel (control: admin)', async () => {
    const opts: Options = { role: 'admin' }
    stubServer(opts)
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
    opts.role = 'engineer'
    opts.realRole = 'admin'
    await mountedClient.invalidateQueries({ queryKey: ['user'] })
    await waitFor(() => expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull())
    expect(within(finalise).queryByText(T6)).toBeNull()
  })

  it('F13: the same dirty blocker named again after a running one shows the button, not the dialog', async () => {
    const replies = [busyBody(), busyBody({
      message: MESSAGE_RUNNING,
      message_detail: undefined,
      blocking_operation: { ...BLOCKER, state: 'running' },
    }), busyBody()]
    stubServer({ teardown: () => json(replies.shift() ?? busyBody(), 409) })
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
    fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
    await within(finalise).findByText(MESSAGE_RUNNING)
    expect(within(finalise).queryByText(T6)).toBeNull()
    fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
    await within(finalise).findByText(MESSAGE_DIRTY)
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
    expect(within(finalise).queryByText(T6)).toBeNull()
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
  })

  it('F14: a role that goes administrator, engineer, administrator shows the button, not the dialog', async () => {
    const opts: Options = { role: 'admin' }
    stubServer(opts)
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
    opts.role = 'engineer'
    opts.realRole = 'admin'
    await mountedClient.invalidateQueries({ queryKey: ['user'] })
    await waitFor(() => expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull())
    opts.role = 'admin'
    await mountedClient.invalidateQueries({ queryKey: ['user'] })
    await waitFor(() => expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy())
    expect(within(finalise).queryByText(T6)).toBeNull()
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
  })

  it('F15: cancelling the teardown confirmation, then arming it again, shows the button, not the dialog', async () => {
    stubServer()
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy() // control: the dialog is open
    const cancels = within(finalise).getAllByRole('button', { name: 'Cancel' })
    fireEvent.click(cancels[cancels.length - 1]) // the teardown confirmation's own Cancel
    expect(within(finalise).queryByText(T6)).toBeNull()
    fireEvent.click(within(finalise).getAllByRole('button', { name: /Teardown/ })[0])
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
    expect(within(finalise).queryByText(T6)).toBeNull()
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy()
  })

  it('F15 control: cancelling the acknowledge dialog itself, then clicking the button, opens it once', async () => {
    stubServer()
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    const cancels = within(finalise).getAllByRole('button', { name: 'Cancel' })
    fireEvent.click(cancels[0]) // the acknowledge dialog's Cancel
    expect(within(finalise).queryByText(T6)).toBeNull()
    expect(within(finalise).getByRole('button', ACK_BUTTON)).toBeTruthy()
  })

  it('F15 control: after a successful acknowledge, arming teardown again shows no dialog', async () => {
    stubServer()
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'checked' } })
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findByText(T9)
    fireEvent.click(within(finalise).getAllByRole('button', { name: /Teardown/ })[0])
    expect(within(finalise).queryByText(T6)).toBeNull()
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
  })

  it('F16: while a retried teardown is pending, no acknowledge button and no dialog (control: the first refusal)', async () => {
    const replies = [() => json(busyBody(), 409), () => new Promise<Response>(() => {})]
    const seen = stubServer({ teardown: () => (replies.shift() ?? replies[0])() })
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON) // control: the first refusal offers it
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    expect(within(finalise).getByText(T6)).toBeTruthy() // the dialog is open before the retry
    fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
    await within(finalise).findByText(/Tearing down…/)
    expect(seen.paths.filter((p) => /\/teardown$/.test(p))).toHaveLength(2)
    expect(within(finalise).queryByRole('button', ACK_BUTTON)).toBeNull()
    expect(within(finalise).queryByText(T6)).toBeNull()
  })

  it('F10: a slow acknowledge shows the waiting text until the answer', async () => {
    let release: (r: Response) => void = () => {}
    stubServer({ acknowledge: () => new Promise<Response>((resolve) => { release = resolve }) })
    const finalise = await refuseTeardown()
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'why' } })
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findAllByText(T8)
    release(json({ ...BLOCKER, state: 'run_failed', request_id: 'r' }))
    await within(finalise).findByText(T9)
    expect(within(finalise).queryAllByText(T8)).toHaveLength(0)
  })
})

describe('Finalise & Review: the teardown and acknowledge requests do not overlap', () => {
  const teardownCalls = (seen: Seen) => seen.paths.filter((p) => /\/api\/catalog\/[^/]+\/teardown$/.test(p)).length
  const TEARDOWN_CONFIRM = { name: /Confirm teardown|Tearing down|Checking whether/ }

  async function openAcknowledge(seen: Seen, finalise: HTMLElement) {
    await within(finalise).findByRole('button', ACK_BUTTON)
    fireEvent.click(within(finalise).getByRole('button', ACK_BUTTON))
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'why' } })
    expect(teardownCalls(seen)).toBe(1)
  }

  it('G1: while an acknowledge request is pending, the teardown confirmation cannot be confirmed', async () => {
    let release: (r: Response) => void = () => {}
    const seen = stubServer({ acknowledge: () => new Promise<Response>((resolve) => { release = resolve }) })
    const finalise = await refuseTeardown()
    await openAcknowledge(seen, finalise)
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findAllByText(T8)
    const confirms = within(finalise).getAllByRole('button', TEARDOWN_CONFIRM) as HTMLButtonElement[]
    expect(within(finalise).queryByRole('button', { name: /Tearing down/ })).toBeNull()
    expect(confirms.every((c) => c.disabled && c.textContent === T8)).toBe(true)
    confirms.forEach((c) => fireEvent.click(c))
    expect(teardownCalls(seen)).toBe(1)
    release(json({ ...BLOCKER, state: 'run_failed', request_id: 'r' }))
    await within(finalise).findByText(T9)
  })

  it('G3: while one entry acknowledges, another entry cannot start a teardown', async () => {
    let release: (r: Response) => void = () => {}
    const seen = stubServer({
      second: true,
      teardown: (key) => (key === 'crosspoint' ? json(busyBody(), 409) : new Promise<Response>(() => {})),
      acknowledge: () => new Promise<Response>((resolve) => { release = resolve }),
    })
    const finalise = await refuseTeardown()
    await openAcknowledge(seen, finalise)
    fireEvent.click(within(finalise).getByRole('button', { name: 'Acknowledge' }))
    await within(finalise).findAllByText(T8)
    const teardowns = within(finalise).getAllByRole('button', { name: /Teardown/ })
    fireEvent.click(teardowns[teardowns.length - 1])
    const boxes = within(finalise).getAllByRole('textbox')
    fireEvent.change(boxes[boxes.length - 1], { target: { value: 'go' } })
    const confirms = within(finalise).getAllByRole('button', TEARDOWN_CONFIRM) as HTMLButtonElement[]
    expect(confirms.length).toBeGreaterThan(1)
    expect(confirms.every((c) => c.disabled && c.textContent === T8)).toBe(true)
    confirms.forEach((c) => fireEvent.click(c))
    expect(teardownCalls(seen)).toBe(1)
    release(json({ ...BLOCKER, state: 'run_failed', request_id: 'r' }))
    await within(finalise).findByText(T9)
  })
})

describe('Finalise & Review: a tracked teardown that an administrator acknowledged', () => {
  const tracked = (error: string) => ({
    operation_id: 'op-tracked', action: 'teardown', target: 'crosspoint', state: 'run_failed',
    job_id: 9001, error, created_at: 't0', updated_at: 't1',
  })

  async function track(error: string) {
    const seen = stubServer({
      teardown: () => json({ ...tracked(error), state: 'waking', job_id: null, request_id: 'r' }, 202),
      operation: tracked(error),
    })
    mount()
    await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
    const finalise = finaliseSection()
    fireEvent.click((await within(finalise).findAllByRole('button', { name: /Teardown/ }))[0])
    fireEvent.change(within(finalise).getAllByRole('textbox')[0], { target: { value: 'go' } })
    fireEvent.click(within(finalise).getByRole('button', { name: /Confirm teardown/ }))
    return { seen, finalise }
  }

  // The operation poll ticks every 3 s.
  it('F9: shows the acknowledged text, not the failure, and reads no job', async () => {
    const { seen, finalise } = await track('job failed; detail=operator-acknowledged')
    await within(finalise).findByText(T14, {}, { timeout: 6000 })
    expect(within(finalise).queryByText(/did not complete/)).toBeNull()
    await new Promise((resolve) => setTimeout(resolve, 300))
    expect(seen.paths.some((p) => p.includes('/api/catalog/crosspoint/status/'))).toBe(false)
  }, 15_000)

  it('F9 control: an ordinary failed teardown still shows the failure text', async () => {
    const { finalise } = await track('job failed')
    await within(finalise).findByText(/did not complete — job failed/, {}, { timeout: 6000 })
    expect(within(finalise).queryByText(T14)).toBeNull()
  }, 15_000)
})
