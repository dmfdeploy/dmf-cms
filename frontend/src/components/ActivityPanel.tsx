import { History, Info } from 'lucide-react'
import { useAuditEvents } from '../api/hooks'
import {
  classifyAuditEvents,
  auditEventsEmptyCopy,
  auditWindowCopy,
  auditOutcomeLabel,
  groupExclusions,
  AUDIT_EVENTS_CAPPED_COPY,
} from '../lib/auditEventsState'
import type { AuditEvent, AuditEventOutcome } from '../api/types'

// Per-class title, honest about acceptance-vs-verdict (plan §4.4/AC 2): a
// watched action never claims completion it hasn't reached, so its title
// only ever says "dispatched" while genuinely unconfirmed. 'unknown'
// gets its own honest phrasing — never folded into
// "failed" or "dispatched", either of which would claim knowledge the row
// does not have.
//
// dmfdeploy/dmfdeploy#419/#554: deploy/teardown are no longer acceptance-
// only. Once the console's own watcher resolves a dispatched job to a
// terminal state, the backend joins that confirmed outcome onto this SAME
// row (audit_events.py's terminal_by_request_id) — so 'succeeded' is now
// a real, reachable state for these two classes too, not just switch-
// source's. A row with no such join yet keeps reading "dispatched"
// (still honestly unconfirmed, not a claim either way); the in-process
// limitation that can leave it that way permanently is stated in the
// panel's own explainer text below, not just here.
function eventTitle(event: AuditEvent): string {
  const label = event.workload ?? event.target
  const state = event.outcome.state
  switch (event.class) {
    case 'deploy':
      if (state === 'failed') return `Deploy failed for ${label}`
      if (state === 'unknown') return `Deploy — outcome unknown for ${label}`
      if (state === 'succeeded') return `Deploy succeeded for ${label}`
      return `Deploy dispatched for ${label}`
    case 'teardown':
      if (state === 'failed') return `Teardown failed for ${label}`
      if (state === 'unknown') return `Teardown — outcome unknown for ${label}`
      if (state === 'succeeded') return `Teardown succeeded for ${label}`
      return `Teardown dispatched for ${label}`
    case 'auto-rollback': {
      const suffix = event.workload ? ` for ${event.workload}` : ''
      if (state === 'failed') return `Automatic rollback failed${suffix}`
      if (state === 'unknown') return `Automatic rollback — outcome unknown${suffix}`
      return `Automatic rollback dispatched${suffix}`
    }
    case 'switch-source': {
      // dmfdeploy/dmfdeploy#419: interim, generic "config parameter set to
      // a value" phrasing. Operator, verbatim: "switch is something very
      // specific to our demo, it should really be named more generically"
      // and "it should be naming which config was changed to what". The
      // general model is every media function exposing named config
      // parameters, of which "source" is one — event.workload already
      // carries the value it was set to (written by the endpoint, parsed
      // by audit_events.py, typed on AuditEvent — nothing new produced
      // here, just rendered). The durable config-parameter model (the
      // previous value, the audit log-line grammar, the switch-source
      // action class itself) is dmfdeploy/dmfdeploy#559's own scope, not
      // this label — do not mistake this workaround for that design.
      const value = event.workload ? ` to ${event.workload}` : ''
      if (state === 'succeeded') return `Set source${value} on ${event.target}`
      if (state === 'unknown') return `Set source${value} on ${event.target} — outcome unknown`
      return `Failed to set source${value} on ${event.target}`
    }
    case 'acknowledge':
      if (state === 'succeeded') return `Operation ${event.target} acknowledged`
      if (state === 'unknown') return `Acknowledgement outcome unknown for operation ${event.target}`
      return `Acknowledgement request for operation ${event.target} was not completed`
  }
}

function AuditEventOutcomeBlock({ outcome }: { outcome: AuditEventOutcome }) {
  const badgeClass =
    outcome.state === 'succeeded'
      ? 'bg-green-500/20 text-green-400'
      : outcome.state === 'failed'
        ? 'bg-red-500/20 text-red-400'
        : outcome.state === 'unknown'
          ? 'bg-gray-500/20 text-gray-400'
          : 'bg-blue-500/20 text-blue-400'
  // Default level (plan §4.5 / AC 2a): what happened, what it means for
  // the facility, what to do next — all three, not just headline+
  // next_step (`meaning` must not be silently missing here).
  // Shared by 'failed' AND 'unknown' — both need an
  // honest explanation at default; only 'failed' also carries a raw
  // system-error string worth gating below.
  const plainLanguageBlock = outcome.headline && (
    <div className="mt-1 text-xs text-muted">
      <p>{outcome.headline}</p>
      {outcome.meaning && <p className="mt-0.5">{outcome.meaning}</p>}
      {outcome.next_step && <p className="mt-0.5">{outcome.next_step}</p>}
    </div>
  )
  return (
    <div className="mt-2">
      {/* umbrella #554, operator decision 2026-09-04: the pill this badge
          renders is REMOVED entirely for 'in_flight' (a watched action —
          deploy/teardown/rollback/auto-rollback — still running). The
          row's own title already says "Deploy dispatched for X"; a badge
          repeating "In progress" on top of that adds no information, and
          it never ages (a job dispatched three weeks ago would still read
          "In progress" today — see #554's own live evidence). Options
          considered and rejected: relabelling it "Dispatched" (redundant
          with the title) and naming the lane's own ignorance, e.g.
          "Outcome not recorded" (this session's own earlier lean, formally
          overruled — recorded on #554 so it isn't reopened). Every OTHER
          state keeps its badge, switch-source included — it carries a real
          terminal verdict, never 'in_flight'. */}
      {outcome.state !== 'in_flight' && (
        <span className={`inline-block px-2 py-1 rounded text-xs font-semibold ${badgeClass}`}>
          {auditOutcomeLabel(outcome)}
        </span>
      )}
      {plainLanguageBlock}
      {outcome.state === 'failed' && (
        // Expert level ONLY: a raw system-error string (e.g.
        // awx-error:503) must not reach the default view at all —
        // CSS-muted-but-always-rendered is NOT an access boundary.
        // A closed <details> keeps it out of the
        // rendered default view; expanding it is the deliberate,
        // explicit act that makes reading it "expert level". Not shown
        // for 'unknown' — its detail is always "" (that IS the lost
        // field), nothing to disclose.
        <details className="mt-1">
          <summary className="text-xs text-muted cursor-pointer select-none">
            Technical detail (for support)
          </summary>
          <p className="text-xs text-muted mt-1 font-mono">{outcome.detail}</p>
        </details>
      )}
      {(outcome.state === 'in_flight' || outcome.state === 'succeeded') && (
        // An ordinary operational word (dispatched, launched, active,
        // ...), never a raw system-error string — safe to show plainly,
        // same convention as the Jobs panel keeping the raw AWX template
        // name as a muted line (lib/labels.ts's describeJob comment). For
        // 'in_flight' this is now the ONLY outcome text on the row (the
        // badge above it is gone) — still honest and still there, just no
        // longer duplicated into a second, non-aging pill.
        <p className="text-xs text-muted mt-1 font-mono">{outcome.detail}</p>
      )}
    </div>
  )
}

interface ActivityPanelProps {
  title: string
  /**
   * dmfdeploy/dmfdeploy#555: how the header's three explanatory paragraphs
   * are disclosed. 'inline' (the default — Activity → History) renders them
   * as before. 'disclosure' (Workspace) folds the SAME paragraphs — one
   * shared fragment, not a second copy — behind a closed native <details>
   * in the heading row, whose <summary> is the ⓘ icon with a visually-hidden
   * accessible name (focusable, tappable, keyboard-operable — Arc 4 WP-4 /
   * Art. 11: not a title= tooltip, not hover-only). The text stays in the
   * DOM and one keypress/tap away; only its disclosure changes.
   */
  explainer?: 'inline' | 'disclosure'
}

// The durable, server-side audit record (dmfdeploy/dmfdeploy#496), over
// /api/audit/events, gated per record class — every operator sees the same
// rows regardless of browser. Shared by Activity → History (rendered there
// as "Facility activity") and Workspace (dmfdeploy/dmfdeploy#419/#554,
// rendered there as plain "Activity" — Workspace already has its own
// "Facilities" page, so "Facility activity" there would misname itself).
// Same data, same states, same disclosures at both sites; only the heading
// text and (dmfdeploy/dmfdeploy#555) how the explanatory paragraphs are
// disclosed are parameterized. A NEW render site on Workspace, not a
// component move — Activity → History keeps its own instance.
export default function ActivityPanel({ title, explainer = 'inline' }: ActivityPanelProps) {
  const auditState = classifyAuditEvents(useAuditEvents())
  const exclusions = groupExclusions(auditState.excluded)

  // dmfdeploy/dmfdeploy#555: ONE derivation of the three header paragraphs,
  // rendered inline (History) or inside the ⓘ disclosure (Workspace). Their
  // wording went through the #552/#553 honesty gates — a second copy per
  // mode is exactly what would let the two sites drift apart.
  const explainerParagraphs = (
    <>
      <p className="text-xs text-muted mt-1">
        Deploys, teardowns, source switches, and automatic rollbacks —
        recorded server-side, the same for every browser. Shows what
        your role is permitted to see, not a merged view across every
        role: deploy/teardown/rollback need operator, source switches
        need engineer or media-engineers membership.{' '}
        {auditWindowCopy(auditState.window)}
      </p>
      {(exclusions.access.length > 0 || exclusions.scope.length > 0) && (
        <p className="text-xs text-muted mt-1">
          {exclusions.access.length > 0 && (
            <>Kept off this record, access-scoped: {exclusions.access.join(', ')}. </>
          )}
          {exclusions.scope.length > 0 && (
            <>Not shown here yet — out of scope this round, not a security decision: {exclusions.scope.join(', ')}.</>
          )}
        </p>
      )}
      {/* Operator ruling, 2026-09-03: name the stopgap honestly and
          visibly, here (not the Workspace) — this surface isn't on the
          demo path, so it costs nothing to state plainly. STATE, don't
          apologise, and be specific about the two limits that actually
          bite rather than a disclaimer that says nothing checkable.
          The switch-source
          exemption below is qualified, not unconditional — a record
          whose outcome field itself is blank resolves outcome=''
          before the switch-source branch even runs, same as
          deploy/teardown's blank case, and renders "outcome unknown"
          here too (resolve_outcome_state checks blank first). The
          clause below now says switch-source differs in KIND (a real
          verdict is possible), not that it's immune to the general
          unknown case.
          dmfdeploy/dmfdeploy#552/#553: two more overclaims found by a
          live walk, both corrected below. Deploy/teardown's own
          refusal record is gated on the SAME role+reason checks the
          request itself is gated on (main.py's C5 quartet) — a
          refusal ahead of those checks (wrong role, no reason) writes
          no record at all, so "any refusal" was too strong. And
          outcome-unknown is reached only by a complete, parseable
          line whose outcome field is blank — a truncated/malformed
          line fails parsing and is dropped before it ever reaches an
          outcome, so "if truncated" named the wrong cause. This surface
          is now on TWO pages (Workspace included, umbrella#419/#554) —
          the same honesty bar applies at both, since Workspace is the
          more-visible one, not the less.
          dmfdeploy/dmfdeploy#555: on Workspace these three paragraphs sit
          behind the heading's ⓘ info disclosure (closed by default, same
          text), while Activity → History keeps them inline.
          dmfdeploy/dmfdeploy#419/#554: the third paragraph below is
          rewritten now that deploy/teardown DO get a confirmed outcome —
          the honesty gap moved from "never updated at all" to the
          narrower, still-real in-process limitation named explicitly
          below (a console restart mid-watch), per the operator ruling
          above: state it, don't just fix the common case and stay
          silent about the one that isn't.
          The staleness check
          itself (a stuck in_flight row ageing into "outcome unknown"
          once nothing could plausibly still be watching it — audit_
          events.py's own _age_stale_in_flight) depends on console-side
          state that could itself be unavailable (app.state.operations
          not populated), and that failure mode fails OPEN — skips aging
          rather than guessing — deliberately, but silently from this
          surface's own point of view; it was only ever logged
          server-side. A reader of THIS panel must be able to learn the
          limitation exists without reading a log — the same standard
          the sentences above it already meet — so it is named here too,
          as a standing caveat (this text does not vary per read; the
          console-restart caveat right before it is stated the identical
          way, for the identical reason). No new response field: the
          existing `reason`/`capped` fields either travel only with an
          empty-events failure shape (`reason`) or already mean something
          else entirely (`capped` -- the read may be truncated, a
          different claim), so extending either would either not fit or
          would misuse a field for a second, unrelated meaning; adding a
          third would be inventing a new seam this round was told not to
          build when an existing pattern (an always-present caveat
          sentence) already says the same thing. */}
      <p className="text-xs text-muted mt-1">
        For deploy and teardown, this lane records the request and any
        refusal after the role and reason checks, and now also
        confirms whether an accepted request's job later succeeded or
        failed, once the console's own watcher observes it reach a
        terminal state — resolved onto this same record. That watcher
        runs in-process on a single console replica: if the console
        restarts while a job is still being watched, the watch is lost
        and that row can keep reading "dispatched" indefinitely; if
        the watcher gives up without a clean read instead, the row
        reads "outcome unknown" — never a false success. That
        staleness check itself depends on the console's own internal
        operation tracking being available; when it isn't, a row can
        keep reading "dispatched" past the point it would otherwise
        have aged into "outcome unknown" too. Switch source
        carries a real succeeded or failed outcome immediately at
        dispatch, unlike deploy and teardown, but is subject to the
        same outcome-unknown case as any other record when its outcome
        field is blank. Coverage is bounded by the window stated
        above, not a guarantee of complete history.
      </p>
    </>
  )

  const heading = (
    <h2 className="text-lg font-semibold flex items-center gap-2">
      <History className="w-5 h-5 text-accent" />
      {title}
    </h2>
  )

  return (
    <div className="panel mb-6" data-testid="activity-panel">
      <div className="px-6 py-4 border-b border-panel flow-root">
        {explainer === 'disclosure' ? (
          <>
            {/* The heading floats so the icon-sized <summary> sits beside it
                on the same line while the paragraphs, once opened, run the
                panel's full width underneath — a flex row would indent the
                opened text by the heading's width. `flow-root` on the parent
                contains the float. */}
            <div className="float-left mr-2">{heading}</div>
            <details>
              <summary
                className="inline-flex h-7 w-7 items-center justify-center rounded align-top text-muted hover:text-text cursor-pointer select-none list-none [&::-webkit-details-marker]:hidden focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
              >
                <Info className="w-4 h-4" aria-hidden="true" />
                <span className="sr-only">About this record</span>
              </summary>
              {explainerParagraphs}
            </details>
          </>
        ) : (
          <>
            {heading}
            {explainerParagraphs}
          </>
        )}
      </div>
      <div className="divide-y divide-panel">
        {auditState.phase === 'loading' ? (
          <div className="px-6 py-8 text-center text-muted text-sm">Loading facility activity...</div>
        ) : (
          <>
            {auditState.phase !== 'ok' && (
              <div className="px-6 py-2 text-xs text-amber-300 bg-amber-500/10">
                {auditEventsEmptyCopy(auditState.phase)}
              </div>
            )}
            {auditState.phase === 'ok' && auditState.capped && (
              <div className="px-6 py-2 text-xs text-amber-300 bg-amber-500/10">{AUDIT_EVENTS_CAPPED_COPY}</div>
            )}
            {auditState.events.length === 0 ? (
              auditState.phase === 'ok' && (
                <div className="px-6 py-8 text-center text-muted text-sm">
                  {auditEventsEmptyCopy(auditState.phase)}
                </div>
              )
            ) : (
              auditState.events.map((event) => (
                // request_id alone is
                // NOT a per-row identity — an L3 preflight's own
                // capacity-skipped/capacity-override row shares its
                // request_id with that same request's later dispatched
                // row. Duplicate sibling keys make React reconciliation
                // unstable across this panel's refetch, which can
                // surface as a row rendering stale or swapped content —
                // demo-visible and easy to mistake for the DATA being
                // wrong. at_ns is Loki's own raw per-log-line timestamp
                // (unrounded, unlike `at`), a real distinguishing
                // identity for two rows sharing one request_id.
                <div key={`${event.request_id}-${event.at_ns}`} className="px-6 py-4 hover:bg-panel/30 transition">
                  <div className="flex items-start justify-between gap-4">
                    <div className="flex-1 min-w-0">
                      <h3 className="font-semibold text-sm">{eventTitle(event)}</h3>
                      <p className="text-xs text-muted mt-1">
                        {event.actor} ({event.role}) · “{event.reason}”
                      </p>
                      <AuditEventOutcomeBlock outcome={event.outcome} />
                    </div>
                    <div className="text-right text-xs text-muted shrink-0">
                      {event.at && new Date(event.at).toLocaleString()}
                    </div>
                  </div>
                </div>
              ))
            )}
          </>
        )}
      </div>
    </div>
  )
}
