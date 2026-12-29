/**
 * Activity's two lanes, degraded-read honesty (hard gate 1, umbrella #385).
 *
 * Both lanes had the same shape the Media Workloads list page was fixed for
 * (mediaWorkloadsGrid.test.tsx's "degraded-read honesty" describe): an empty
 * or errored read rendered identically to a genuinely empty one.
 *
 *  - Jobs lane: AWX IS configured (the "not configured" branch already
 *    handles that honestly), but the read itself fails — react-query's own
 *    `isError`, never checked before this fix — and the template list was
 *    empty by construction, so it read as "No workflows available".
 *  - History lane: /api/changes/commits and /api/changes/pulls used to
 *    answer "Forgejo not configured" with a bare empty array (see
 *    api_changes_commits's docstring) — indistinguishable from Forgejo
 *    genuinely having nothing.
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router'
import JobsLane from '../pages/Activity/JobsLane'
import HistoryLane from '../pages/Activity/HistoryLane'
import type { UserIdentity } from '../api/types'

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

// Every fetch mock in this
// file that renders HistoryLane falls through an unmatched-route `return
// json({})` -- which used to read as an accidental "ok, empty" for
// /api/audit/events, now correctly reads as an untrustworthy (absent)
// reason and renders "Facility history could not be loaded" instead
// (classifyAuditEvents no longer fails OPEN into 'ok'). None of these
// tests are ABOUT the audit lane; give it a genuine, well-formed empty
// response explicitly so its notice doesn't leak into a global
// `queryByText` assertion scoped to a different panel entirely.
const EMPTY_AUDIT_EVENTS = {
  reason: '',
  window: { known: false, seconds: null, reason: 'unavailable' },
  capped: false,
  excluded: [],
  events: [],
}

function identity(overrides: Partial<UserIdentity> = {}): UserIdentity {
  return {
    subject: 'ops',
    display_name: 'Ops',
    email: 'ops@dmf.example.com',
    role: 'engineer',
    real_role: 'engineer',
    view_as_active: false,
    groups: [],
    awx_configured: true,
    authentik_configured: true,
    ...overrides,
  }
}

function renderWithQuery(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('Jobs lane: a failed read is not "No workflows available"', () => {
  it('renders an honest retry message when AWX is configured but the read errors', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/me')) return json(identity())
        if (url.endsWith('/api/workflows')) return json({ error: 'boom' }, 500)
        return json({})
      }),
    )
    renderWithQuery(<JobsLane />)

    expect(await screen.findByText(/Workflows could not be loaded right now/)).toBeTruthy()
    expect(screen.queryByText('No workflows available')).toBeNull()
  })

  it('still renders the genuine empty state when AWX answers with zero templates', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/me')) return json(identity())
        if (url.endsWith('/api/workflows')) return json({ templates: [] })
        return json({})
      }),
    )
    renderWithQuery(<JobsLane />)

    expect(await screen.findByText('No workflows available')).toBeTruthy()
  })

  // #292: the backend answers 200 with a reason token when AWX does not
  // answer. That is "unknown", not an empty inventory and not a load error.
  function mkWorkflows(body: unknown) {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/me')) return json(identity())
        if (url.endsWith('/api/workflows')) return json(body)
        return json({})
      }),
    )
  }

  it.each([
    ['awx-not-running', /AWX is not running; workflows are unknown until it wakes\./],
    ['awx-unreachable', /AWX is unreachable; workflows are unknown/],
  ])('says workflows are unknown when the reason is %s', async (reason, copy) => {
    mkWorkflows({ templates: [], reason })
    renderWithQuery(<JobsLane />)

    expect(await screen.findByText(copy)).toBeTruthy()
    expect(screen.queryByText('No workflows available')).toBeNull()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()
  })

  it('renders cards for a non-empty list', async () => {
    mkWorkflows({
      templates: [{ id: 1, name: 'media-launch-demo', description: 'Launch demo', type: 'job_template' }],
      reason: '',
    })
    renderWithQuery(<JobsLane />)

    expect(await screen.findByText('media-launch-demo')).toBeTruthy()
    expect(screen.queryByText('No workflows available')).toBeNull()
  })

  // The degraded reply is a 200, so react-query counts it as a success and
  // schedules nothing by default. The lane must poll while AWX does not
  // answer, recover on its own once it does, and then stop polling.
  it.each([['awx-not-running'], ['awx-unreachable']])(
    'polls while the reason is %s and recovers without user action',
    async (reason) => {
      vi.useFakeTimers()
      let calls = 0
      vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
          const url = (typeof input === 'string' ? input : (input as Request).url).toString()
          if (url.endsWith('/api/me')) return json(identity())
          if (url.endsWith('/api/workflows')) {
            calls += 1
            if (calls === 1) return json({ templates: [], reason })
            return json({
              templates: [{ id: 1, name: 'media-launch-demo', description: 'Launch demo', type: 'job_template' }],
              reason: '',
            })
          }
          return json({})
        }),
      )
      renderWithQuery(<JobsLane />)

      // getBy*, never findBy* (findBy* waits on real timers and would hang).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60)
      })
      expect(screen.getByText(/workflows are unknown/)).toBeTruthy()
      expect(calls).toBe(1)

      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_100)
      })
      expect(screen.getByText('media-launch-demo')).toBeTruthy()
      expect(screen.queryByText(/workflows are unknown/)).toBeNull()
      expect(calls).toBe(2)

      // AWX answered: no further polling.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(90_000)
      })
      expect(calls).toBe(2)
    },
  )
})

describe('History lane: Forgejo commits/pulls degraded-read honesty', () => {
  function mkFetch(routes: { commits?: unknown; pulls?: unknown }) {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/jobs')) return json({ jobs: [], reason: 'awx-unconfigured' })
        if (url.endsWith('/api/changes/commits')) return json(routes.commits ?? { repos: [], reason: '' })
        if (url.endsWith('/api/changes/pulls')) return json(routes.pulls ?? { pulls: [], reason: '' })
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
  }

  it('a not-configured Forgejo reads as "not configured", never a claimed-empty history', async () => {
    mkFetch({
      commits: { repos: [], reason: 'forgejo-unconfigured' },
      pulls: { pulls: [], reason: 'forgejo-unconfigured' },
    })
    renderWithQuery(<HistoryLane />)

    expect(
      await screen.findAllByText(
        'Source control is not configured in this environment — an administrator can connect it to show recent commits and pull requests here.',
      ),
    ).toHaveLength(2)
    expect(screen.queryByText('No recent commits')).toBeNull()
    expect(screen.queryByText('No recent pull requests')).toBeNull()
  })

  it('an unreachable Forgejo reads as unreachable, never a silent/false empty', async () => {
    mkFetch({
      commits: { repos: [], reason: 'forgejo-unreachable' },
      pulls: { pulls: [], reason: 'forgejo-unreachable' },
    })
    renderWithQuery(<HistoryLane />)

    expect(
      await screen.findByText('Source control is unreachable — recent commits cannot be read right now. Retrying automatically.'),
    ).toBeTruthy()
    expect(
      screen.getByText(
        'Source control is unreachable — recent pull requests cannot be read right now. Retrying automatically.',
      ),
    ).toBeTruthy()
  })

  it('a genuinely empty, successful read still says "No recent commits" / "No pull requests"', async () => {
    mkFetch({ commits: { repos: [], reason: '' }, pulls: { pulls: [], reason: '' } })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('No recent commits')).toBeTruthy()
    expect(screen.getByText('No recent pull requests')).toBeTruthy()
  })

  // An earlier version only ever called
  // forgejoEmptyCopy INSIDE the length===0 branch, so a partial read that
  // still retained rows (the common case — some repos succeeded) rendered
  // those rows with no incompleteness notice at all, looking exactly as
  // authoritative as a fully successful read. The earlier version of this
  // test made BOTH panels partial at once and only checked the repo header,
  // which is what let it pass without ever exercising the commits panel's
  // own partial notice — split into two, one per panel, each asserting the
  // notice renders ALONGSIDE real retained rows, not just in its absence.
  it('a partial commits read shows retained rows AND a visible incompleteness notice', async () => {
    mkFetch({
      commits: {
        repos: [{ name: 'dmfdeploy/dmf-cms', commits: [] }],
        reason: 'forgejo-partial',
      },
      pulls: { pulls: [], reason: '' },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('dmfdeploy/dmf-cms')).toBeTruthy()
    expect(
      await screen.findByText('Some repositories could not be read — recent commits may be incomplete. Retrying automatically.'),
    ).toBeTruthy()
  })

  it('pull requests turned off shows plain text, not "No recent pull requests" or an error', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [], reason: 'forgejo-pulls-disabled' },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('Pull requests are turned off for these repositories')).toBeTruthy()
    expect(screen.queryByText('No recent pull requests')).toBeNull()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()
  })

  const SOME_OFF = 'Pull requests are turned off for some repositories, so this list leaves them out.'
  const PARTIAL_PULLS =
    'Some repositories could not be read — recent pull requests may be incomplete. Retrying automatically.'
  const ROW = { repo: 'dmfdeploy/dmf-cms', number: 1, title: 't', state: 'open', author: 'a', created: '', url: '' }

  it('some repositories off, nothing else wrong, no rows: notice shows and "No recent pull requests" does not', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [], reason: '', disabled_repos: 1 },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText(SOME_OFF)).toBeTruthy()
    expect(screen.queryByText('No recent pull requests')).toBeNull()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()
  })

  it('some repositories off with a row: the row and the notice both show', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [ROW], reason: '', disabled_repos: 1 },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('t')).toBeTruthy()
    expect(await screen.findByText(SOME_OFF)).toBeTruthy()
  })

  it('a failed read plus some repositories off, no rows: both notices show', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [], reason: 'forgejo-partial', disabled_repos: 1 },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText(PARTIAL_PULLS)).toBeTruthy()
    expect(await screen.findByText(SOME_OFF)).toBeTruthy()
    expect(screen.queryByText('No recent pull requests')).toBeNull()
  })

  it('a failed read plus some repositories off, with a row: row and both notices show', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [ROW], reason: 'forgejo-partial', disabled_repos: 1 },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('t')).toBeTruthy()
    expect(await screen.findByText(PARTIAL_PULLS)).toBeTruthy()
    expect(await screen.findByText(SOME_OFF)).toBeTruthy()
  })

  it('no repository off and no rows still shows "No recent pull requests" and no off notice', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: { pulls: [], reason: '', disabled_repos: 0 },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('No recent pull requests')).toBeTruthy()
    expect(screen.queryByText(SOME_OFF)).toBeNull()
  })

  it('a partial pulls read shows retained rows AND a visible incompleteness notice', async () => {
    mkFetch({
      commits: { repos: [], reason: '' },
      pulls: {
        pulls: [{ repo: 'dmfdeploy/dmf-cms', number: 1, title: 't', state: 'open', author: 'a', created: '', url: '' }],
        reason: 'forgejo-partial',
      },
    })
    renderWithQuery(<HistoryLane />)

    expect(await screen.findByText('t')).toBeTruthy()
    expect(
      await screen.findByText(
        'Some repositories could not be read — recent pull requests may be incomplete. Retrying automatically.',
      ),
    ).toBeTruthy()
    expect(screen.queryByText('No pull requests')).toBeNull()
    expect(screen.queryByText('No recent pull requests')).toBeNull()
  })

  it('a partial-but-empty read shows the incompleteness notice alone, never a contradicting "No recent ..."', async () => {
    mkFetch({
      commits: { repos: [], reason: 'forgejo-partial' },
      pulls: { pulls: [], reason: '' },
    })
    renderWithQuery(<HistoryLane />)

    expect(
      await screen.findByText('Some repositories could not be read — recent commits may be incomplete. Retrying automatically.'),
    ).toBeTruthy()
    expect(screen.queryByText('No recent commits')).toBeNull()
  })

  // A settled failed refetch must win over TanStack Query's
  // retained prior-success data — hold-then-reject, not first-load (see the
  // matching pins in mediaWorkloadsGrid.test.tsx and facility.test.tsx).
  it('a settled failed refetch overrides a retained "No recent commits" — never re-states it', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/jobs')) return json({ jobs: [], reason: 'awx-unconfigured' })
        if (url.endsWith('/api/changes/pulls')) return json({ pulls: [], reason: '' })
        if (url.endsWith('/api/changes/commits')) {
          calls += 1
          if (calls === 1) return json({ repos: [], reason: '' })
          return new Response('boom', { status: 500 })
        }
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
    renderWithQuery(<HistoryLane />)

    // First (successful, genuinely empty) read settles. Fake timers active,
    // so settle() + getBy*, never findBy* (findBy* waits on real timers).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    expect(screen.getByText('No recent commits')).toBeTruthy()

    // Advance past useChangesCommits' 30s refetchInterval so the background
    // refetch fires and rejects, while the old (empty, reason: "") data
    // stays retained.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })

    expect(screen.getByText('Recent commits could not be loaded. Retrying automatically.')).toBeTruthy()
    expect(screen.queryByText('No recent commits')).toBeNull()
  })

  // The empty-only hold-then-reject test above passed
  // even before the fix, because an EMPTY retained payload already
  // fell through to the (correct) empty-branch copy. The actual gap the
  // reviewer found only shows with NON-EMPTY retained rows: the commits/
  // pulls panels only ever showed a notice for the 'partial' phase, so a
  // settled failed refetch that retained real rows rendered them with NO
  // notice at all — indistinguishable from a fully current, successful
  // read. Both panels covered here, each seeding one real row before the
  // refetch that rejects.
  it('a settled failed refetch keeps retained COMMIT rows visible but adds a notice — never silently current', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/jobs')) return json({ jobs: [], reason: 'awx-unconfigured' })
        if (url.endsWith('/api/changes/pulls')) return json({ pulls: [], reason: '' })
        if (url.endsWith('/api/changes/commits')) {
          calls += 1
          if (calls === 1) {
            return json({
              repos: [
                {
                  name: 'dmfdeploy/dmf-cms',
                  commits: [
                    { sha_short: 'abc1234', message: 'fix: x', author: 'a', date: '2026-08-01T00:00:00Z', url: '' },
                  ],
                },
              ],
              reason: '',
            })
          }
          return new Response('boom', { status: 500 })
        }
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
    renderWithQuery(<HistoryLane />)

    // First (successful, non-empty) read settles — the row is present with
    // no notice, a genuinely current read.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    expect(screen.getByText('dmfdeploy/dmf-cms')).toBeTruthy()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()

    // The background refetch fires and rejects; TanStack Query retains the
    // prior successful `data` (isLoading settles false, the row stays).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })

    // The retained row is STILL shown (Art. 5: the screen stays still) —
    // but it must now be qualified: the read that would have confirmed it
    // failed, and that must be visible alongside it, not silently absent.
    expect(screen.getByText('dmfdeploy/dmf-cms')).toBeTruthy()
    expect(screen.getByText('Recent commits could not be loaded. Retrying automatically.')).toBeTruthy()
  })

  it('a settled failed refetch keeps retained PULL ROWS visible but adds a notice — never silently current', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/jobs')) return json({ jobs: [], reason: 'awx-unconfigured' })
        if (url.endsWith('/api/changes/commits')) return json({ repos: [], reason: '' })
        if (url.endsWith('/api/changes/pulls')) {
          calls += 1
          if (calls === 1) {
            return json({
              pulls: [{ repo: 'dmfdeploy/dmf-cms', number: 1, title: 't', state: 'open', author: 'a', created: '', url: '' }],
              reason: '',
            })
          }
          return new Response('boom', { status: 500 })
        }
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
    renderWithQuery(<HistoryLane />)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    expect(screen.getByText('t')).toBeTruthy()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })

    expect(screen.getByText('t')).toBeTruthy()
    expect(screen.getByText('Recent pull requests could not be loaded. Retrying automatically.')).toBeTruthy()
  })
})

// The History lane's OWN Recent
// Jobs panel — same gap, same fix, as the (now-removed, dmfdeploy/
// dmfdeploy#419/#554) Workspace RecentChanges widget once shared via
// classifyChanges: a settled failed refetch used to retain non-empty `jobs`
// with no notice at all.
describe('History lane: Recent Jobs panel retained-error honesty', () => {
  it('a settled failed refetch keeps retained jobs visible but adds a notice — never silently current', async () => {
    vi.useFakeTimers()
    let calls = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/commits')) return json({ repos: [], reason: '' })
        if (url.endsWith('/api/changes/pulls')) return json({ pulls: [], reason: '' })
        if (url.endsWith('/api/changes/jobs')) {
          calls += 1
          if (calls === 1) {
            return json({
              jobs: [
                {
                  id: 101,
                  name: 'media-launch-mxl-videotestsrc',
                  status: 'successful',
                  started: '2026-08-01T10:00:00Z',
                  finished: '2026-08-01T10:01:00Z',
                  elapsed: 60,
                  failed: false,
                },
              ],
              reason: '',
            })
          }
          return new Response('boom', { status: 500 })
        }
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
    renderWithQuery(<HistoryLane />)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(60)
    })
    expect(screen.getByText('media-launch-mxl-videotestsrc')).toBeTruthy()
    expect(screen.queryByText(/could not be loaded/)).toBeNull()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_100)
    })

    expect(screen.getByText('media-launch-mxl-videotestsrc')).toBeTruthy()
    expect(screen.getByText('Recent changes could not be loaded. Retrying automatically.')).toBeTruthy()
  })
})

// umbrella #432 §F: same defect class, same fix, as
// recentChanges.test.tsx's matching pin on the Workspace widget — the title
// and the badge here used to be two INDEPENDENT jobOutcome(job.status)
// reads, which diverged for an empty status (the backend's own default for
// a missing AWX status): title "Queued to remove X", badge "Unknown", same
// job. Rendered end-to-end through the real HistoryLane, not asserted only
// against describeJob in isolation.
describe('History lane: Recent Jobs panel title/badge outcome agreement', () => {
  it('never lets the title and badge disagree, even for an empty/unrecognised status', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/changes/commits')) return json({ repos: [], reason: '' })
        if (url.endsWith('/api/changes/pulls')) return json({ pulls: [], reason: '' })
        if (url.endsWith('/api/changes/jobs')) {
          return json({
            jobs: [
              {
                id: 202,
                name: 'media-finalise-mxl-videotest-view',
                status: '',
                started: null,
                finished: null,
                elapsed: 0,
                failed: false,
              },
            ],
            reason: '',
          })
        }
        if (url.endsWith('/api/audit/events')) return json(EMPTY_AUDIT_EVENTS)
        return json({})
      }),
    )
    renderWithQuery(<HistoryLane />)

    // Exactly two: the title ("Unknown — MXL Test-Pattern Viewer") and the
    // badge ("Unknown") — the same word, not a guessed tense on one side.
    const matches = await screen.findAllByText(/Unknown/)
    expect(matches.length).toBe(2)
    expect(screen.queryByText(/^Queued/)).toBeNull()
  })
})

describe('Jobs lane: the confirmation says where the reason goes', () => {
  it('says the console tries to write the reason to the activity log', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = (typeof input === 'string' ? input : (input as Request).url).toString()
        if (url.endsWith('/api/me')) return json(identity())
        if (url.endsWith('/api/workflows')) {
          return json({
            templates: [{ id: 1, name: 'media-launch-demo', description: 'Launch demo', type: 'job_template' }],
            reason: '',
          })
        }
        return json({})
      }),
    )
    renderWithQuery(<JobsLane />)
    fireEvent.click(await screen.findByRole('button', { name: /Launch/ }))
    expect(
      screen.getByText('Runs this AWX workflow. The action is operator-gated, and the console tries to write your reason to the activity log.'),
    ).toBeTruthy()
  })
})
