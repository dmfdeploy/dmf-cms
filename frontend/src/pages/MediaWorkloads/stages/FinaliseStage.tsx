import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react'
import { Link } from 'react-router'
import { useIsMutating, useQueryClient } from '@tanstack/react-query'
import { Trash2 } from 'lucide-react'
import {
  _WATCHED_TERMINAL_STATES,
  catalogJobStatusQuery,
  isOperation,
  ACKNOWLEDGE_MUTATION_KEY,
  useAcknowledgeOperation,
  useCatalog,
  useOperationStatus,
  usePurgeWorkload,
  useTeardownCatalog,
} from '../../../api/hooks'
import { useActivityStore } from '../../../store/activity'
import ReasonConfirm from '../../../components/ReasonConfirm'
import ActionOutcome, { type Outcome } from '../../../components/ActionOutcome'
import AutomationInProgressNotice, {
  type AutomationRunningReadout,
} from '../../../components/AutomationInProgressNotice'
import type { CatalogEntry, MediaWorkload, Operation, SwitchSourceResult, UserIdentity } from '../../../api/types'
import type { StageActionId, StageState } from '../../../lib/workloadLifecycle'
import StageCard from './StageCard'
import { switchFailureText } from '../switchResultText'
import { JobStatusLine, OPERATION_LABEL, OperationStatusLine, operationFailureText, FailureLine } from './JobProgress'
import { settleQuery } from '../../../lib/queryState'
import { useGuardWrite } from '../../../lib/inventoryFreshness'
import { roleAtLeast } from '../../../lib/roles'
import {
  ACKNOWLEDGE_BUTTON,
  ACKNOWLEDGE_CONFIRM,
  ACKNOWLEDGE_DESCRIPTION,
  ACKNOWLEDGE_DONE,
  ACKNOWLEDGE_PENDING,
  ACKNOWLEDGED_OPERATION,
  BLOCKING_HEADING,
  BLOCKING_LABELS,
  acknowledgeFailureText,
  isAcknowledged,
  parseFacilityBusy,
} from '../../../lib/facilityBusyText'

/**
 * Finalise & Review — the teardown action, relocated from
 * pages/Catalog/index.tsx (useTeardownCatalog, the same ReasonConfirm
 * arming pattern) PLUS the review: the last teardown job's outcome, and
 * the last switch's structured DMF_L3_SWITCH_OUTCOME marker (surfaced
 * already, by the backend, as SwitchSourceResult.outcome/outcome_message —
 * dmf-runbooks 0.4.4 contract). No generated stats report — that's S4.
 *
 * Delete permanently (umbrella #347, operator ruling 2026-08-02) is a
 * SECOND, workload-level write alongside per-entry teardown — not another
 * FinaliseEntry, since it purges the whole workload's residue in one shot,
 * keyed by slug rather than catalog key. It tracks its own operation
 * independently of `track` (the per-entry teardown map): unlike teardown's
 * hand-off to raw job-id polling (JobStatusLine, catalog-key-scoped and
 * inapplicable to a workload-slug-keyed launch), the finalise-purge job
 * template is shared and this component watches the OPERATION itself all
 * the way to a real terminal state (useOperationStatus, umbrella #347's
 * widened stop condition) — job-success alone is never the completion
 * signal (Console Constitution Art. 1: the backend's own post-job source
 * re-read is the sole absence authority, and `purge_verified_at` on the
 * terminal Operation is that confirmation's timestamp).
 */
interface EntryTrack {
  jobId: number | null
  opId: string | null
  // dmfdeploy/dmfdeploy#390: the SAME identity `opId` was created with,
  // but — unlike `opId` — NEVER cleared to null on the operation->job
  // hand-off (onOpLaunched below). `opId`/`jobId` decide which status
  // line currently drives onTerminal/onComplete (OperationStatusLine vs
  // JobStatusLine, mutually exclusive by design); `progressOpId` is
  // orthogonal to that and exists purely to keep feeding
  // AutomationInProgressNotice's elapsed clock + progress step for the
  // WHOLE in-flight window, not just the pre-handoff slice of it. Cleared
  // back to null only when the entry returns to EMPTY_TRACK (teardown
  // fully resolved, one way or another).
  progressOpId: string | null
}

const EMPTY_TRACK: EntryTrack = { jobId: null, opId: null, progressOpId: null }

// umbrella #347 / #407: DERIVED from hooks.ts's own _WATCHED_TERMINAL_STATES
// — the terminal set useOperationStatus itself stops polling a purge
// operation at — rather than a second hand-maintained copy (a hand copy is
// exactly how #407 drifted: failed_rollback_required and
// rollback_incomplete were watched but missing here, so a purge settling at
// either one stopped polling with no update ever going to arrive, while
// this effect's OLD literal list never fired either — busy forever, no
// escape). 'error' is added back in as the one genuine extra member:
// useOperationStatus stops polling on 'error' too, via its own separate
// `if (data.state === 'error') return false` check ABOVE the
// _WATCHED_TERMINAL_STATES.includes check, so it's not itself a member of
// that list — but it IS a state polling stops at, so it belongs in the
// union here. (The OTHER thing useOperationStatus stops polling at — a
// plain 'launch' operation reaching 'launched' — does not apply to a
// finalise-purge operation, whose action is never 'launch'.)
const PURGE_LABEL = 'Delete permanently'
const PURGE_TERMINAL_STATES: Operation['state'][] = [..._WATCHED_TERMINAL_STATES, 'error']

export type FinaliseLastJob = { entryKey: string; jobId: number; status: string; projectUpdateFailed?: boolean }
export type FinaliseLastOpOutcome = { entryKey: string; operation: Operation; projectUpdateFailed?: boolean }

export default function FinaliseStage({
  workload,
  state,
  actions,
  onBusyChange,
  lastSwitchResult,
  onJobStart,
  user,
  runningReadout,
  lastJob,
  setLastJob,
  lastOpOutcome,
  setLastOpOutcome,
  awaitingKeys,
  setAwaitingKeys,
}: {
  workload: MediaWorkload
  state: StageState
  actions: StageActionId[]
  onBusyChange: (busy: boolean) => void
  lastSwitchResult: SwitchSourceResult | null
  /**
   * Called synchronously in the same event that fires the teardown mutation
   * — see ConfigureStage's identical note (umbrella #347 WO-D1 spec A).
   */
  onJobStart: () => void
  /**
   * Audit identity for the actor/role fields below — umbrella #378:
   * this used to be this component's OWN useCurrentUser() call,
   * but that made FinaliseStage a SECOND subscriber to the ['user'] query,
   * first mounting only when the operator navigates here — which, once
   * WorkloadWizard started gating the purge affordance on that query's own
   * isFetching (378b), meant simply arriving at this stage could trigger a
   * background identity refetch that withdrew the very control the operator
   * just navigated to use. WorkloadWizard already holds the identical read
   * for that gate; threaded through here instead of a second subscription,
   * same discipline as membersDataTrustworthy above it.
   */
  user: UserIdentity | undefined
  /**
   * dmfdeploy/dmfdeploy#390 (tail-coverage running count) — the SAME
   * running/total/trustworthy triple LifecycleStrip's own "N of M running"
   * readout already shows elsewhere on this page, computed by the parent
   * from `workload.instances` (`lib/workloadLifecycle.ts`'s
   * `runningReadoutFromInstances` + `isGroupedReadTrustworthy`) rather
   * than a second subscription/derivation here — same discipline as
   * `user` above. Threaded down into FinaliseEntry, which decides WHEN
   * (only once its own operation's progress step reaches "finalising",
   * the last token in the teardown vocabulary) to actually hand it to
   * AutomationInProgressNotice; this component does no gating of its own.
   */
  runningReadout: AutomationRunningReadout
  /** The last finished job and the last teardown outcome; held by the parent so they outlive this step. */
  lastJob: FinaliseLastJob | null
  setLastJob: Dispatch<SetStateAction<FinaliseLastJob | null>>
  lastOpOutcome: FinaliseLastOpOutcome | null
  setLastOpOutcome: Dispatch<SetStateAction<FinaliseLastOpOutcome | null>>
  /** Entries awaiting inventory confirmation; held with the outcome so both outlive this step. */
  awaitingKeys: string[]
  setAwaitingKeys: Dispatch<SetStateAction<string[]>>
}) {
  // `awaitingKeys` are the entries whose teardown job finished but whose
  // inventory record may still read `active`: while any does, the catalog is
  // polled (see useCatalog). Each key is tracked on its own, so a later
  // teardown of another entry never releases it. The parent holds it.
  // `catalogFailed` threaded into
  // the absence claim below — see ProvisionStage.tsx's identical fix for
  // the full reasoning (same shared PlanStage/CreateWorkload precedent).
  //
  // (umbrella #385) retrofitted onto settleQuery.
  const { data: catalogData, loading: catalogLoading, failed: catalogFailed } = settleQuery(useCatalog({ awaitingTeardown: awaitingKeys }))
  const guardWrite = useGuardWrite()
  const teardownMutation = useTeardownCatalog()
  const purgeMutation = usePurgeWorkload()
  const recordAwxWrite = useActivityStore((s) => s.recordAwxWrite)
  const queryClient = useQueryClient()

  const [track, setTrack] = useState<Record<string, EntryTrack>>({})
  // umbrella #403: a teardown tracked by OPERATION id (the async path — see
  // handleTeardown below) used to have no way back OUT of `track` unless the
  // transient `launched` state was actually observed, because neither
  // onOpLaunched nor onOpError fires on the operation's real terminal states
  // (run_complete, run_failed, ...). A watched action (teardown is one) keeps
  // running right past `launched` toward one of those regardless — so a
  // missed poll tick left `track[key].opId` set forever: `busy` never fell,
  // and the "job in progress" banner never cleared, with no self-recovery
  // short of a remount. `lastOpOutcome` is this path's own review record —
  // same idea as `purgeReview` below, kept separate because it can name a
  // DIFFERENT entry than the last completed job.

  const [purgeArming, setPurgeArming] = useState(false)
  const [purgeOutcome, setPurgeOutcome] = useState<Outcome | null>(null)
  const [purgeConfirmText, setPurgeConfirmText] = useState('')
  const [purgeOpId, setPurgeOpId] = useState<string | null>(null)
  const [purgeReview, setPurgeReview] = useState<Operation | null>(null)
  // (umbrella #385) The third direct
  // (non-JobProgress) poller in this file — `data` alone used to drive the
  // inline "— {state}" text below with no notice when a settled failed
  // refetch retained the last-observed state.
  const { data: purgeOp, failed: purgeOpFailed } = settleQuery(useOperationStatus(purgeOpId))

  // Read at call time inside the stable callback below (see
  // statusCallbackFor), never captured at render time — track changes
  // independently of the poll tick that reports a status.
  const trackRef = useRef(track)
  trackRef.current = track

  // Bail out to the SAME object when nothing changed (load-bearing, not
  // cosmetic — see ConfigureStage's identical note): JobStatusLine's effect
  // depends on onStatusChange's identity, so an unconditional new object
  // here would re-render this component every poll tick even when the
  // status hasn't moved, recreating the callback and re-firing the effect
  // in a tight loop.
  const setLastJobIfChanged = useCallback(
    (next: FinaliseLastJob) => {
      setLastJob((prev) =>
        prev &&
        prev.entryKey === next.entryKey &&
        prev.jobId === next.jobId &&
        prev.status === next.status &&
        prev.projectUpdateFailed === next.projectUpdateFailed
          ? prev
          : next,
      )
    },
    [setLastJob],
  )

  // A STABLE callback per catalog entry (cached across renders) — the same
  // infinite-loop defence as ConfigureStage's pendingCallbackFor, applied to
  // JobStatusLine's onStatusChange instead of the switch control's pending
  // flag.
  const statusCallbacks = useRef(new Map<string, (status: string, projectUpdateFailed?: boolean) => void>())
  const statusCallbackFor = useCallback(
    (entryKey: string) => {
      let cb = statusCallbacks.current.get(entryKey)
      if (!cb) {
        cb = (status: string, projectUpdateFailed?: boolean) => {
          const jobId = trackRef.current[entryKey]?.jobId
          if (jobId != null) setLastJobIfChanged({ entryKey, jobId, status, projectUpdateFailed })
        }
        statusCallbacks.current.set(entryKey, cb)
      }
      return cb
    },
    [setLastJobIfChanged],
  )


  const functionKeys = workload.functions.map((f) => f.function_key)
  // #344: aggregated through the workload's CURRENT function keys, not
  // Object.values(track) — see ProvisionStage's identical note
  // (FinaliseStage.tsx:104-107 pre-fix). No pruning effect: a departed key's
  // track value is simply never read again.
  const activeTrack = (t: EntryTrack | undefined) => t != null && (t.jobId !== null || t.opId !== null)
  // umbrella #432 G6: split out so the Review panel below can name WHICH of
  // the two is running, using the exact same facts `busy` already OR's
  // together — not a second, independently-computed answer.
  const teardownBusy = teardownMutation.isPending || functionKeys.some((key) => activeTrack(track[key]))
  const purgeBusy = purgeMutation.isPending || purgeOpId !== null
  const busy = teardownBusy || purgeBusy
  useEffect(() => onBusyChange(busy), [busy, onBusyChange])

  // umbrella #347: once the tracked purge operation reaches a REAL terminal
  // state (never just "launched" — see useOperationStatus's own widened
  // stop condition), close the loop at the point of action (Art. 2): stop
  // tracking it, keep its final shape for the Review section below, and
  // invalidate the SAME two query keys teardown's own completion does. The
  // refreshed grouped read no longer listing this workload IS the absence
  // claim (Art. 1) — this effect only reacts to the operation's own
  // terminal state, it never asserts absence itself.
  useEffect(() => {
    if (!purgeOp || !PURGE_TERMINAL_STATES.includes(purgeOp.state)) return
    setPurgeReview(purgeOp)
    setPurgeOpId(null)
    void queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })
    void queryClient.invalidateQueries({ queryKey: ['catalog'] })
  }, [purgeOp, queryClient])

  const entries = (catalogData?.entries ?? []).filter((e) => functionKeys.includes(e.key))

  // A key leaves the list the moment its own entry stops reporting as active.
  // Clearing the key then, not just hiding the text, keeps a later redeploy of
  // the same entry from reading as a teardown still unconfirmed.
  const stillActive = (key: string) =>
    catalogData?.entries.some((e) => e.key === key && e.lifecycle === 'active') ?? false
  const isAwaitingInventory = (key: string) => awaitingKeys.includes(key) && stillActive(key)
  const awaitingLine = (key: string) => (
    <p className="text-muted">
      The teardown job for <span className="font-mono">{key}</span> finished.
      Waiting for the inventory to confirm.
    </p>
  )
  useEffect(() => {
    if (!catalogData) return
    setAwaitingKeys((prev) => {
      const next = prev.filter((key) => catalogData.entries.some((e) => e.key === key && e.lifecycle === 'active'))
      return next.length === prev.length ? prev : next
    })
  }, [catalogData, awaitingKeys])

  const allowed = actions.includes('tear-down')
  const purgeAllowed = actions.includes('delete-permanently')

  // umbrella #386 / WP-3 spec B2: THROWS on failure, deliberately — see
  // ProvisionStage.tsx's identical handleDeploy note. This is FinaliseEntry's
  // own copy of the exact same onConfirm-then-close shape ProvisionEntry had,
  // and the sweep the umbrella issue calls for found it here too.
  const handleTeardown = async (entry: CatalogEntry, reason: string) => {
    guardWrite()
    onJobStart()
    setLastJob(null)
    setLastOpOutcome(null)
    const result = await teardownMutation.mutateAsync({ key: entry.key, reason })
    recordAwxWrite({
      request_id: result.request_id ?? '',
      action: 'teardown',
      target: entry.key,
      reason,
      actor: user?.subject ?? 'unknown',
      role: user?.role ?? 'unknown',
      outcome: isOperation(result) ? 'dispatched' : result.status,
    })
    setTrack((prev) => ({
      ...prev,
      [entry.key]: isOperation(result)
        ? { jobId: null, opId: result.operation_id, progressOpId: result.operation_id }
        : { jobId: result.job_id, opId: null, progressOpId: null },
    }))
  }

  const handleJobComplete = (key: string, jobStatus: string) => {
    setTrack((prev) => ({ ...prev, [key]: EMPTY_TRACK }))
    // A finished job is the same news as a `run_complete` operation: the
    // inventory still has to confirm it. A failed job releases only its own
    // entry.
    setAwaitingKeys((prev) => {
      const others = prev.filter((k) => k !== key)
      return jobStatus === 'successful' ? [...others, key] : others
    })
    void queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })
    void queryClient.invalidateQueries({ queryKey: ['catalog'] })
  }

  // umbrella #403: OperationStatusLine's onTerminal — the operation reached
  // a REAL terminal state without ever being observed at `launched`, so the
  // job-id hand-off (handleJobComplete's own path) never happened. Clearing
  // `track` here is what lets `busy` finally fall; recording the outcome is
  // what keeps Art. 1 intact — a failed teardown must read as failed, not
  // silently join the same "cleared" state a success does (mirrors
  // PURGE_TERMINAL_STATES / setPurgeReview above, the same shape for the
  // same reason).
  const handleOpTerminal = (key: string, operation: Operation) => {
    setTrack((prev) => ({ ...prev, [key]: EMPTY_TRACK }))
    setLastOpOutcome({ entryKey: key, operation })
    // A failed run keeps its job: read it once to learn whether the project
    // update failed. A failed read leaves the generic failure as it is.
    if (operation.state === 'run_failed' && operation.job_id != null && !isAcknowledged(operation)) {
      queryClient
        .fetchQuery({ ...catalogJobStatusQuery(key, operation.job_id), retry: false })
        .then((job) => {
          if (job.status !== 'failed' || !job.project_update_failed) return
          setLastOpOutcome((prev) =>
            prev?.operation.operation_id === operation.operation_id ? { ...prev, projectUpdateFailed: true } : prev,
          )
        })
        .catch(() => {})
    }
    // Only this entry's own outcome changes its own pending state.
    setAwaitingKeys((prev) => {
      const others = prev.filter((k) => k !== key)
      return operation.state === 'run_complete' ? [...others, key] : others
    })
    void queryClient.invalidateQueries({ queryKey: ['media-workloads-grouped'] })
    void queryClient.invalidateQueries({ queryKey: ['catalog'] })
  }

  const handlePurge = async (reason: string) => {
    try {
      guardWrite()
    } catch {
      return
    }
    onJobStart()
    setPurgeOutcome(null)
    try {
      const result = await purgeMutation.mutateAsync({ slug: workload.slug, confirm: purgeConfirmText, reason })
      recordAwxWrite({
        request_id: result.request_id ?? '',
        action: 'finalise-purge',
        target: workload.slug,
        reason,
        actor: user?.subject ?? 'unknown',
        role: user?.role ?? 'unknown',
        outcome: 'dispatched',
      })
      setPurgeOpId(result.operation_id)
      setPurgeArming(false)
      setPurgeConfirmText('')
    } catch (e) {
      setPurgeOutcome({ label: PURGE_LABEL, error: e })
    }
  }

  return (
    <StageCard label="Finalise & Review" state={state}>
      <div className="space-y-4">
        <div>
          <h3 className="text-xs uppercase tracking-wide text-muted">Teardown</h3>
          {state === 'not-applicable' ? (
            <p className="mt-1 text-muted">Nothing is running yet, so there is nothing to tear down.</p>
          ) : entries.length === 0 ? (
            <p className={`mt-1 ${catalogFailed ? 'text-amber-200/80' : 'text-muted'}`}>
              {catalogLoading
                ? 'Loading template information…'
                : catalogFailed
                  ? "The catalog couldn't be read right now, so this workload's templates can't be listed. Reload the page to try the read again."
                  : "No catalog templates matched this workload's functions."}
            </p>
          ) : (
            <div className="mt-2 space-y-3">
              {entries.map((entry) => {
                const entryTrack = track[entry.key] ?? EMPTY_TRACK
                return (
                  <FinaliseEntry
                    key={entry.key}
                    entry={entry}
                    allowed={allowed}
                    track={entryTrack}
                    awaitingInventory={isAwaitingInventory(entry.key)}
                    isTearingDown={teardownMutation.isPending && teardownMutation.variables?.key === entry.key}
                    teardownError={teardownMutation.variables?.key === entry.key ? teardownMutation.error : null}
                    canAcknowledge={roleAtLeast(user?.role, 'admin')}
                    onTeardownErrorCleared={() => teardownMutation.reset()}
                    onTeardown={(reason) => handleTeardown(entry, reason)}
                    onOpLaunched={(jobId) =>
                      setTrack((prev) => ({
                        ...prev,
                        // dmfdeploy/dmfdeploy#390: progressOpId carried
                        // forward from whatever it already was — see its
                        // own field comment on EntryTrack for why this
                        // hand-off must NOT clear it the way opId does.
                        [entry.key]: { jobId, opId: null, progressOpId: prev[entry.key]?.progressOpId ?? null },
                      }))
                    }
                    onOpError={(operation) => handleOpTerminal(entry.key, operation)}
                    onOpTerminal={(operation) => handleOpTerminal(entry.key, operation)}
                    onStatusChange={statusCallbackFor(entry.key)}
                    onJobComplete={(status) => handleJobComplete(entry.key, status)}
                    runningReadout={runningReadout}
                  />
                )
              })}
            </div>
          )}
        </div>

        <div className="border-t border-white/5 pt-3">
          <h3 className="text-xs uppercase tracking-wide text-muted">{PURGE_LABEL}</h3>
          {/* While the form is open, ReasonConfirm shows the same failure itself. */}
          {purgeOutcome && !purgeArming && <ActionOutcome outcome={purgeOutcome} onDismiss={() => setPurgeOutcome(null)} />}
          {purgeOpId != null ? (
            <div className="mt-2 text-xs">
              <p className="text-muted">
                Deleting <span className="font-mono">{workload.slug}</span> permanently…
              </p>
              {/* umbrella #499: this used to read "op 1a2b3c4d... —
                  waking" — the operation id and the raw Operation['state']
                  word, both at default level. Art. 3 puts job ids and
                  internal state at expert, not default. The default-level
                  line below now says the SAME fact OPERATION_LABEL already
                  translates it to everywhere else on this stage (per-entry
                  teardown's OperationStatusLine); the raw id/state pair
                  moves into "System details", the same disclosure every
                  other expert-tier readout on this page already uses. */}
              <p className="mt-1 text-muted">
                {purgeOp
                  ? OPERATION_LABEL[purgeOp.state]
                  : purgeOpFailed
                    ? 'Could not query status'
                    : 'Querying status…'}
              </p>
              <details className="mt-1 text-muted">
                <summary className="cursor-pointer select-none opacity-80 hover:opacity-100">
                  System details
                </summary>
                <p className="mt-1 pl-4 font-mono">
                  op {purgeOpId.slice(0, 8)}...{purgeOp ? ` · ${purgeOp.state}` : ''}
                </p>
              </details>
              {purgeOpFailed && (
                <p className="mt-1 text-amber-300">
                  {purgeOp
                    ? 'Could not confirm the latest status — showing the last read, retrying automatically.'
                    : 'Could not query the delete status — retrying automatically.'}
                </p>
              )}
            </div>
          ) : purgeArming ? (
            // umbrella #392: checked BEFORE purgeAllowed, mirroring
            // FinaliseEntry's teardown panel below (arming alone keeps
            // ReasonConfirm mounted) and ConfigureStage's InstanceSwitchControl
            // (own docstring: "allowed gates only the INITIAL button — once
            // armed, ... not the module's stageActions() gate"). purgeAllowed
            // is fed by membersDataTrustworthy/purgeAuthorized, both of which
            // fail closed on their query's isFetching and so flip false for
            // the duration of every background poll even when nothing real
            // changed. Gating the ARMED form on it (the old order) unmounted
            // ReasonConfirm on every poll tick, silently wiping the operator's
            // typed reason (ReasonConfirm's own local state) — a narrower
            // instance of the same "transient read treated as a durable
            // change" bug #392 fixes at the wizard level. The server remains
            // the actual authorization boundary (see purgeAuthorized's own
            // docstring); staying armed through a stale instant is not a new
            // trust the client is extending, since handlePurge below only
            // ever dispatches to that same server-checked endpoint.
            <div className="mt-2">
              <ReasonConfirm
                variant="danger"
                title={`Delete ${workload.name} permanently?`}
                description="Removes this workload's residual catalog records from the source of truth via the finalise-purge automation. The entry stops existing — there is no rollback."
                confirmLabel={PURGE_LABEL}
                pendingLabel="Deleting…"
                pending={purgeMutation.isPending}
                error={purgeMutation.isError ? purgeMutation.error : undefined}
                extraField={{
                  label: 'Type the workload slug to confirm',
                  placeholder: workload.slug,
                  value: purgeConfirmText,
                  onChange: setPurgeConfirmText,
                  invalid: purgeConfirmText !== workload.slug,
                  invalidHint: `Type "${workload.slug}" exactly to confirm — this cannot be undone.`,
                }}
                onConfirm={(reason) => handlePurge(reason)}
                onCancel={() => {
                  setPurgeArming(false)
                  setPurgeConfirmText('')
                }}
              />
            </div>
          ) : purgeAllowed ? (
            // 🗑 is an emoji-presentation
            // glyph — it renders in the emoji font's own colours and ignores
            // `text-white`, so it read muddy on the red-600 fill (unlike ⏏/▶
            // elsewhere, which are text-presentation and DO inherit
            // currentColor). Swapped for lucide-react's Trash2 (already a
            // dependency, already used in Badge.tsx/NotificationBell.tsx),
            // which renders as an SVG stroke inheriting currentColor — a
            // real white icon on this button, not a second colour to manage.
            <button className="btn btn-danger btn-sm mt-2 inline-flex items-center gap-1.5" onClick={() => setPurgeArming(true)}>
              <Trash2 className="h-4 w-4" aria-hidden="true" />
              {PURGE_LABEL}
            </button>
          ) : (
            <p className="mt-1 text-muted">
              {state === 'not-applicable'
                ? 'Nothing is running yet, so there is nothing to finalise.'
                : "Delete permanently isn't currently offered — see the rail state above."}
            </p>
          )}
        </div>

        <div className="border-t border-white/5 pt-3">
          <h3 className="text-xs uppercase tracking-wide text-muted">Review</h3>
          {/* umbrella #432 G6: this used to claim nothing had run whenever
              lastJob/lastSwitchResult/purgeReview/lastOpOutcome were all
              still empty — true right up until a teardown or delete is
              ARMED AND CONFIRMED, at which point it stays empty for as long
              as the job is in flight (those four only populate on a
              terminal outcome), so the panel kept asserting silence while
              one was genuinely running. `busy` is the SAME fact
              onBusyChange already reports to the rest of the screen above
              (Previous/Next/View live/the rail), not a second answer
              computed here. */}
          {busy ? (
            <p className="mt-1 text-muted">
              {/* umbrella #432 G2 ruling: bare "is in progress" — every
                  other string in this sweep uses that exact form; "currently
                  in progress" would be the one variant. */}
              {purgeBusy ? 'A delete is in progress.' : 'A teardown is in progress.'}
            </p>
          ) : !lastJob && !lastSwitchResult && !purgeReview && !lastOpOutcome ? (
            <p className="mt-1 text-muted">No actions from this step to show.</p>
          ) : (
            <div className="mt-1 space-y-2">
              {lastJob && (
                <p className="text-xs text-muted">
                  Last job: <span className="font-mono">#{lastJob.jobId}</span> ({lastJob.entryKey}) —{' '}
                  {lastJob.status}
                </p>
              )}
              {lastJob?.status === 'failed' && lastJob.projectUpdateFailed && (
                <p className="text-xs text-amber-300">
                  A required automation update failed. Check the automation service before trying again.
                </p>
              )}
              {lastOpOutcome && (
                <div className="text-xs">
                  {lastOpOutcome.operation.state === 'run_complete' && isAwaitingInventory(lastOpOutcome.entryKey) ? (
                    awaitingLine(lastOpOutcome.entryKey)
                  ) : lastOpOutcome.operation.state === 'run_complete' ? (
                    <p className="text-green-400">
                      Teardown of <span className="font-mono">{lastOpOutcome.entryKey}</span> completed.
                    </p>
                  ) : (
                    // Art. 8, same as purgeReview below: whatever the backend
                    // actually recorded, never a fake success.
                    <p className="text-red-300">
                      {isAcknowledged(lastOpOutcome.operation) ? (
                        ACKNOWLEDGED_OPERATION
                      ) : (
                        <FailureLine
                          label={<>Teardown of <span className="font-mono">{lastOpOutcome.entryKey}</span></>}
                          failure={operationFailureText(lastOpOutcome.operation)}
                        />
                      )}
                    </p>
                  )}
                  {lastOpOutcome.projectUpdateFailed && (
                    <p className="text-amber-300">
                      A required automation update failed. Check the automation service before trying again.
                    </p>
                  )}
                </div>
              )}
              {/* The last operation outcome renders its own waiting line;
                  any other entry still waiting on the inventory, including
                  one that finished through the job-id path, keeps its own. */}
              {awaitingKeys
                .filter(
                  (key) =>
                    !(lastOpOutcome?.entryKey === key && lastOpOutcome.operation.state === 'run_complete') &&
                    isAwaitingInventory(key),
                )
                .map((key) => (
                  <div key={key} className="text-xs">
                    {awaitingLine(key)}
                  </div>
                ))}
              {lastSwitchResult && (
                <div className="text-xs">
                  <p className="text-muted">
                    Last switch outcome:{' '}
                    <span className={lastSwitchResult.status === 'active' ? 'text-green-400' : 'text-red-300'}>
                      {lastSwitchResult.status === 'active'
                        ? (lastSwitchResult.outcome_message ?? 'Switch completed.')
                        : switchFailureText(lastSwitchResult)}
                    </span>
                  </p>
                  <details className="mt-1 text-muted">
                    <summary className="cursor-pointer select-none opacity-80 hover:opacity-100">System details</summary>
                    <p className="mt-1 pl-4 font-mono">
                      request {lastSwitchResult.request_id}
                      {lastSwitchResult.outcome ? ` · ${lastSwitchResult.outcome}` : ''}
                    </p>
                  </details>
                </div>
              )}
              {purgeReview && (
                <div className="text-xs">
                  {purgeReview.state === 'run_complete' ? (
                    <>
                      <p className="text-green-400">
                        Deleted permanently — confirmed absent by a fresh source read.
                      </p>
                      {purgeReview.purge_verified_at && (
                        <p className="mt-1 font-mono text-muted">
                          verified {purgeReview.purge_verified_at}
                        </p>
                      )}
                    </>
                  ) : (
                    <>
                      {/* Art. 8, honestly: whatever the backend actually recorded —
                          never a fake success, never "retrying". */}
                      <p className="text-red-300">
                        Delete permanently did not complete —{' '}
                        {purgeReview.error ?? purgeReview.l3_outcome ?? purgeReview.state}
                      </p>
                      <p className="mt-1 font-mono text-muted">request {purgeReview.request_id}</p>
                    </>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </StageCard>
  )
}

// A blocker the acknowledge route accepts (backend DIRTY_STATES).
const DIRTY_BLOCKER_STATES = ['failed_rollback_required', 'rollback_incomplete', 'run_status_unknown']

function FinaliseEntry({
  entry,
  allowed,
  track,
  awaitingInventory,
  isTearingDown,
  teardownError,
  canAcknowledge,
  onTeardownErrorCleared,
  onTeardown,
  onOpLaunched,
  onOpError,
  onOpTerminal,
  onStatusChange,
  onJobComplete,
  runningReadout,
}: {
  entry: CatalogEntry
  allowed: boolean
  track: EntryTrack
  // The teardown job finished but the inventory still lists the entry as
  // active, so offering Teardown again would act on a stale record.
  awaitingInventory: boolean
  isTearingDown: boolean
  teardownError: unknown
  // Effective role is admin: the acknowledge route's own floor.
  canAcknowledge: boolean
  onTeardownErrorCleared: () => void
  onTeardown: (reason: string) => Promise<void>
  onOpLaunched: (jobId: number) => void
  onOpError: (operation: Operation) => void
  onOpTerminal: (operation: Operation) => void
  onStatusChange: (status: string, projectUpdateFailed?: boolean) => void
  onJobComplete: (status: string) => void
  runningReadout: AutomationRunningReadout
}) {
  const [arming, setArming] = useState(false)
  // The id of the blocker the open acknowledge panel targets.
  const [acknowledgingId, setAcknowledgingId] = useState<string | null>(null)
  const [acknowledged, setAcknowledged] = useState(false)
  const acknowledgeMutation = useAcknowledgeOperation()
  const acknowledging = useIsMutating({ mutationKey: ACKNOWLEDGE_MUTATION_KEY }) > 0
  const busy = parseFacilityBusy(teardownError)
  const blocker = busy?.blocking_operation
  // Read when the acknowledge answers: its closure holds the render it started in.
  const blockerIdRef = useRef(blocker?.operation_id)
  blockerIdRef.current = blocker?.operation_id
  const canAcknowledgeBlocker = canAcknowledge && !!blocker && DIRTY_BLOCKER_STATES.includes(blocker.state)
  if (acknowledgingId !== null && !(arming && canAcknowledgeBlocker && blocker.operation_id === acknowledgingId)) {
    setAcknowledgingId(null)
  }
  const inFlight = track.jobId !== null || track.opId !== null
  // dmfdeploy/dmfdeploy#390: SEPARATE, independent subscription to the
  // SAME query OperationStatusLine below already polls while track.opId is
  // set (react-query dedupes by query key — no second network cycle) — see
  // EntryTrack.progressOpId's own comment for why this reads that field,
  // not track.opId, to survive the operation->job hand-off.
  const { data: progressOperation, failed: progressReadFailed } = settleQuery(
    useOperationStatus(track.progressOpId),
  )
  // Tail-coverage handoff (operator ruling): only once THIS teardown's own
  // progress has reached "finalising" — the last token in the teardown
  // vocabulary (dmf-cms main.py's _L3_MILESTONE_ORDER) — does the running
  // count take over from the frozen step phrase. Computed here, not inside
  // AutomationInProgressNotice, because only this call site knows which
  // token is "last" for its own action.
  const inTail = progressOperation?.progress_step === 'finalising'
  // A REAL guard, not
  // an emergent property of "callers stop rendering the notice once
  // resolved" — that claim was contradicted by the code. `inFlight`
  // (above) is driven by track.jobId/opId, and JobStatusLine's own
  // onComplete hand-off is DELIBERATELY paced (2s, "long enough to read
  // the outcome" — see JobProgress.tsx), so a terminal job id can sit in
  // `track` — and therefore this notice can still be mounted — for a
  // real window after the underlying run has actually concluded. This
  // component's OWN operation poll (progressOperation, via
  // track.progressOpId, which — unlike track.opId — survives that exact
  // handoff) already knows independently whether the run is genuinely
  // done. G4 is specifically about the RUNNING COUNT never sitting next
  // to a result — never the whole notice — so only runningReadout is
  // gated on it below, not `inFlight`/the notice's own visibility.
  const progressOperationResolved =
    progressOperation != null &&
    (progressOperation.state === 'error' || _WATCHED_TERMINAL_STATES.includes(progressOperation.state))

  return (
    <div className="border-t border-white/5 pt-3 first:border-t-0 first:pt-0">
      <div className="flex items-center justify-between gap-3">
        <div>
          <div className="font-medium text-text">{entry.display_name}</div>
        </div>
        {/* Never a disabled button — see ProvisionStage's identical note.
            umbrella #432 §D2 REVERSAL (operator, live on 0.27.1: "the
            teardown button is still not very readable with the nearblack
            and red combination"). btn-danger-outline (a red-on-near-black
            OUTLINE, 6.65:1 by the WCAG formula) measured as compliant but
            read as barely-there — WCAG 2.x contrast is luminance-only, and
            red carries the smallest luminance weight of the three channels
            (0.2126 vs green's 0.7152), so the edge a human perceives there
            is almost purely chromatic, a property the formula does not
            model. Reinstating the operator's original call ("keep colour
            design same as the permanently delete"): filled btn-danger, same
            as Delete permanently below.

            THE TWO-TIER DISTINCTION MOVES, IT DOESN'T DISAPPEAR: colour now
            carries ONE fact for both these controls (this destroys
            something), and FRICTION carries reversibility — this control
            stays reason-only; Delete permanently below is the one gated on
            typing the exact slug, because it alone has no rollback path.
            Two channels, one job each, rather than one subtle colour
            difference trying to encode both (which is also what
            btn-danger-outline vs btn-secondary encoded no better before
            §D2 — visually identical to "← Previous"). */}
        {allowed && !inFlight && !awaitingInventory && entry.lifecycle === 'active' && !arming && (
          <button className="btn btn-danger btn-sm shrink-0" onClick={() => { setAcknowledged(false); setArming(true) }}>
            ⏏ Teardown
          </button>
        )}
      </div>

      {entry.lifecycle !== 'active' && !inFlight && (
        <p className="mt-1 text-xs text-muted">Not currently deployed.</p>
      )}
      {entry.lifecycle === 'active' && !allowed && !inFlight && (
        <p className="mt-1 text-xs text-muted">
          Finalise &amp; Review isn&apos;t currently offering to tear this down — see the
          rail state above.
        </p>
      )}

      {acknowledged && !arming && <p className="mt-1 text-xs text-green-400">{ACKNOWLEDGE_DONE}</p>}

      {arming && (
        <div className="mt-2">
          {busy && (
            <div className="mb-2 space-y-1 text-sm">
              <p className="text-red-300">{busy.message}</p>
              {busy.message_detail && <p className="text-muted">{busy.message_detail}</p>}
              {blocker && (
                <div>
                  <div className="font-medium text-text">{BLOCKING_HEADING}</div>
                  <dl className="text-muted">
                    <dt className="inline">{BLOCKING_LABELS.action}: </dt><dd className="inline">{blocker.action}</dd>{' · '}
                    <dt className="inline">{BLOCKING_LABELS.target}: </dt><dd className="inline">{blocker.target}</dd>{' · '}
                    <dt className="inline">{BLOCKING_LABELS.state}: </dt><dd className="inline">{OPERATION_LABEL[blocker.state]}</dd>{' · '}
                    <dt className="inline">{BLOCKING_LABELS.id}: </dt><dd className="inline font-mono">{blocker.operation_id}</dd>
                  </dl>
                  {canAcknowledgeBlocker && acknowledgingId !== blocker.operation_id && (
                    <button className="btn btn-secondary btn-sm mt-1" onClick={() => { acknowledgeMutation.reset(); setAcknowledgingId(blocker.operation_id) }}>
                      {ACKNOWLEDGE_BUTTON}
                    </button>
                  )}
                </div>
              )}
              {canAcknowledgeBlocker && acknowledgingId === blocker.operation_id && (
                <ReasonConfirm
                  title={ACKNOWLEDGE_BUTTON}
                  description={ACKNOWLEDGE_DESCRIPTION}
                  confirmLabel={ACKNOWLEDGE_CONFIRM}
                  pendingLabel={ACKNOWLEDGE_PENDING}
                  pending={acknowledgeMutation.isPending}
                  error={acknowledgeMutation.error}
                  errorMessage={acknowledgeMutation.error ? acknowledgeFailureText(acknowledgeMutation.error) : undefined}
                  onConfirm={(reason) => {
                    acknowledgeMutation.mutate(
                      { operationId: blocker.operation_id, reason },
                      {
                        onSuccess: (_, { operationId }) => {
                          setAcknowledgingId(null)
                          if (blockerIdRef.current !== operationId) return
                          setArming(false)
                          setAcknowledged(true)
                          onTeardownErrorCleared()
                        },
                      },
                    )
                  }}
                  onCancel={() => setAcknowledgingId(null)}
                />
              )}
            </div>
          )}
          <ReasonConfirm
            title={`Teardown ${entry.display_name}?`}
            description="Finalises this media function via its AWX teardown template. The action is operator-gated, and the console tries to write your reason to the activity log."
            confirmLabel="Confirm teardown"
            pendingLabel={acknowledging ? ACKNOWLEDGE_PENDING : 'Tearing down…'}
            pending={isTearingDown || acknowledging}
            error={busy ? null : teardownError}
            onConfirm={(reason) => {
              // umbrella #386 / WP-3 spec B2: close ONLY on success — see
              // ProvisionEntry's identical note. Staying armed on rejection
              // keeps ReasonConfirm's own error paragraph on screen.
              void (async () => {
                try {
                  await onTeardown(reason)
                  setArming(false)
                } catch {
                  // Stay armed — teardownError renders the failure here.
                }
              })()
            }}
            onCancel={() => setArming(false)}
          />
        </div>
      )}

      {/* umbrella #432: teardown needs a large friendly message saying it takes a while. The
          provision path got this layer (WorkloadMaterializing.tsx); this
          half of that order was scoped to the deploy-specific page and
          teardown — which renders here, inline in this same stage card,
          not on a separate page — never got it. Same shared visual
          treatment (AutomationInProgressNotice), own wording: a teardown on
          this environment ran two to three minutes, faster than a
          provision, so it does not borrow that duration.

          dmfdeploy/dmfdeploy#390: runningReadout is only ever HANDED to the
          notice once inTail is true — see FinaliseEntry's own comment on
          why that decision lives here, not inside the component. */}
      {inFlight && (
        <div className="mt-2">
          <AutomationInProgressNotice
            action="Tearing down"
            startedAt={progressOperation?.created_at ?? null}
            progressStep={progressOperation?.progress_step}
            typicalDuration="two to three minutes"
            runningReadout={inTail && !progressOperationResolved ? runningReadout : null}
            stale={progressReadFailed}
          >
            It shows up on{' '}
            <Link to="/" className="text-accent hover:underline">
              Workspace
            </Link>{' '}
            while it runs, and reflects in{' '}
            <Link to="/media-workloads" className="text-accent hover:underline">
              Media Workloads
            </Link>{' '}
            once it finishes.
          </AutomationInProgressNotice>
        </div>
      )}
      {track.opId != null && (
        <div className="mt-2">
          <OperationStatusLine
            operationId={track.opId}
            onLaunched={onOpLaunched}
            onError={onOpError}
            onTerminal={onOpTerminal}
          />
        </div>
      )}
      {track.jobId != null && (
        <div className="mt-2">
          <JobStatusLine
            entryKey={entry.key}
            jobId={track.jobId}
            onComplete={(_key, status) => onJobComplete(status)}
            onStatusChange={onStatusChange}
          />
        </div>
      )}
    </div>
  )
}
