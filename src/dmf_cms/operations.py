"""Operation tracking for async AWX launches.

This module provides an in-memory operation store for tracking async
AWX launch operations (workflow launch, catalog deploy, catalog teardown).

SINGLE REPLICA ASSUMPTION: This store is in-memory only and not replicated
across multiple dmf-cms replicas. If horizontal scaling is needed, this
must be replaced with a persistent store (PostgreSQL, Redis, etc.).
"""

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class OperationState(str, Enum):
    """State machine for async operations.

    umbrella #202 WP2: the pre-WP2 machine terminated at LAUNCHED — the
    console never observed AWX job completion. Four states were added to
    track a run to its job-terminal outcome:

    * RUNNING — the job is executing in AWX post-launch (the watcher's
      first successful poll after LAUNCHED).
    * RUN_COMPLETE — the job finished successfully.
    * RUN_FAILED — the job failed WITHOUT ever starting (nothing mutated,
      or — for teardown/rollback — failed after starting; those actions
      are themselves idempotent cleanup, so a retry is the recovery path,
      not an auto-rollback trigger).
    * FAILED_ROLLBACK_REQUIRED — a DEPLOY job started then failed: surfaces
      may be dirty. The plan §4.5 auto-rollback trigger state.
    * ROLLBACK_INCOMPLETE — a ROLLBACK op's own fail-closed
      terminal. RUN_COMPLETE for a rollback requires BOTH a successful AWX
      job status AND an exact ``rollback_complete`` outcome marker — every
      other combination (job failed, marker missing, marker says
      ``rollback_incomplete``, marker is some other token, the stdout fetch
      itself failed) lands here instead of RUN_FAILED, so a dirty facility
      is never silently treated as clean. See main.py
      ``_watch_job_operation`` and ``_facility_busy_check``'s dirty-state
      handling.
    * RUN_STATUS_UNKNOWN — the watcher gave up (TTL timeout, 3
      consecutive ``get_job`` failures, or an unexpected crash) AFTER
      observing the job had started, for a NON-rollback watched action.
      Distinct from FAILED_ROLLBACK_REQUIRED: that state means a CONFIRMED
      AWX job failure was actually observed (and the auto-rollback trigger
      contract runs); this one means the watcher simply lost track of a
      run that may still be executing — we genuinely don't know its
      outcome. Treated as DIRTY (like FAILED_ROLLBACK_REQUIRED) by
      ``_facility_busy_check`` — an operator must resolve it (or its
      matching rollback, once identity is known) before the facility is
      considered clean again — but NEVER auto-triggers a rollback itself
      (the job might still be running; dispatching a rollback against a
      run that later turns out to have succeeded would be actively
      harmful). See ``main._watch_lost_terminal_state``.

    FAILED_ROLLBACK_REQUIRED, ROLLBACK_INCOMPLETE, and RUN_STATUS_UNKNOWN
    are all "terminal" for dedupe/GC purposes (a retry can create a fresh
    op for the same target once one lands) but are additionally treated as
    DIRTY by ``_facility_busy_check`` — a dirty op still blocks new
    dispatches to OTHER targets (and even the SAME
    target) even though it's no longer "in flight" from the ops store's
    own point of view.

    Which states are TERMINAL now depends on the action — see
    ``terminal_states()``. LAUNCHED itself changed meaning for
    deploy/teardown/rollback: it used to be terminal ("AWX accepted the
    launch, we're done watching"); now it means "handed to AWX, watcher
    attached" and is non-terminal until the watcher resolves the run. A
    plain "launch" (generic AWX workflow launch, #202's job-tracking
    substrate doesn't cover it — no watcher is ever attached) keeps the
    pre-WP2 meaning: LAUNCHED stays terminal there.
    """
    WAKING = "waking"
    LAUNCHING = "launching"
    LAUNCHED = "launched"
    RUNNING = "running"
    RUN_COMPLETE = "run_complete"
    RUN_FAILED = "run_failed"
    FAILED_ROLLBACK_REQUIRED = "failed_rollback_required"
    ROLLBACK_INCOMPLETE = "rollback_incomplete"
    RUN_STATUS_UNKNOWN = "run_status_unknown"
    ERROR = "error"


# Actions whose ops get a job-terminal watcher attached (#202 WP2). Every
# other action (today: "launch", the generic AWX workflow launch) has no
# watcher, so LAUNCHED stays its own terminal state — see terminal_states().
# "finalise-purge" (umbrella #347): a NetBox-only, permanent SoT removal —
# see main.py's _watch_job_operation for its own success/failure branch
# (the post-job refreshed source read is the sole absence authority, never
# the bare AWX job status).
_WATCHED_ACTIONS = frozenset({"deploy", "teardown", "rollback", "finalise-purge"})

_LAUNCH_TERMINAL_STATES = frozenset({OperationState.LAUNCHED, OperationState.ERROR})
_WATCHED_TERMINAL_STATES = frozenset({
    OperationState.RUN_COMPLETE,
    OperationState.RUN_FAILED,
    OperationState.FAILED_ROLLBACK_REQUIRED,
    OperationState.ROLLBACK_INCOMPLETE,
    OperationState.RUN_STATUS_UNKNOWN,
    OperationState.ERROR,
})

# The subset of terminal states that are additionally
# DIRTY — the run reached a stop but may have left the facility's surfaces
# in an inconsistent state. _facility_busy_check (main.py) treats these as
# blocking even though they're terminal for dedupe/GC purposes.
DIRTY_STATES = frozenset({
    OperationState.FAILED_ROLLBACK_REQUIRED,
    OperationState.ROLLBACK_INCOMPLETE,
    OperationState.RUN_STATUS_UNKNOWN,
})

# Appended to ``error`` when an administrator lifts a dirty operation's block.
ACKNOWLEDGED_DETAIL = "detail=operator-acknowledged"


def terminal_states(action: str) -> frozenset[OperationState]:
    """Return the terminal-state set for a given operation action.

    Terminality is action-aware, not a single global set.
    ``deploy``/``teardown``/``rollback`` ops get a job-terminal watcher
    (main.py ``_watch_job_operation``) and terminate at RUN_COMPLETE /
    RUN_FAILED / FAILED_ROLLBACK_REQUIRED / ERROR — LAUNCHED is a
    mid-flight state for them ("handed to AWX, watcher attached"). Every
    other action (``launch``) has no watcher and keeps the pre-WP2 set —
    LAUNCHED IS terminal there, since nothing will ever move it further.
    """
    if action in _WATCHED_ACTIONS:
        return _WATCHED_TERMINAL_STATES
    return _LAUNCH_TERMINAL_STATES


@dataclass
class Operation:
    """Represents an async AWX launch operation."""
    operation_id: str
    action: str  # "launch" | "deploy" | "teardown" | "rollback"
    target: str  # workflow name or catalog key
    state: OperationState
    job_id: int | None = None
    error: str | None = None
    # umbrella #202 WP2: request_id is the C5 request_id minted at dispatch
    # (set once, at creation — a reattach never overwrites it, since it
    # identifies the ORIGINAL request that started this run). initiator is
    # the dispatching user's subject. l3_outcome is a parsed launcher-side
    # outcome token; WP2-A leaves it unset, WP2-B's marker-parsing fills it.
    # WP4 adds
    # exactly ONE console-originated exception, and it applies ONLY to the
    # SINGLE rollback op whose own monitoring drain was directly verified
    # — drain verification (main.py _mark_drain_verified) may finalize
    # THAT op's stuck ``rollback_incomplete`` to ``rollback_complete``
    # itself (the launcher's own EE can never emit that token for a
    # monitoring-only surface — see main.py's L3 outcome marker
    # docstring), always paired with the console-provenance
    # ``detail=monitoring-drain-verified`` token in ``error``. A
    # SUPERSEDED rollback attempt at the same run (an older
    # ROLLBACK_INCOMPLETE op the verified one's facility-unblock also
    # resolves) is NOT this exception — its l3_outcome and the rest of its
    # error content stay exactly what the launcher last reported (its own
    # AWX job/marker never changed); only its STATE moves to RUN_FAILED
    # (a truthful non-dirty terminal — that attempt did not itself
    # complete) with ``detail=superseded-by-verified-rollback`` appended.
    # Every other write path keeps this the RAW, unmodified launcher token.
    request_id: str | None = None
    initiator: str | None = None
    l3_outcome: str | None = None
    # Auto-trigger status, kept SEPARATE from l3_outcome (which
    # otherwise always keeps the raw launcher token — see the WP4 console-
    # provenance exception noted above). One of "triggered" | "disabled" |
    # "already-in-progress" | "identity-unknown" | None (not yet evaluated,
    # or this op never reached FAILED_ROLLBACK_REQUIRED/RUN_STATUS_UNKNOWN).
    auto_rollback: str | None = None
    # This op's RUN identity — what a rollback command's own
    # run_id must equal to target THIS run. For a FRESH dispatch this is
    # always the op's own request_id (set explicitly at launch time, not
    # round-tripped through AWX). For a REATTACH to an AWX job this console
    # didn't itself just launch (an already-active job found via AWX
    # query), it's hydrated from that job's own extra_vars.l3_request_id —
    # None if that job carries no such var or it can't be parsed, meaning
    # this run's identity is genuinely unknown to the console (see
    # main._maybe_auto_trigger_rollback's "identity-unknown" handling).
    run_id: str | None = None
    # umbrella #347: set ONLY for a "finalise-purge" op that reached
    # RUN_COMPLETE via a CONFIRMED-absent post-job source read (Console
    # Constitution Art. 1 provenance) — the ISO timestamp of that read, not
    # the job's own completion time. l3_outcome on the same op stays the
    # RAW DMF_L3_PURGE_OUTCOME marker token (provenance only, never
    # authoritative here — unlike rollback's marker-authoritative contract,
    # see main.py's _watch_job_operation); this field is the actual
    # absence-confirmed claim.
    purge_verified_at: str | None = None
    # umbrella #347, FIX-A2b.8 (GATE-A2b.5 P2): the SCOPED caller's tenant
    # slugs at the moment a "finalise-purge" op was CREATED (never set on
    # any other action, never overwritten on reattach — set once, alongside
    # request_id/initiator). None means either an unscoped (admin) caller
    # dispatched it, or the op isn't a finalise-purge op at all. Existence
    # ONLY to let ``purge_op_visible_to_scope`` decide "is this scoped
    # caller allowed to see this op's detail" server-side — INTERNAL ONLY:
    # deliberately excluded from ``to_dict()`` below so it can never reach
    # an API response body (that disclosure IS the vulnerability this
    # field closes).
    purge_tenant_scope: tuple[str, ...] | None = None
    # dmfdeploy/dmfdeploy#560: a TRUSTED, dispatch-time-only
    # record of "this rollback op was actually auto-dispatched by
    # ``_maybe_auto_trigger_rollback``" — never re-derived from
    # ``initiator``. The prior code compared ``initiator ==
    # "system:auto-rollback"`` to decide whether a rollback's terminal
    # outcome belongs in Activity; ``initiator`` is user-supplied on a
    # MANUAL rollback (main.py's ``api_run_rollback`` sets it to
    # ``user.subject``), and subjects are not a reserved namespace — an
    # operator subject that happens to collide with the system literal
    # would get its own manual rollback misread as automatic. Boolean, not
    # a string/enum: exactly one audited capability, fail-closed default
    # (False) so anything that constructs an ``Operation`` without
    # explicitly asserting it is correctly untrusted. Set ONLY on the one
    # call that creates the automatic rollback Operation (main.py
    # ``_maybe_auto_trigger_rollback``'s ``get_or_create`` call, ``created``
    # branch) — never on a reattach, and never flipped after creation, so
    # it rides with whichever dispatch actually created the op. Internal
    # only: deliberately excluded from ``to_dict()`` below, the same
    # posture as ``purge_tenant_scope`` above — nothing about how an
    # operation is presented to an operator should depend on this bit.
    auto_rollback_dispatch: bool = False
    # dmfdeploy/dmfdeploy#390 (Phase 1, "the throbber"): the latest DMF_L3_
    # MILESTONE token observed for this op, RAW (main.py's
    # _L3_MILESTONE_ORDER/_fetch_l3_milestone_from_events) — a best-effort,
    # SIDE-CHANNEL progress signal, set only for "deploy"/"teardown" ops
    # while non-terminal. Deliberately mirrors l3_outcome's own "never
    # gates classification" posture: this field can only ever move forward
    # (main.py's watcher enforces the monotonic ordinal guard before
    # calling update() with it — this dataclass itself does not re-check
    # ordering) and NEVER influences state/l3_outcome/auto_rollback. None
    # means "no milestone observed yet" — the frontend's own job to degrade
    # that honestly (elapsed+phase, never a blank throbber), not this
    # field's job to fake a value.
    progress_step: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, Any]:
        """Serialize to API response format."""
        return {
            "operation_id": self.operation_id,
            "action": self.action,
            "target": self.target,
            "state": self.state.value,
            "job_id": self.job_id,
            "error": self.error,
            "request_id": self.request_id,
            "initiator": self.initiator,
            "l3_outcome": self.l3_outcome,
            "auto_rollback": self.auto_rollback,
            "run_id": self.run_id,
            "purge_verified_at": self.purge_verified_at,
            "progress_step": self.progress_step,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class OperationStore:
    """Thread-safe in-memory operation store with TTL garbage collection.

    SINGLE REPLICA ASSUMPTION: Operations are stored in memory only.
    If dmf-cms is horizontally scaled, operations will not be visible
    across replicas. This is acceptable for v0.1 (single replica).
    """

    def __init__(self, ttl_seconds: int = 3600):
        """Initialize store with TTL for completed operations.

        Args:
            ttl_seconds: Time to keep completed/failed operations before GC
        """
        self._operations: dict[str, Operation] = {}
        self._lock = threading.RLock()
        self._ttl_seconds = ttl_seconds

    @property
    def ttl_seconds(self) -> int:
        """Public accessor (umbrella #202 WP2): the job watcher uses this
        as its overall watch-window budget (op.created_at + ttl_seconds),
        not just a post-terminal GC interval — see main.py
        ``_watch_job_operation``."""
        return self._ttl_seconds

    def create(  # noqa: PLR0913
        self,
        action: str,
        target: str,
        initial_state: OperationState = OperationState.WAKING,
        request_id: str | None = None,
        initiator: str | None = None,
        auto_rollback_dispatch: bool = False,
    ) -> Operation:
        """Create a new operation.

        Args:
            action: Operation type (launch|deploy|teardown|rollback)
            target: Workflow name or catalog key
            initial_state: Initial state (default: WAKING)
            request_id: C5 request_id minted at dispatch (#202 WP2)
            initiator: Dispatching user's subject (#202 WP2)
            auto_rollback_dispatch: trusted auto-dispatch provenance
                (#560) — see ``Operation.auto_rollback_dispatch``

        Returns:
            Newly created Operation
        """
        with self._lock:
            self._gc()
            operation_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            op = Operation(
                operation_id=operation_id,
                action=action,
                target=target,
                state=initial_state,
                request_id=request_id,
                initiator=initiator,
                auto_rollback_dispatch=auto_rollback_dispatch,
                created_at=now,
                updated_at=now,
            )
            self._operations[operation_id] = op
            return op

    def get(self, operation_id: str) -> Operation | None:
        """Retrieve an operation by ID.

        Args:
            operation_id: UUID of the operation

        Returns:
            Operation if found and not expired, None otherwise
        """
        with self._lock:
            self._gc()
            return self._operations.get(operation_id)

    def state_and_job(self, operation_id: str) -> tuple[OperationState, int | None] | None:
        """Read an operation's state and job id together, or None if it is gone.

        ``get`` returns the live object after it releases the lock, so a caller
        that needs two fields from one moment takes them here.
        """
        with self._lock:
            self._gc()
            op = self._operations.get(operation_id)
            return None if op is None else (op.state, op.job_id)

    def acknowledge_if_unchanged(
        self, operation_id: str, state: OperationState, job_id: int | None
    ) -> tuple[str, str | None]:
        """Mark a dirty operation ``run_failed`` if it still has ``state`` and ``job_id``.

        Returns ``("done" | "gone" | "changed", state value seen under the lock)``.
        Appends ``detail=operator-acknowledged`` to ``error`` (dmfdeploy/dmfdeploy#311).
        """
        with self._lock:
            self._gc()
            op = self._operations.get(operation_id)
            if op is None:
                return "gone", None
            seen = op.state.value
            if op.state != state or op.job_id != job_id:
                return "changed", seen
            op.state = OperationState.RUN_FAILED
            op.error = f"{op.error} {ACKNOWLEDGED_DETAIL}" if op.error else ACKNOWLEDGED_DETAIL
            op.updated_at = datetime.now(timezone.utc)
            return "done", seen

    def find_active(self, action: str, target: str) -> Operation | None:
        """Find an active (non-terminal) operation for the given action+target.

        Terminal states are action-aware — see ``terminal_states()``.

        Args:
            action: Operation type
            target: Workflow name or catalog key

        Returns:
            Active operation if exists, None otherwise
        """
        with self._lock:
            self._gc()
            for op in self._operations.values():
                if (
                    op.action == action
                    and op.target == target
                    and op.state not in terminal_states(op.action)
                ):
                    return op
            return None

    def get_or_create(  # noqa: PLR0913
        self,
        action: str,
        target: str,
        initial_state: OperationState = OperationState.WAKING,
        request_id: str | None = None,
        initiator: str | None = None,
        auto_rollback_dispatch: bool = False,
    ) -> tuple[Operation, bool]:
        """Atomically find an active operation or create a new one.

        This is the atomic dedupe primitive: under a single lock, check if
        a non-terminal operation exists for (action, target). If yes, return
        it (request_id/initiator/auto_rollback_dispatch are NOT overwritten
        — they belong to the original dispatch). If no, create a new one
        and return it.

        Args:
            action: Operation type (launch|deploy|teardown|rollback)
            target: Workflow name or catalog key
            initial_state: Initial state for new operation (default: WAKING)
            request_id: C5 request_id, set only if a new op is created
            initiator: Dispatching user's subject, set only if created
            auto_rollback_dispatch: trusted auto-dispatch provenance
                (#560), set only if a new op is created — see
                ``Operation.auto_rollback_dispatch``

        Returns:
            Tuple of (operation, created) where created is True if a new
            operation was created, False if an existing one was returned.
        """
        with self._lock:
            self._gc()
            # Check for existing non-terminal operation
            for op in self._operations.values():
                if (
                    op.action == action
                    and op.target == target
                    and op.state not in terminal_states(op.action)
                ):
                    return (op, False)
            # Create new operation
            operation_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            op = Operation(
                operation_id=operation_id,
                action=action,
                target=target,
                state=initial_state,
                request_id=request_id,
                initiator=initiator,
                auto_rollback_dispatch=auto_rollback_dispatch,
                created_at=now,
                updated_at=now,
            )
            self._operations[operation_id] = op
            return (op, True)

    def get_or_create_exclusive(  # noqa: PLR0913
        self,
        action: str,
        target: str,
        initial_state: OperationState = OperationState.WAKING,
        conflicts: tuple[str, ...] = (),
        request_id: str | None = None,
        initiator: str | None = None,
        purge_tenant_scope: tuple[str, ...] | None = None,
        auto_rollback_dispatch: bool = False,
    ) -> tuple[Operation | None, bool, Operation | None]:
        """Atomically find/create an operation, exclusive of conflicting actions.

        Same reattach behavior as get_or_create for (action, target), but
        additionally refuses to create a new operation while an active
        (non-terminal) operation exists for the same target under a
        conflicting action (e.g. deploy vs. teardown of the same catalog
        entry, #24). "Active" is action-aware per conflicting op — see
        ``terminal_states()``.

        Args:
            action: Operation type (deploy|teardown|rollback)
            target: Catalog key
            initial_state: Initial state for new operation (default: WAKING)
            conflicts: Actions that block creation for the same target
            request_id: C5 request_id, set only if a new op is created
            initiator: Dispatching user's subject, set only if created
            purge_tenant_scope: umbrella #347, FIX-A2b.8 — the finalise-purge
                caller's tenant scope, set only if a new op is created (never
                on reattach); see ``Operation.purge_tenant_scope``
            auto_rollback_dispatch: trusted auto-dispatch provenance
                (#560), set only if a new op is created — see
                ``Operation.auto_rollback_dispatch``

        Returns:
            Tuple of (operation, created, conflict):
              - (op, False, None): reattached to an existing same-action op
              - (None, False, conflict_op): blocked by a conflicting active op
              - (new_op, True, None): created
        """
        with self._lock:
            self._gc()
            for op in self._operations.values():
                if (
                    op.action == action
                    and op.target == target
                    and op.state not in terminal_states(op.action)
                ):
                    return (op, False, None)
            for op in self._operations.values():
                if (
                    op.action in conflicts
                    and op.target == target
                    and op.state not in terminal_states(op.action)
                ):
                    return (None, False, op)
            operation_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            op = Operation(
                operation_id=operation_id,
                action=action,
                target=target,
                state=initial_state,
                request_id=request_id,
                initiator=initiator,
                purge_tenant_scope=purge_tenant_scope,
                auto_rollback_dispatch=auto_rollback_dispatch,
                created_at=now,
                updated_at=now,
            )
            self._operations[operation_id] = op
            return (op, True, None)

    def update(  # noqa: PLR0913
        self,
        operation_id: str,
        state: OperationState | None = None,
        job_id: int | None = None,
        error: str | None = None,
        l3_outcome: str | None = None,
        auto_rollback: str | None = None,
        run_id: str | None = None,
        purge_verified_at: str | None = None,
        progress_step: str | None = None,
    ) -> Operation | None:
        """Update an operation's state and/or fields.

        Args:
            operation_id: UUID of the operation
            state: New state (optional)
            job_id: AWX job ID (optional, set when launched)
            error: Error message (optional, set when state=ERROR/RUN_FAILED/
                FAILED_ROLLBACK_REQUIRED/ROLLBACK_INCOMPLETE/
                RUN_STATUS_UNKNOWN)
            l3_outcome: Parsed launcher-side outcome token (#202 WP2-B).
                The RAW token — never overwritten by auto-trigger
                bookkeeping (see ``auto_rollback``) — with
                exactly ONE console-originated exception, scoped to a
                SINGLE op: WP4 drain
                verification may finalize the directly-verified rollback
                op's own outcome to ``rollback_complete`` when its
                ``rollback_incomplete`` marker is confirmed clean, paired
                with ``detail=monitoring-drain-verified`` in ``error``. A
                SUPERSEDED rollback op the same verification resolves for
                facility purposes is NEVER this exception — its
                l3_outcome is left exactly as the launcher last reported
                it (see ``Operation.l3_outcome``'s own comment).
            auto_rollback: Auto-trigger status, kept separate from
                l3_outcome
            run_id: This op's run identity — set once, at
                LAUNCHED time (fresh dispatch or reattach hydration); never
                explicitly cleared back to None via this call (a caller
                passing ``run_id=None`` is "nothing to set this round", the
                same convention as every other optional field here — an
                intentionally-unknown identity is represented by simply
                never calling update with a value, not by this method).
            purge_verified_at: umbrella #347 — ISO timestamp of the
                confirmed-absent post-job source read, set once when a
                "finalise-purge" op reaches RUN_COMPLETE (see
                ``Operation.purge_verified_at``'s own comment). Same
                never-explicitly-cleared convention as every field here.
            progress_step: dmfdeploy/dmfdeploy#390 — latest raw milestone
                token (see ``Operation.progress_step``'s own comment).
                Ordering/monotonicity is the CALLER's responsibility
                (main.py's watcher only ever passes a token whose ordinal
                is strictly greater than the one it last set) — this method
                just stores whatever it's given, same as every other field
                here.

        Returns:
            Updated Operation if found, None otherwise
        """
        with self._lock:
            op = self._operations.get(operation_id)
            if op is None:
                return None

            if state is not None:
                op.state = state
            if job_id is not None:
                op.job_id = job_id
            if error is not None:
                op.error = error
            if l3_outcome is not None:
                op.l3_outcome = l3_outcome
            if auto_rollback is not None:
                op.auto_rollback = auto_rollback
            if run_id is not None:
                op.run_id = run_id
            if purge_verified_at is not None:
                op.purge_verified_at = purge_verified_at
            if progress_step is not None:
                op.progress_step = progress_step
            op.updated_at = datetime.now(timezone.utc)

            return op

    def _gc(self):
        """Garbage collect expired operations (internal, called with lock held)."""
        now = datetime.now(timezone.utc)
        to_delete = []
        for op_id, op in self._operations.items():
            if op.state in terminal_states(op.action):
                age = (now - op.updated_at).total_seconds()
                if age > self._ttl_seconds:
                    to_delete.append(op_id)

        for op_id in to_delete:
            del self._operations[op_id]

    def list_all(self) -> list[Operation]:
        """List all operations (for debugging/monitoring)."""
        with self._lock:
            self._gc()
            return list(self._operations.values())


def purge_op_visible_to_scope(op: Operation, tenant_slugs: tuple[str, ...] | None) -> bool:
    """umbrella #347, FIX-A2b.8 (GATE-A2b.5 P2): may this caller see ``op``'s
    full detail (operation_id/initiator/dict), or only a minimal, non-
    disclosing refusal?

    An UNSCOPED caller (``tenant_slugs is None`` — the admin/global case)
    always sees everything, exactly as before this fix.

    A SCOPED caller sees full detail only for an op it can attribute to its
    OWN scope. Only "finalise-purge" ops ever carry ``purge_tenant_scope``
    (deploy/teardown/rollback are explicitly out of scope for this round —
    GATE-A2b.5 decision #6 files their own generic-GET scope gap
    separately), so any non-"finalise-purge" op is left fully visible here,
    unchanged. A "finalise-purge" op with no recorded scope (dispatched by
    an unscoped/admin caller) is NOT attributable to any scoped caller's own
    scope, so it stays minimally disclosed to one.
    """
    if tenant_slugs is None:
        return True
    if op.action != "finalise-purge":
        return True
    if op.purge_tenant_scope is None:
        return False
    return bool(set(op.purge_tenant_scope) & set(tenant_slugs))
