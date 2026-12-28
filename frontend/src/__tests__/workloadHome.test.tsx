/**
 * WorkloadHome — the bare workload URL, and the workload's home
 * (dmfdeploy#414, superseding the retired Operate route this file used to
 * cover at umbrella #285's `/operate`).
 *
 * What this file has to prove, beyond "it renders": the live view and the
 * requested/observed pair survive BOTH relocations intact (off WorkloadSetup
 * originally, then off the retired /operate route onto the bare slug — same
 * tile, same badges, same titles throughout: Art. 1's provenance distinction
 * is not allowed to blur in either move); Active Source is genuinely
 * conditional per instance, never an empty box for a producer with no
 * topology; the "Request a configuration change" affordance is a real
 * navigation, never a mutation wearing a link's clothes; its copy never
 * drifts into wording that reads as this page controlling the flow live; and
 * — new with dmfdeploy#414 — the cold-entry states a trusted-but-not-yet-
 * operating read produces, and the legacy hash sweep that keeps a
 * pre-inversion `/:slug#<step>` bookmark landing on the right place.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import WorkloadHome from '../pages/MediaWorkloads/WorkloadHome'
import HeaderSlotProbe from './testUtils/HeaderSlotProbe'
import { REQUESTED_TITLE, OBSERVED_TITLE } from '../pages/MediaWorkloads/stateBadges'
import type { CatalogEntry, MediaWorkload, MediaWorkloadInstance, UserIdentity } from '../api/types'

// ---- fixtures (same shapes as workloadSetup.test.tsx) -----------------

function catalogEntry(overrides: Partial<CatalogEntry> = {}): CatalogEntry {
  return {
    key: 'crosspoint',
    display_name: 'MXL Crosspoint',
    summary: 'Routes media flows between sources and viewers.',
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
    provision_demand: null,
    ...overrides,
  }
}

function instance(overrides: Partial<MediaWorkloadInstance> = {}): MediaWorkloadInstance & {
  workload_assignment: string
} {
  return {
    instance: 'crosspoint-1',
    netbox_id: 1,
    function_key: 'crosspoint',
    live_view: false,
    requested_state: 'active',
    observed_state: 'running',
    reconcile_pending: false,
    placement: { node: 'node-1', ports: [], protocol: null },
    workload_assignment: 'ok',
    ...overrides,
  }
}

function workload(overrides: Partial<MediaWorkload> = {}): MediaWorkload {
  return {
    slug: 'studio-a',
    name: 'studio-a',
    lifecycle: 'operate',
    health: 'ok',
    instances: [instance()],
    functions: [{ function_key: 'crosspoint', count: 1, running: 1, reconcile_pending: 0 }],
    ...overrides,
  }
}

function freshTopology(overrides: Record<string, unknown> = {}) {
  return {
    receiver_instance: 'viewer-1',
    sources: [
      { id: 'source-a', flow_id: 'f1', pattern: 'smpte' },
      { id: 'source-b', flow_id: 'f2', pattern: 'ball' },
    ],
    active_source: 'source-a',
    provenance: 'observed-flow',
    observed_at: new Date().toISOString(),
    ...overrides,
  }
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

interface FetchOpts {
  workload?: MediaWorkload | null
  configured?: boolean
  degraded?: boolean
  errorStatus?: number
  catalog?: CatalogEntry[]
  /** Keyed by instance id. Absent => the endpoint 404s (no topology). */
  topology?: Record<string, unknown>
  /** Keyed by instance id: after this many successful topology reads for that instance, subsequent reads 500 — models a refetch that fails after an initial success, with react-query retaining the stale payload (mirrors planCapacity.test.tsx's facilityDetailFailAfter). */
  topologyFailAfter?: Record<string, number>
  /** After this many grouped-inventory reads, subsequent reads return `workload` instead of the base fixture — models an inventory change observed on a later poll/refetch (same after-N-reads shape as topologyFailAfter). */
  workloadAfter?: { reads: number; workload: MediaWorkload | null }
  /** After this many grouped-inventory reads, subsequent reads 500 — models a BACKGROUND refetch that fails after an initial success, with react-query retaining the stale `data` alongside the new `error` (same after-N-reads shape as topologyFailAfter; PR #90 review, dmf-cms#391 header-rail regression coverage). */
  groupedFailAfter?: number
  /** /api/me response — defaults to a bare {} (no role),
   *  which isPurgeAuthorized fails closed on, matching every earlier
   *  test in this file (they never exercised delete-permanently). Override
   *  to prove this route's rail now reads purge-eligibility consistently with
   *  WorkloadSetup's. */
  user?: UserIdentity
}

function mkFetch(opts: FetchOpts = {}) {
  const wl = opts.workload === undefined ? workload() : opts.workload
  const catalog = opts.catalog ?? [catalogEntry()]
  const calls: Array<{ url: string; init?: RequestInit }> = []
  const topologyCalls: Record<string, number> = {}
  let groupedCalls = 0

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = (typeof input === 'string' ? input : (input as Request).url).toString()
    calls.push({ url, init })

    if (opts.errorStatus) {
      return json({ error: 'boom' }, opts.errorStatus)
    }
    if (opts.user && url.endsWith('/api/me')) return json(opts.user)
    if (url.endsWith('/api/catalog')) return json({ entries: catalog })
    if (url.endsWith('/api/media-workloads/grouped')) {
      groupedCalls += 1
      if (opts.groupedFailAfter != null && groupedCalls > opts.groupedFailAfter) {
        return json({ error: 'boom' }, 500)
      }
      const current =
        opts.workloadAfter && groupedCalls > opts.workloadAfter.reads ? opts.workloadAfter.workload : wl
      return json({
        configured: opts.configured ?? true,
        degraded: opts.degraded ?? false,
        scope: [],
        workloads: current ? [current] : [],
        invalid_instances: [],
      })
    }
    const topoMatch = url.match(/\/api\/media-workloads\/([^/]+)\/topology$/)
    if (topoMatch) {
      const name = decodeURIComponent(topoMatch[1])
      topologyCalls[name] = (topologyCalls[name] ?? 0) + 1
      const failAfter = opts.topologyFailAfter?.[name]
      if (failAfter != null && topologyCalls[name] > failAfter) {
        return json({ error: 'boom' }, 500)
      }
      const body = opts.topology?.[name]
      // No fixture for this instance: the real endpoint 404s for a receiver
      // with no topology (the common case — most instances are producers).
      if (!body) return json({ error: 'not-found' }, 404)
      return json(body)
    }
    // Any other endpoint this page might touch (e.g. a live-view instance's
    // mxl/status poll) — no test here exercises live_view:true, so this is
    // never hit, but a stray call gets an honest empty body rather than an
    // unhandled-mock throw.
    return json({})
  })
  vi.stubGlobal('fetch', fetchMock)
  return { calls, fetchMock }
}

function renderHome(slug = 'studio-a') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/media-workloads/${slug}`]}>
        <Routes>
          <Route path="/media-workloads/:slug" element={<WorkloadHome />} />
        </Routes>
        {/* Test-only stand-in for Topbar's own header-slot rendering — see
            HeaderSlotProbe's own docstring. Existing tests in this file never
            queried the rail (they only assert on the page body), so this is
            a no-op for them; the P2-3 tests below are the first
            to need it. */}
        <HeaderSlotProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  // Returned so a test can force a genuine react-query refetch mid-flow
  // (createWorkload.test.tsx's same precedent); every other caller ignores it.
  return queryClient
}

// Scope to a labelled <section>, same technique workloadSetup.test.tsx uses
// via its own heading-based stageSection helper — robust regardless of how
// aria-label maps to an implicit role in this jsdom/RTL version.
function section(label: string): HTMLElement {
  return screen.getByRole('heading', { name: label, level: 2 }).closest('section') as HTMLElement
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

// ---- designed states ----------------------------------------------------

describe('designed states', () => {
  it('shows a loading state before the grouped inventory resolves', async () => {
    // Hold the grouped fetch open so the loading render is observable.
    let release: () => void = () => {}
    const gate = new Promise<void>((r) => {
      release = r
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/media-workloads/grouped')) {
          await gate
          return json({ configured: true, degraded: false, scope: [], workloads: [workload()], invalid_instances: [] })
        }
        return json({ entries: [] })
      }),
    )
    renderHome()
    expect(screen.getByText('Loading workload…')).toBeTruthy()
    release()
    await screen.findByText(/The monitoring surface for this workload/)
  })

  it('states the grouped inventory is unreachable, never a raw error', async () => {
    mkFetch({ errorStatus: 500 })
    renderHome()
    expect(
      await screen.findByText(/This workload could not be loaded right now\. Retrying automatically\./),
    ).toBeTruthy()
  })

  it('states Media Workloads is not configured for this environment', async () => {
    mkFetch({ configured: false, workload: null })
    renderHome()
    expect(await screen.findByText(/Media Workloads is not configured for this environment/)).toBeTruthy()
  })

  it('renders an honest not-found state for an unknown slug', async () => {
    mkFetch({ workload: null })
    renderHome('does-not-exist')
    expect(await screen.findByText('Workload not found')).toBeTruthy()
    expect(screen.getByText(/No workload named "does-not-exist"/)).toBeTruthy()
    const back = screen.getByRole('link', { name: /Back to Media Workloads/ })
    expect(back.getAttribute('href')).toBe('/media-workloads')
  })

  it('renders the no-instances-yet state instead of an empty live view', async () => {
    mkFetch({ workload: workload({ instances: [], functions: [] }) })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)
    // dmfdeploy#414: reworded off "Operate will show live state" — Operate
    // is no longer a named destination this copy can point at (this page IS
    // that destination already).
    expect(await screen.findByText(/Nothing is currently observed running for this workload/)).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Live view' })).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// dmfdeploy#414: cold entry at home, gated on lib/workloadFlow.ts's
// classifyHomeState. Never a redirect — one of three honest renderings.
// ---------------------------------------------------------------------------

describe('cold entry (dmfdeploy#414)', () => {
  it('lifecycle=provision, nothing observed running, trustworthy: "Continue setup" — never claims setup is right on an unresolved read', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'provision',
        instances: [instance({ requested_state: 'bootstrapped', observed_state: 'unknown' })],
      }),
    })
    renderHome()
    expect(
      await screen.findByText("This workload isn't running yet. Continue setup to provision it."),
    ).toBeTruthy()
    const cta = screen.getByRole('link', { name: 'Continue setup' })
    expect(cta.getAttribute('href')).toBe('/media-workloads/studio-a/setup')
    // Never the live view, and never the unresolved copy at the same time.
    expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
    expect(screen.queryByText(/isn't clear enough right now/)).toBeNull()
  })

  it('lifecycle=configure, nothing observed running, a member still bootstrapped: copy says "configuring", not "provision it" (already provisioned)', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'configure',
        instances: [instance({ requested_state: 'bootstrapped', observed_state: 'unknown' })],
      }),
    })
    renderHome()
    expect(
      await screen.findByText("This workload isn't running yet. Continue setup to finish configuring it."),
    ).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Continue setup' })).toBeTruthy()
    expect(screen.queryByText(/No health check result yet for/)).toBeNull()
  })

  it('lifecycle=unknown: honest unresolved state, no affordance asserting setup is the right next action', async () => {
    mkFetch({ workload: workload({ lifecycle: 'unknown', instances: [] }) })
    renderHome()
    expect(
      await screen.findByText("This workload's status isn't clear enough right now to recommend a next step."),
    ).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
    expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
  })

  it('a degraded (untrustworthy) read: unresolved, not a guessed setup CTA, even though lifecycle=provision', async () => {
    mkFetch({ workload: workload({ lifecycle: 'provision' }), degraded: true })
    renderHome()
    expect(
      await screen.findByText("This workload's status isn't clear enough right now to recommend a next step."),
    ).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
  })

  // The genuinely ambiguous case classifyHomeState's own docstring names:
  // position short of Operate, yet something is already observed running.
  // Not "nothing running" (a setup CTA would misstate that) and not a
  // trusted Operate position either (the backend hasn't said so) — folded
  // into unresolved rather than guessed in either direction.
  it('lifecycle=configure WITH something already observed running: unresolved, neither "nothing running" nor "live"', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'configure',
        instances: [instance({ requested_state: 'active', observed_state: 'running' })],
      }),
    })
    renderHome()
    expect(
      await screen.findByText("This workload's status isn't clear enough right now to recommend a next step."),
    ).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
    expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
  })

  // dmfdeploy#860: the read carries no probe history and no deploy time, so
  // "active members, none failing, some with no health check result" covers a
  // member that has not been probed yet and a member whose result is missing
  // now. The notice says only that no result exists and names those members.
  // It also shows when every member has no result and none is running, in
  // place of the "Continue setup" link.
  // The usual wait after a deploy is a conditional, never a claim that the
  // workload is new. Every other cause keeps the general notice.
  const GENERAL_COPY = "This workload's status isn't clear enough right now to recommend a next step."
  const NO_RESULT_COPY = /No health check result yet for/
  const USUAL_WAIT = 'Right after a deploy, this usually takes a minute or two.'

  const memberCatalog = [
    catalogEntry(),
    catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' }),
    ...[1, 2, 3, 4, 5].map((n) => catalogEntry({ key: `fn-${n}`, display_name: `Function ${n}` })),
  ]

  function expectGeneralNoticeOnly() {
    expect(screen.queryByText(NO_RESULT_COPY)).toBeNull()
    expect(screen.queryByText(/usually takes a minute or two/)).toBeNull()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
  }

  it('active members, one running, one with no health check result: names the member, no CTA', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'viewer-1', function_key: 'viewer', netbox_id: 2, requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
        ],
      }),
    })
    renderHome()
    expect(
      await screen.findByText(`No health check result yet for MXL Viewer. ${USUAL_WAIT}`),
    ).toBeTruthy()
    expect(screen.queryByText(GENERAL_COPY)).toBeNull()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
    expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
  })

  it('every member active and none has a health check result yet: names all members, no "Continue setup"', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
          instance({ instance: 'viewer-1', function_key: 'viewer', netbox_id: 2, requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
        ],
      }),
    })
    renderHome()
    expect(
      await screen.findByText(`No health check result yet for MXL Crosspoint and MXL Viewer. ${USUAL_WAIT}`),
    ).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
    expect(screen.queryByText(/isn't running yet/)).toBeNull()
    expect(screen.queryByText(GENERAL_COPY)).toBeNull()
    expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
  })

  it('a member still bootstrapped next to members with no result: keeps "Continue setup", shows no wait notice', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'unknown' }),
          instance({ instance: 'viewer-1', function_key: 'viewer', netbox_id: 2, requested_state: 'bootstrapped', observed_state: 'unknown' }),
        ],
      }),
    })
    renderHome()
    expect(
      await screen.findByText("This workload isn't running yet. Continue setup to finish configuring it."),
    ).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Continue setup' })).toBeTruthy()
    expect(screen.queryByText(NO_RESULT_COPY)).toBeNull()
    expect(screen.queryByText(/usually takes a minute or two/)).toBeNull()
  })

  it('an established workload shape (two active members, one running, one unknown): the copy does not claim the workload or the check is new', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'crosspoint-2', netbox_id: 2, requested_state: 'active', observed_state: 'unknown' }),
        ],
      }),
    })
    renderHome()
    const notice = await screen.findByText(NO_RESULT_COPY)
    const text = notice.textContent ?? ''
    expect(text).toContain('MXL Crosspoint')
    expect(text).not.toMatch(/first/i)
    expect(text).not.toMatch(/new workload/i)
    expect(text).not.toMatch(/has not landed/i)
    expect(text).toContain('Right after a deploy,')
  })

  it('three members with no result are all named, with no "more"', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'member-1', function_key: 'fn-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'member-2', function_key: 'fn-2', netbox_id: 2, requested_state: 'active', observed_state: 'unknown' }),
          instance({ instance: 'member-3', function_key: 'fn-3', netbox_id: 3, requested_state: 'active', observed_state: 'unknown' }),
          instance({ instance: 'member-4', function_key: 'fn-4', netbox_id: 4, requested_state: 'active', observed_state: 'unknown' }),
        ],
      }),
    })
    renderHome()
    expect(
      await screen.findByText(`No health check result yet for Function 2, Function 3 and Function 4. ${USUAL_WAIT}`),
    ).toBeTruthy()
  })

  it('more than three members with no result: names three and counts the rest', async () => {
    mkFetch({
      catalog: memberCatalog,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'member-0', requested_state: 'active', observed_state: 'running' }),
          ...[1, 2, 3, 4, 5].map((n) =>
            instance({ instance: `member-${n}`, function_key: `fn-${n}`, netbox_id: n + 1, requested_state: 'active', observed_state: 'unknown' }),
          ),
        ],
      }),
    })
    renderHome()
    expect(
      await screen.findByText(`No health check result yet for Function 1, Function 2, Function 3 and 2 more. ${USUAL_WAIT}`),
    ).toBeTruthy()
  })

  it('a member observed failing next to a running one: general notice, never says the wait is normal', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'crosspoint-2', netbox_id: 2, requested_state: 'active', observed_state: 'failing', reconcile_pending: true }),
          instance({ instance: 'crosspoint-3', netbox_id: 3, requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
        ],
      }),
    })
    renderHome()
    expect(await screen.findByText(GENERAL_COPY)).toBeTruthy()
    expectGeneralNoticeOnly()
  })

  it('a member not yet cleared to run next to a running one (partial bring-up): general notice', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'crosspoint-2', netbox_id: 2, requested_state: 'bootstrapped', observed_state: 'unknown' }),
        ],
      }),
    })
    renderHome()
    expect(await screen.findByText(GENERAL_COPY)).toBeTruthy()
    expectGeneralNoticeOnly()
  })

  it('a member stopped on intent but still answering probes: general notice', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'provision',
        instances: [instance({ requested_state: 'bootstrapped', observed_state: 'running' })],
      }),
    })
    renderHome()
    expect(await screen.findByText(GENERAL_COPY)).toBeTruthy()
    expectGeneralNoticeOnly()
  })

  it('a degraded read of a awaiting-result-shaped workload: general notice', async () => {
    mkFetch({
      degraded: true,
      workload: workload({
        lifecycle: 'configure',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'crosspoint-2', netbox_id: 2, requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
        ],
      }),
    })
    renderHome()
    expect(await screen.findByText(GENERAL_COPY)).toBeTruthy()
    expectGeneralNoticeOnly()
  })

  it('an unplaced workload (lifecycle=unknown) with awaiting-result-shaped members: general notice', async () => {
    mkFetch({
      workload: workload({
        lifecycle: 'unknown',
        instances: [
          instance({ instance: 'crosspoint-1', requested_state: 'active', observed_state: 'running' }),
          instance({ instance: 'crosspoint-2', netbox_id: 2, requested_state: 'active', observed_state: 'unknown', reconcile_pending: true }),
        ],
      }),
    })
    renderHome()
    expect(await screen.findByText(GENERAL_COPY)).toBeTruthy()
    expectGeneralNoticeOnly()
  })

  it('lifecycle=operate always renders live, regardless of the running-instance count', async () => {
    mkFetch({ workload: workload({ lifecycle: 'operate', instances: [] }) })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)
    expect(screen.queryByRole('link', { name: 'Continue setup' })).toBeNull()
    expect(screen.queryByText(/isn't clear enough right now/)).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// dmfdeploy#414 H2: the legacy hash sweep. `/:slug#<step>` used to drive
// stage selection on the pre-inversion flow page; post-inversion this route
// is home, which has no stage concept — a recognised legacy flow-step hash
// redirects to the equivalent /setup URL rather than silently dropping it.
// ---------------------------------------------------------------------------

function LocationProbe() {
  const location = useLocation()
  return <div data-testid="location">{location.pathname}{location.hash}</div>
}

describe('legacy hash redirect (dmfdeploy#414 H2)', () => {
  function renderHomeAtHash(hash: string, slug = 'studio-a') {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter initialEntries={[`/media-workloads/${slug}${hash}`]}>
          <Routes>
            <Route path="/media-workloads/:slug" element={<WorkloadHome />} />
            <Route path="/media-workloads/:slug/setup" element={<div>setup route reached</div>} />
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  }

  it.each(['design', 'plan', 'provision', 'configure', 'finalise'])(
    'redirects /:slug#%s to /:slug/setup#%s',
    async (step) => {
      mkFetch({ workload: workload({ lifecycle: 'operate' }) })
      renderHomeAtHash(`#${step}`)
      // Redirects before any data-dependent branch — never renders home's
      // own content at all.
      await screen.findByText('setup route reached')
      expect(screen.queryByText(/The monitoring surface for this workload/)).toBeNull()
    },
  )

  // dmfdeploy#414: GUARD, not new-behaviour evidence. The
  // getByTestId('location') assertions in both tests below could read as
  // evidence for "left alone means PRESERVED, not merely didn't-navigate",
  // but that framing doesn't hold: home
  // never calls `navigate`/`<Navigate>` on these two paths at all, and a
  // MemoryRouter's location is untouched by construction unless something
  // explicitly navigates it — the hash surviving is a property of NOT
  // redirecting, not a separate fact this code affirmatively decides. The
  // component could not strip the hash here even if it wanted to without
  // adding code that does not exist. Kept as guards (the location value is
  // still worth pinning byte-for-byte so a future change that DOES start
  // touching history here gets caught), just not "new #414 behaviour with
  // mutation evidence" — the redirect-DOES-happen table test above this
  // block is what actually exercises H2's new logic, and remains that way.
  it('does NOT redirect an unrecognised hash — home renders normally, hash left alone', async () => {
    mkFetch({ workload: workload({ lifecycle: 'operate' }) })
    renderHomeAtHash('#some-other-fragment')
    await screen.findByText(/The monitoring surface for this workload/)
    expect(screen.queryByText('setup route reached')).toBeNull()
    expect(screen.getByTestId('location').textContent).toBe('/media-workloads/studio-a#some-other-fragment')
  })

  it('does NOT redirect when there is no hash at all', async () => {
    mkFetch({ workload: workload({ lifecycle: 'operate' }) })
    renderHomeAtHash('')
    await screen.findByText(/The monitoring surface for this workload/)
    expect(screen.queryByText('setup route reached')).toBeNull()
    expect(screen.getByTestId('location').textContent).toBe('/media-workloads/studio-a')
  })
})

// ---- the live view + instance health ------------------------------------

describe('the live view', () => {
  it('renders the running workload\'s instance via the shared tile', async () => {
    mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const live = section('Live view')
    expect(within(live).getByText('MXL Crosspoint')).toBeTruthy()
    expect(within(live).getByText('crosspoint-1')).toBeTruthy()
  })

  it('renders the requested/observed pair with the intent-vs-observed distinction intact', async () => {
    mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const live = section('Live view')
    const requested = within(live).getByTitle(REQUESTED_TITLE)
    const observed = within(live).getByTitle(OBSERVED_TITLE)
    expect(requested.textContent).toBe('active')
    expect(observed.textContent).toBe('running')
  })

  // umbrella #401 — a topology-spawned source instance's tile used to
  // render its raw slug as BOTH the title and the identifier line (no
  // catalog entry of its own, so the display_name lookup on its own
  // function_key always missed). The fallback chain now checks the
  // recorded parent tag FIRST: the title becomes the noun + source id,
  // genuinely distinct from the identifier line below it.
  it('extends the display-name fallback chain: a topology-spawned source renders its parent noun + source id, not its raw slug twice', async () => {
    mkFetch({
      workload: workload({
        instances: [
          instance({
            instance: 'mxl-videotest-view-source-a',
            function_key: 'mxl-videotest-view-source-a',
            topology_parent_key: 'mxl-videotest-view',
            topology_source_id: 'source-a',
          }),
        ],
        functions: [
          { function_key: 'mxl-videotest-view-source-a', count: 1, running: 1, reconcile_pending: 0 },
        ],
      }),
      catalog: [
        catalogEntry({
          key: 'mxl-videotest-view',
          display_name: 'MXL Test-Pattern Viewer',
          topology_source_noun: 'MXL Test-Pattern Source',
        }),
      ],
    })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const live = section('Live view')
    expect(within(live).getByText('MXL Test-Pattern Source · source-a')).toBeTruthy()
    // The identifier line stays the raw instance id — now genuinely
    // distinct from the title above it, not the same string twice.
    expect(within(live).getByText('mxl-videotest-view-source-a')).toBeTruthy()
  })
})

// ---- active source: conditional per instance -----------------------------

describe('active source', () => {
  it('renders sources and the active one when topology exists', async () => {
    const wl = workload({
      instances: [instance({ instance: 'viewer-1', function_key: 'viewer' })],
      functions: [{ function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 }],
    })
    mkFetch({
      workload: wl,
      catalog: [catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
    })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const active = await screen.findByRole('heading', { name: 'Active source' })
    const activeSection = active.closest('section') as HTMLElement
    expect(within(activeSection).getByText('source-a')).toBeTruthy()
    expect(within(activeSection).getByText('source-b (ball)')).toBeTruthy()
  })

  it('withdraws the stale row when a refetch fails after an earlier success', async () => {
    // The defect:
    // InstanceActiveSource derived `has` from topology.data alone, so once
    // the first read succeeded, a later refetch failure left react-query's
    // retained previous payload looking exactly like a fresh, current one —
    // this route kept presenting a stale active source as current instead
    // of withdrawing a row it could no longer vouch for.
    const wl = workload({
      instances: [instance({ instance: 'viewer-1', function_key: 'viewer' })],
      functions: [{ function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 }],
    })
    mkFetch({
      workload: wl,
      catalog: [catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
      topologyFailAfter: { 'viewer-1': 1 },
    })
    const queryClient = renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const active = await screen.findByRole('heading', { name: 'Active source' })
    const activeSection = active.closest('section') as HTMLElement
    expect(within(activeSection).getByText('source-a')).toBeTruthy()

    // A genuine react-query refetch, not a hand-forced rerender: the same
    // path an invalidation-driven or window-focus refetch takes. The hook
    // has no refetchInterval (hooks.ts), so this is the mechanism the app
    // itself would use to notice the topology changed underneath it.
    await queryClient.invalidateQueries({ queryKey: ['media-workloads-topology', 'viewer-1'] })

    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Active source' })).toBeNull())
    expect(screen.queryByText('source-a')).toBeNull()
    expect(screen.queryByText('source-b (ball)')).toBeNull()
  })

  it('unmounts the Active source panel when its only topology-bearing instance leaves the inventory', async () => {
    // The defect:
    // ActiveSourceSection's hasTopology map is never pruned when an instance
    // leaves `instances` — the wrapper used to read the whole map, so a
    // departed instance's stale `true` kept outvoting every current row
    // (all resolved to null), leaving an empty "Active source" panel behind.
    const wl = workload({
      instances: [
        instance({ instance: 'viewer-1', function_key: 'viewer' }),
        instance({ instance: 'crosspoint-2', function_key: 'crosspoint', netbox_id: 2 }),
      ],
      functions: [
        { function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 },
        { function_key: 'crosspoint', count: 1, running: 1, reconcile_pending: 0 },
      ],
    })
    const wlAfter = workload({
      instances: [instance({ instance: 'crosspoint-2', function_key: 'crosspoint', netbox_id: 2 })],
      functions: [{ function_key: 'crosspoint', count: 1, running: 1, reconcile_pending: 0 }],
    })
    mkFetch({
      workload: wl,
      catalog: [catalogEntry(), catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
      workloadAfter: { reads: 1, workload: wlAfter },
    })
    const queryClient = renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    await screen.findByRole('heading', { name: 'Active source' })
    // The section itself (the aria-label="Active source" panel in
    // WorkloadHome.tsx) is a named region — assert on the region, not just its
    // heading, or a fix that hides/renames the heading while leaving the
    // section (and its empty panel chrome) mounted would still pass this
    // test.
    expect(screen.getByRole('region', { name: 'Active source' })).toBeTruthy()
    expect(screen.getByText('source-a')).toBeTruthy()
    expect(within(section('Live view')).getByText('crosspoint-2')).toBeTruthy()

    // A genuine react-query refetch of the grouped inventory — the same
    // path the 15s poll (useMediaWorkloadsGrouped, hooks.ts:347-353) takes.
    await queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })

    await waitFor(() => expect(screen.queryByRole('region', { name: 'Active source' })).toBeNull())
    expect(screen.queryByRole('heading', { name: 'Active source' })).toBeNull()
    expect(screen.queryByText('source-a')).toBeNull()
    // The remaining instance still renders — the route didn't collapse.
    expect(within(section('Live view')).getByText('crosspoint-2')).toBeTruthy()
  })

  it('renders nothing for this section when no instance has a topology', async () => {
    // Default fixture instance is a plain crosspoint producer — the
    // topology endpoint 404s for it (no `topology` fixture supplied).
    mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    // Give the topology query a tick to resolve (it 404s quickly) before
    // asserting its absence, so this isn't just "hasn't rendered yet".
    await waitFor(() => expect(screen.queryByText('Loading workload…')).toBeNull())
    expect(screen.queryByRole('heading', { name: 'Active source' })).toBeNull()
  })
})

// ---- request configuration change: a link, never a mutation -------------

describe('request configuration change', () => {
  it('is a real navigation link to the flow\'s Configure step, not a button that posts', async () => {
    mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const request = section('Request a configuration change')
    const link = within(request).getByRole('link', { name: /Go to Configure/ })
    expect(link.tagName).toBe('A')
    expect(link.getAttribute('href')).toBe('/media-workloads/studio-a/setup#configure')
    expect(within(request).queryAllByRole('button')).toHaveLength(0)
  })

  it('never issues a POST from this affordance', async () => {
    const { calls } = mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)
    const posts = calls.filter((c) => c.init?.method === 'POST')
    expect(posts).toHaveLength(0)
  })

  it('copy guard: never reads as live flow control', async () => {
    mkFetch({ workload: workload() })
    renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    const request = section('Request a configuration change')
    const text = (request.textContent ?? '').toLowerCase()
    for (const forbidden of ['switch now', 're-route', 'take', 'cut', 'live']) {
      expect(text.includes(forbidden), `"${forbidden}" must not appear in: ${text}`).toBe(false)
    }
  })
})

// ---------------------------------------------------------------------------
// (WP-3 spec B) This route used to build its rail
// input with only `lifecycle` set, leaving
// allMembersBootstrapped/anyMemberObservedRunning/membersDataTrustworthy/
// purgeAuthorized/isPurgeableEntity all silently absent — read as
// false/withheld regardless of the real workload, so a purge-eligible
// workload could show Finalise & Review OPEN on WorkloadSetup and LOCKED
// here. Both routes now build through the same buildWorkloadLifecycleInput
// constructor; this proves the two routes agree, not just that each one
// individually renders something.
// ---------------------------------------------------------------------------

describe('FIX ROUND P2-3: the rail agrees with WorkloadSetup for a purge-eligible workload', () => {
  const OPERATOR: UserIdentity = {
    subject: 'ops',
    display_name: 'Ops',
    email: 'ops@dmf.example.com',
    role: 'operator',
    real_role: 'operator',
    view_as_active: false,
    groups: [],
    awx_configured: true,
    authentik_configured: true,
  }

  function purgeEligibleWorkload(): MediaWorkload {
    // Same shape workloadSetup.test.tsx's own purgeEligibleWorkload uses:
    // every member bootstrapped (nothing cleared to run), none observed
    // running.
    return workload({
      lifecycle: 'provision',
      instances: [instance({ requested_state: 'bootstrapped', observed_state: 'unknown' })],
    })
  }

  it('does not lock Finalise & Review when the workload is purge-eligible and the operator is authorized', async () => {
    mkFetch({ workload: purgeEligibleWorkload(), user: OPERATOR })
    renderHome()
    // dmfdeploy#414: this fixture (lifecycle=provision, nothing observed
    // running) now classifies as the 'setup' cold-entry state, not 'live' —
    // the rail registers regardless of that (it is gated on the read being
    // usable, not on home state), so wait on the rail itself, which is what
    // this test actually concerns.
    const strip = await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
    const finaliseChip = within(strip).getByRole('button', { name: 'Finalise & Review' })
    // dmfdeploy#405: this used to assert the chip's tag name —
    // "a locked chip renders as an inert <div>, never a <button>" — which
    // was a real proof of not-locked before #405 (a locked chip's
    // getByRole('button', ...) call above would have thrown). #405 made
    // every key an interactive <button> whether locked or not
    // (LifecycleStrip.tsx P1/P2), so that check is now vacuously true
    // regardless of whether this workload actually reads as authorized —
    // it would keep passing even if WorkloadHome's own role read silently
    // failed closed (see this file's own P2-3 sibling test below for the
    // withheld case, and workloadSetup.test.tsx's "locked steps are always
    // prose in the rail" precedent for the identical shape). The
    // discriminator is the key's own stated description (P3): it must NOT
    // read as locked.
    expect(
      within(finaliseChip).queryByText(/not available in the current workload state/),
      'Finalise & Review must not read as locked, same as WorkloadSetup reads this workload',
    ).toBeNull()
  })

  it('withholds it the same way WorkloadSetup does when the operator is not authorized', async () => {
    mkFetch({ workload: purgeEligibleWorkload(), user: { ...OPERATOR, role: 'viewer', real_role: 'viewer' } })
    renderHome()

    // stageActions('finalise', ...) has NO action to offer without
    // purgeAuthorized (running(input) is false for lifecycle: 'provision'),
    // so the chip reads as locked — the fail-closed default, not a missing
    // field silently producing the same visual result for the wrong reason.
    //
    // dmfdeploy#405: the chip stays an interactive <button> whether
    // locked or not (LifecycleStrip.tsx P1/P2: `interactive = !jobInFlight`,
    // `aria-label={STEP_LABEL[id]}`) — the DOM-tag-name check this test used
    // before #405 no longer discriminates. Unlike WorkloadSetup's own gate
    // tests (workloadSetup.test.tsx's `expectFinaliseWithheld`), there is no
    // second half to this discriminator on THIS route either: WorkloadHome
    // mounts no wizard step of its own to navigate into — its rail's
    // `onSelect` is a plain navigation to `/setup#finalise` (WorkloadHome.tsx),
    // identical whether the destination step is locked or open, so
    // "reachable" proves nothing about withholding here. The key's own
    // stated LOCKED description (P3) is the only fact this surface has to
    // offer, and it is the same fact an assistive-tech user actually hears.
    const strip = await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
    const finaliseChip = within(strip).getByRole('button', { name: 'Finalise & Review' })
    expect(within(finaliseChip).getByText(/not available in the current workload state/)).toBeTruthy()
    // WorkloadHome mounts no wizard step of its own — there is no
    // stage-local subtree to additionally scope into the way
    // workloadSetup.test.tsx's `expectFinaliseWithheld` does, so page-wide
    // is the only "is it really absent" check available on this route.
    expect(screen.queryByRole('button', { name: 'Delete permanently' })).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// PR #90 REVIEW (dmf-cms#391): the rail used to be registered from
// `workloadForRail` alone, with no reference to `error`/`configured` at all.
// React Query retains the prior successful `data` on a failed BACKGROUND
// refetch (isError/error flip while `data` stays populated — documented
// behaviour, proven elsewhere in this codebase: catalogHonesty.test.tsx,
// activityLaneHonesty.test.tsx), so a poll that failed after an earlier
// success left the Topbar showing a fully populated, running-count-bearing
// rail built from stale data while the body said the workload could not be
// loaded. The case that matters is exactly this one — isError true while
// `data` is still around — not the simpler "never loaded at all" case
// (already covered above by "states the grouped inventory is unreachable").
// ---------------------------------------------------------------------------

describe('the header rail during a failed background refetch (PR #90 review, dmf-cms#391)', () => {
  it('withdraws the rail from the Topbar when a background refetch fails with retained data', async () => {
    mkFetch({ workload: workload(), groupedFailAfter: 1 })
    const queryClient = renderHome()
    await screen.findByText(/The monitoring surface for this workload/)

    // First (successful) read settles — the rail is present, with real
    // keys rendered (the shell redesign, dmfdeploy#481, removed the row-end
    // running-count readout Pass 1 added — the band renders no status text
    // at all now; a real key is the thing that must not survive into the
    // error state below instead).
    const strip = await screen.findByRole('navigation', { name: 'Media workload lifecycle' })
    expect(within(strip).getByRole('button', { name: 'Design' })).toBeTruthy()

    // A genuine react-query refetch — same mechanism the 15s poll
    // (useMediaWorkloadsGrouped, hooks.ts) and the "active source" tests
    // above use. The grouped endpoint now 500s, but react-query retains the
    // prior successful `data`: `error`/`isError` flip true while `data`
    // stays populated with the SAME workload the rail above was built from.
    await queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })

    await waitFor(() =>
      expect(
        screen.getByText(/This workload could not be loaded right now\. Retrying automatically\./),
      ).toBeTruthy(),
    )
    // THE ASSERTION THAT MATTERS: the rail is ABSENT from the Topbar, not
    // merely that the body shows the error — a naive `if (!data)` guard
    // would pass "body shows the error" while still leaving the stale rail
    // (and its stale running count) mounted, which is exactly the bug the
    // reviewer caught.
    expect(screen.queryByRole('navigation', { name: 'Media workload lifecycle' })).toBeNull()
  })
})

describe('topology capability gate', () => {
  const topologyUrls = (calls: Array<{ url: string }>) =>
    calls.map((c) => c.url).filter((u) => u.endsWith('/topology'))

  it('never requests the topology of an instance whose inventory says it has none', async () => {
    const wl = workload({
      instances: [
        instance({ instance: 'viewer-1', function_key: 'viewer', has_topology: true }),
        instance({ instance: 'crosspoint-2', function_key: 'crosspoint', netbox_id: 2, has_topology: false }),
      ],
      functions: [
        { function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 },
        { function_key: 'crosspoint', count: 1, running: 1, reconcile_pending: 0 },
      ],
    })
    const { calls } = mkFetch({
      workload: wl,
      catalog: [catalogEntry(), catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
    })
    renderHome()
    await screen.findByRole('heading', { name: 'Active source' })

    const urls = topologyUrls(calls)
    expect(urls.some((u) => u.includes('/viewer-1/topology'))).toBe(true)
    expect(urls.some((u) => u.includes('/crosspoint-2/topology'))).toBe(false)
  })

  it('withdraws a shown active source when inventory later says the instance has no topology', async () => {
    const withTopology = workload({
      instances: [instance({ instance: 'viewer-1', function_key: 'viewer', has_topology: true })],
      functions: [{ function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 }],
    })
    const without = workload({
      instances: [instance({ instance: 'viewer-1', function_key: 'viewer', has_topology: false })],
      functions: [{ function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 }],
    })
    mkFetch({
      workload: withTopology,
      catalog: [catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
      workloadAfter: { reads: 1, workload: without },
    })
    const queryClient = renderHome()
    await screen.findByRole('heading', { name: 'Active source' })

    await queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Active source' })).toBeNull())
  })

  it('still requests the topology when capability is unknown', async () => {
    const wl = workload({
      instances: [instance({ instance: 'viewer-1', function_key: 'viewer', has_topology: null })],
      functions: [{ function_key: 'viewer', count: 1, running: 1, reconcile_pending: 0 }],
    })
    const { calls } = mkFetch({
      workload: wl,
      catalog: [catalogEntry({ key: 'viewer', display_name: 'MXL Viewer' })],
      topology: { 'viewer-1': freshTopology() },
    })
    renderHome()
    await screen.findByRole('heading', { name: 'Active source' })
    expect(topologyUrls(calls).some((u) => u.includes('/viewer-1/topology'))).toBe(true)
  })
})
