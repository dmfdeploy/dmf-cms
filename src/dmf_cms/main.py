"""dmf-cms backend (FastAPI) — the DMF Console.

## L3 outcome marker contract (umbrella #202 WP2 §4.6, transport revised WP3 R2b)

A launcher play that wants to hand the console a structured run outcome
runs a SINGLE, dedicated task literally named ``dmf-l3-outcome``
(``ansible.builtin.debug``) whose message is:

    DMF_L3_OUTCOME: <token> [<space-separated key=value detail>]

R2b (codex round-1 P1-2 disposition): the marker is fetched via AWX JOB
EVENTS, anchored by that task NAME — ``GET
/api/v2/jobs/{id}/job_events/?task=dmf-l3-outcome`` — never by scraping
job stdout. This replaces the WP3-D stdout-tail amendment entirely: a
stdout-based contract (even "last matching line in the tail") is still
bound to TEXT position, which is fundamentally unreliable once a real
ansible job is involved (ansible's own PLAY RECAP epilogue, and any other
task's own debug/log output, all land in the same undifferentiated
stream). Anchoring to a specific, dedicated task's NAME is STRUCTURAL, not
textual — an identically-formatted marker STRING emitted by some other,
differently-named task must NOT be picked up (see
``_fetch_l3_outcome_from_events``'s own docstring and the test suite's
wrong-task-name anchor case). The marker is still provenance (§3.1), never
authority — the console uses it for classification/surfacing only, the
job's own AWX status remains authoritative for pass/fail.

``<token>`` is one of: ``facility-busy``, ``lock-unavailable``,
``preflight-error``, ``no-snapshot``, ``stale-snapshot``,
``rollback_incomplete``, ``no-fit``, ``missing-budget``,
``post-mutation-failed`` — or any other token matching ``[a-z0-9_-]+``;
unknown tokens are stored verbatim on the operation's ``l3_outcome`` field,
forward-compatible with launcher changes that ship ahead of the console's
token list (never refuse to record an outcome just because the console
doesn't recognize it yet). ``rollback_complete`` is a KNOWN token in this
list's history but is structurally UNREACHABLE from the WP3 launcher tier
(umbrella #202 R2a-7 — monitoring drain is unverifiable from that EE, so
every WP3 rollback reports ``rollback_incomplete``); WP4's console-side
verification is the only tier that can ever emit it. The optional detail
after the token is a space-separated ``key=value`` list; see
``_sanitize_kv`` — only ``surfaces`` (comma-joined subset of
``netbox``/``helm``/``monitoring``), ``request_id``/``run_id`` (both: bare
32-char lowercase hex), and ``detail`` (R3b, widened R5b — a CLOSED ENUM,
``_KV_DETAIL_TOKENS`` — of the launcher's own refusal-reason strings)
survive into the operation's ``error`` field, each with its OWN strict
per-key value rule — there is still NO generic FREE-TEXT key (codex R3-7
killed a prior draft's free-text ``detail`` key: no dots, colons, or
slashes may ever ride into a public API response this way; R3b's
``detail`` is enum-constrained, a different thing entirely — see
``_KV_DETAIL_TOKENS``, not a relaxation of the R3-7 posture).

R5b (umbrella #202 WP3 R5b, codex round-4 P2-2): the ``snapshot`` kv key
(and its own closed enum, formerly ``_KV_SNAPSHOT_TOKENS = {"skipped"}``)
is REMOVED entirely, not merely emptied. It existed for exactly one
signal — the direct-path lock-unavailable-override's advertised
``snapshot=skipped`` marker — which R4a (codex round-3 P1-9) confirmed had
NEVER actually shipped as a real emission anywhere in dmf-runbooks (only
mentioned in that repo's own comments) before removing the lockless
override path itself entirely; there is now no code path in dmf-runbooks
that could ever emit a ``snapshot=`` kv, and there never genuinely was.
Keeping a permanently-unmatchable enum/key around invites exactly the
kind of "the docs describe a feature that doesn't exist" drift this whole
contract exists to prevent — deleted outright rather than left as dead,
misleading machinery.

``facility-busy``, ``lock-unavailable``, ``preflight-error``, ``no-fit``,
``missing-budget``, ``no-snapshot``, and ``stale-snapshot`` are
PRE-MUTATION tokens (``_PRE_MUTATION_TOKENS``, codex R2-3, extended R2b
for the two launcher-side R2a additions): the launcher refused before
mutating anything, so a started-then-failed deploy carrying one of these
never triggers FAILED_ROLLBACK_REQUIRED/auto-rollback — see
``_watch_job_operation``. ``post-mutation-failed`` (launcher R2a's
launch_rescue.yml) is DELIBERATELY NOT a pre-mutation token — it fires
only from a rescue path AFTER the run's own provision stage began
mutating something, so a deploy carrying it correctly DOES auto-trigger
rollback, unlike the pre-mutation refusals above it.

A rollback op's own pass/fail is marker-authoritative, never a bare AWX
job-status read (codex R2-1, "never false-green"): RUN_COMPLETE requires
BOTH a successful job status AND an exact ``rollback_complete`` marker —
which, per the structural-unreachability note above, means a WP3 rollback
can never itself produce RUN_COMPLETE this way (expected; WP4 is the tier
that eventually will). Every other combination — job failed, marker
missing, marker says ``rollback_incomplete``, marker is some other token,
or the job-events fetch itself failed — lands on
``OperationState.ROLLBACK_INCOMPLETE``, a DIRTY terminal state that keeps
blocking new dispatches elsewhere on the facility
(``_facility_busy_check``) until an operator/retry resolves it.
"""

from __future__ import annotations

import functools
import hashlib
import importlib.metadata
import json
import logging
import re
import sys
import threading
import time
import urllib.error
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import anyio.to_thread
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .approval_sessions import register_routes as register_approval_routes
from .authentik import (
    AuthentikAPIError,
    add_user_to_group,
    create_invitation,
    ensure_group,
    list_groups,
    list_users,
)
from .awx import AWXAPIError, AWXAutoscaleError, AWXJobInfo, AWXTransportError, list_job_templates, launch_job, get_job, get_job_status, get_job_events_for_task, wait_for_job, lookup_job_template_by_name, list_recent_jobs, find_active_job_for_template, ensure_awx_awake, call_with_readiness_retry, is_connection_refused
from .catalog import CatalogEntry, load_catalog_entries, get_lifecycle_status, load_topology_instance, CATALOG_DIR
from .catalog import _netbox_service_names as _catalog_service_names
from .contracts import AppContract, load_app_contract
from .awx import EVENT_INGESTION_MAX_EXTRA_POLLS
from . import l3_detail_tokens
from .log_safety import sanitize_audit_field
from .operations import (
    Operation,
    OperationStore,
    OperationState,
    terminal_states,
    DIRTY_STATES,
    purge_op_visible_to_scope,
)
from .switch_source import (
    ReconnectViaAwxActuator,
    SwitchCommandStore,
    SwitchSourceError,
    dispatch_switch_source,
    resolve_topology_for_receiver,
)
from . import netbox, prometheus, promsd, forgejo, changes_forgejo, mxl, media_workloads, capacity, drain, facility, audit_events
from starlette.concurrency import run_in_threadpool
import asyncio
from .security import (
    MEDIA_ENGINEERS_GROUP,
    ROLE_GROUPS,
    ROLE_ORDER,
    UserIdentity,
    VIEW_AS_ROLES,
    build_authorize_url,
    build_end_session_url,
    clear_user,
    discovery_document,
    dev_user,
    effective_user,
    exchange_code_for_token,
    fetch_userinfo,
    new_pkce_verifier,
    new_state,
    pkce_challenge,
    role_at_least,
    session_user,
    store_user,
    user_from_claims,
)
from .settings import PLACEHOLDER_SECRET_KEYS, Settings, load_settings
from .setup_requests import (
    ACTION as SETUP_REQUEST_ACTION,
    RECEIPT_TTL_SECONDS,
    KubernetesReceiptWriter,
    ReceiptAlreadyExists,
    ReceiptStoreError,
    SetupRequestBindings,
    make_receipt,
)

logger = logging.getLogger(__name__)

# umbrella #425 (ADR-0028 C5): the AWX-write audit record (_audit_awx_write
# below) gets its OWN child logger, deliberately distinct from ordinary
# `logger` application noise, so it can be filtered, routed, or retained
# independently of that noise later without touching the audit contract
# itself — nothing routes on the name differently today, this just keeps
# the door open at near-zero cost. It stays printf-style like every other
# call here, not structured JSON: 15+ existing tests already parse this
# exact "awx write: fmt=2 action=... actor='...' ..." shape via caplog
# (see e.g. test_finalise_purge_endpoint.py's own regex), and restyling
# the one record this issue is about into JSON while leaving every other
# log call in this file printf-style would be a needless format split for
# no reader; a real move to structured logging is a whole-codebase
# decision, not this fix's to make. Being a CHILD of "dmf_cms" (see
# _configure_logging below) means it inherits that logger's handler and
# level for free — no separate setup needed here.
audit_logger = logging.getLogger("dmf_cms.audit")


# Below-warning alert severities floored out of the Workspace "Current
# problems" core (Constitution Art. 4 / Alarm Philosophy sub-warning tiers).
# Blank/unknown severities are deliberately NOT listed here — they stay
# visible (fail-safe). Info/advisory/notice surface only on the expert
# Monitoring lane (/api/monitoring/alerts, unfiltered).
_BELOW_WARNING_SEVERITIES = frozenset({"info", "advisory", "notice"})

# Platform-seeded sealed emergency admin(s). Membership here flags a user as a
# break-glass identity in the admin Users surface — a sanctioned exception, not
# a routine role (ADR-0028 C4: no routine operation may require break-glass).
# akadmin is the Authentik-seeded superuser we keep sealed for emergencies.
BREAK_GLASS_USERNAMES = {"akadmin"}

# Platform-seeded break-glass group (dmf-infra k3s-lab-bootstrap authentik
# role: authentik_breakglass_username defaults to a member of this group, e.g.
# "break-glass"). Membership here is an independent, group-based signal from
# BREAK_GLASS_USERNAMES — the seeded rescue admin need not be named "akadmin".
BREAK_GLASS_GROUP = "break-glass"

# Authentik user "type" values classed as human identities (ADR-0028 C4/D8:
# human/machine split is a first-class distinction). The machine side
# (service_account, internal_service_account) is derived by exclusion so that
# an unknown/novel type fails safe to machine — see _user_type below.
_HUMAN_USER_TYPES = {"internal", "external"}

# Workload-tag slug (#239 trio: dmf-cms + dmf-runbooks + dmf-infra). k8s-label-ish,
# max 40 chars — fixed across all three PRs, do not rename or relax.
WORKLOAD_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$")

PACKAGE_ROOT = Path(__file__).resolve().parent


def _base_path_url(path: str, settings: Settings) -> str:
    """Prefix a local path with ``settings.base_path``; leave absolute URLs untouched."""
    if path.startswith(("http://", "https://", "//")):
        return path
    bp = settings.base_path.rstrip("/")
    if not bp or bp == "/":
        return path
    return bp + path


class BasePathMiddleware:
    def __init__(self, app: Any, base_path: str) -> None:
        self.app = app
        self.base_path = base_path.rstrip("/")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.base_path:
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == self.base_path:
            rewritten = "/"
        elif path.startswith(self.base_path + "/"):
            rewritten = path[len(self.base_path) :]
        else:
            await self.app(scope, receive, send)
            return

        rewritten_scope = dict(scope)
        rewritten_scope["root_path"] = self.base_path
        rewritten_scope["path"] = rewritten
        await self.app(rewritten_scope, receive, send)


def _require_user(request: Request) -> bool:
    return session_user(request.session) is not None


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def _same_origin_post(request: Request) -> bool:
    """Require an explicit Origin matching this console.

    A request without Origin, or with ``null``, is refused. Browsers send
    Origin on every cross-site write, so its absence means the request did not
    come from this console's own pages.
    """
    raw_origin = request.headers.get("origin", "")
    if not raw_origin:
        return False
    try:
        from urllib.parse import urlsplit

        origin = urlsplit(raw_origin)
        current = urlsplit(str(request.base_url))
        if (
            origin.scheme not in {"http", "https"}
            or not origin.netloc
            or origin.path not in {"", "/"}
            or origin.query
            or origin.fragment
            or origin.username
            or origin.password
        ):
            return False

        def normalized(parts):
            scheme = parts.scheme.lower()
            host = (parts.hostname or "").lower()
            port = parts.port or (443 if scheme == "https" else 80)
            return scheme, host, port

        return normalized(origin) == normalized(current)
    except (ValueError, AttributeError):
        return False


def _require_min_role(request: Request, minimum: str) -> tuple[UserIdentity | None, JSONResponse | None]:
    """Backend role gate (roles are capability; tenancy is a separate axis).

    Returns ``(user, None)`` when authorized, else ``(None, error_response)``.
    Nav visibility is cosmetic — every gated endpoint must call this.

    Gates on the *effective* role so an admin's active view-as downgrade is
    enforced server-side (dmfdeploy/dmfdeploy#185 WP-B), not merely reflected
    in the nav.
    """
    user = effective_user(request.session)
    if user is None:
        return None, JSONResponse({"error": "unauthorized"}, status_code=401)
    if not role_at_least(user.role, minimum):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return user, None


def _require_media_workloads_access(request: Request) -> tuple[UserIdentity | None, JSONResponse | None]:
    """Media Workloads surface gate (ADR-0037 §5, dmfdeploy/dmfdeploy#174).

    Granted by the engineer capability role (the #173 v1 gate, kept as the
    single-operator fallback) OR membership of the media-engineers group.
    The group scopes the surface — both read and the clear write — while
    tenant visibility within it stays with MediaTenancySettings.

    Gates on the *effective* role (view-as downgrade enforced). Groups are the
    real groups even under view-as: a real viewer in media-engineers reaches
    the surface, and so does an admin viewing-as-viewer who is also in that
    group — correct by design (dmfdeploy/dmfdeploy#185 WP-B, Risk 3).
    """
    user = effective_user(request.session)
    if user is None:
        return None, JSONResponse({"error": "unauthorized"}, status_code=401)
    if not role_at_least(user.role, "engineer") and MEDIA_ENGINEERS_GROUP not in user.groups:
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return user, None


async def _require_reason(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Extract + validate the mandatory C5 ``reason`` from a write request body.

    Returns ``(reason, None)`` (reason stripped, guaranteed non-empty) when
    present, else ``(None, error_response)`` — a 400 that must short-circuit the
    handler *before* any actuator call (no AWX launch on a missing reason).
    This is the C5 precondition (ADR-0028).

    A non-object JSON body (a bare list/string/number) is treated the same as
    a missing body — ``.get`` only makes sense on a dict, and any other JSON
    top-level shape has no ``reason`` field to find — so it falls straight
    into the existing "reason-required" 400, not an unhandled AttributeError.
    Every caller of this shared helper (deploy, teardown, launch, and via
    ``_extract_workload``) gets this for free.
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        body = None
    reason = (body or {}).get("reason", "")
    if not isinstance(reason, str) or not reason.strip():
        return None, JSONResponse(
            {"error": "reason-required", "detail": "a non-empty 'reason' field is mandatory (C5)"},
            status_code=400,
        )
    return reason.strip(), None


async def _require_source_instance(request: Request) -> tuple[str | None, JSONResponse | None]:
    """Extract + validate the mandatory ``source_instance`` field from a
    switch-source request body (umbrella #201 WP5, spec §7 body contract:
    ``{"source_instance": "<source.id>", "reason": "<non-empty>"}``).

    Same non-object-body-safe shape as ``_require_reason`` (a bare
    list/string/number body is treated as missing, never an unhandled
    AttributeError) — this is a request-SHAPE check only (is there a
    non-empty string here at all); whether it actually names a real
    ``sources[].id`` for this receiver is ``dispatch_switch_source``'s own
    ``source-not-found`` check, deeper in the call.
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        body = None
    source_instance = (body or {}).get("source_instance", "")
    if not isinstance(source_instance, str) or not source_instance.strip():
        return None, JSONResponse(
            {"error": "source-instance-required", "detail": "a non-empty 'source_instance' field is mandatory"},
            status_code=400,
        )
    return source_instance.strip(), None


async def _extract_workload(request: Request, request_id: str) -> tuple[str | None, JSONResponse | None]:
    """Extract + validate the optional #239 ``workload`` slug from a request body.

    Returns ``(None, None)`` when the operator supplied no workload — an
    absent key, JSON ``null``, or ``""`` are all "legitimately omitted" (the
    common case — deploy stays bit-compatible with pre-#239 behavior). Any
    OTHER non-string value (a number, boolean, array, or object — including
    falsy ones like ``0``, ``false``, ``[]``) is a malformed request, not an
    omission: it returns ``(None, error)``, a 400 that must short-circuit the
    handler before any AWX call. Same for a string that doesn't fullmatch the
    slug rule. A non-object JSON body (list/string/number) is treated as no
    body at all, same as ``_require_reason``.

    ``fullmatch`` (not ``match``) is deliberate: with ``match``, Python's
    trailing ``$`` anchor matches immediately before a final newline, so
    "studio-a\\n" would pass validation, reach AWX extra_vars verbatim, and
    inject a newline into the audit log line (log-splitting surface).
    ``fullmatch`` requires the entire string to be consumed, so any trailing
    newline (or CRLF) correctly fails.

    Body is re-read via ``request.json()``, which Starlette caches, so this
    is safe to call after ``_require_reason`` already parsed the same body.
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        body = None
    workload = body.get("workload") if body is not None else None
    if workload is None or workload == "":
        return None, None
    if not isinstance(workload, str) or not WORKLOAD_SLUG_RE.fullmatch(workload):
        return None, JSONResponse(
            {"error": "invalid workload slug", "request_id": request_id},
            status_code=400,
        )
    return workload, None


async def _extract_l3_override(request: Request, request_id: str) -> tuple[bool, JSONResponse | None]:
    """Extract + strictly validate the optional L3 override flag (#202 WP1 R2-5, plan §3.3).

    Mirrors ``_require_reason``/``_extract_workload``'s body-read pattern —
    Starlette caches the raw request body, so re-parsing here (after those
    helpers already ran) is safe and cheap, not a second stream read.

    Coercion is deliberately narrow: an absent key or JSON ``false`` both
    mean "not overriding" (legitimate omission-equivalents, same as
    ``_extract_workload``'s null/""/absent trio) — returns ``(False,
    None)``. JSON ``true`` means override — returns ``(True, None)``. ANY
    other value (the string ``"false"``, ``1``, ``[]``, ``"yes"``, ...) is a
    malformed request, not a silent coercion: a client mistakenly sending a
    truthy-looking non-bool must never accidentally slip an over-budget
    launch past capacity refusal. Returns ``(False, response)`` — a 400
    ``invalid-l3-override`` — for that case.
    """
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict) or "l3_override" not in body:
        return False, None
    value = body["l3_override"]
    if value is True:
        return True, None
    if value is False:
        return False, None
    return False, JSONResponse(
        {"error": "invalid-l3-override", "request_id": request_id}, status_code=400,
    )


def _capacity_audit_summary(
    result: "capacity.PreflightResult | None" = None, *, refusal_kind: str | None = None
) -> str:
    """Compact budget-numbers string for the C5 audit line's ``capacity`` field."""
    if result is not None:
        return (
            f"verdict={result.verdict} "
            f"cpu={result.total_cpu_m}m/{result.headroom_cpu_m}m "
            f"mem={result.total_mem_b}B/{result.headroom_mem_b}B"
        )
    if refusal_kind:
        return f"kind={refusal_kind}"
    return ""


async def _l3_preflight(  # noqa: C901, PLR0912, PLR0913
    request: Request,
    user: UserIdentity,
    *,
    settings: Settings,
    entry: CatalogEntry,
    key: str,
    request_id: str,
    reason: str,
) -> tuple[dict | None, JSONResponse | None]:
    """L3 console capacity preflight gate (umbrella #202 WP1, plan §3.1-§3.4).

    The early operator-facing gate — the launcher tier (WP3) recomputes
    in-cluster and stays authoritative; this tier's unique job is refusing
    BEFORE any AWX side effect, including before the AWX EE job pod itself
    would be scheduled (the console reserves it, §3.2 table).

    Fail-open vs fail-closed posture (codex R2-1, load-bearing — do not
    conflate the two conditions below):

    * ``settings.l3.enabled is False`` is THE one documented kill switch —
      an explicit, operator-chosen "this tier does not run here". Skips
      with an audited ``capacity-skipped`` outcome (so a disabled tier is
      still visible in the C5 trail, not silently invisible) and an
      envelope carrying ``l3_preflight_verdict: 'skipped'``.
    * ``l3.enabled`` is True but ``settings.prometheus.configured`` is
      False is a MISCONFIGURATION, not an opt-out — the console tier's
      supply numbers have exactly one seam (``prometheus.query()``, §3.2),
      so "enabled but no way to read supply" can never silently pass. This
      refuses with a 409 ``kind='budget-unavailable'``, exactly like a live
      Prometheus read returning no data — same failure mode, same handling.

    Returns ``(envelope, None)`` to proceed. ``envelope`` carries
    ``l3_request_id``/``l3_preflight_verdict`` always, plus
    ``l3_override``/``l3_override_reason`` when the operator overrode a
    refusal — these four keys are the WP3 launcher contract, never rename.
    Returns ``(None, response)`` — a 409 ``capacity-preflight-refused`` (or a
    400 ``invalid-l3-override`` for a malformed override flag) — to refuse.
    Never returns a refusal when overriding (that's the point of an
    override): any budget error while overriding is folded into the audit
    summary and the run proceeds anyway.
    """
    if not settings.l3.enabled:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-skipped",
        )
        return {"l3_request_id": request_id, "l3_preflight_verdict": "skipped"}, None

    if not settings.prometheus.configured:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-denied", capacity=_capacity_audit_summary(refusal_kind="budget-unavailable"),
        )
        return None, JSONResponse(
            {"error": "capacity-preflight-refused", "kind": "budget-unavailable", "request_id": request_id},
            status_code=409,
        )

    override, override_err = await _extract_l3_override(request, request_id)
    if override_err is not None:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="invalid-override",
        )
        return None, override_err

    demand, demand_reason = capacity.read_entry_demand(entry.provision)
    if demand is not None and entry.topology_ref:
        # umbrella #201 WP5 / #347, spec §8: a topology-carrying entry's real
        # demand is its OWN declared (viewer) profile PLUS N copies of the
        # topology's shared source_profile (N = len(sources[])) — the viewer
        # and its topology-launched sources are independent pods with
        # independent (and different) profiles, so scaling the viewer's own
        # figure by N would be wrong in both directions at once. A missing
        # or malformed source_profile REFUSES here rather than degrading to
        # the viewer-only figure (the pre-#347 behavior): under-counting a
        # topology launch's real demand is exactly the false-FIT this gate
        # exists to prevent, and _resolve_topology_seam's own separate
        # validity check (right after this gate) does not compensate for a
        # capacity number this gate already certified too low.
        topology_params, terr = load_topology_instance(CATALOG_DIR, entry.topology_ref)
        if terr is not None:
            # A topology that fails to LOAD (missing file, invalid YAML, any
            # other shape failure) is a topology-validity problem, not a
            # capacity problem — this must never launder into this gate's own
            # 409 missing-source-profile refusal (operator review on #347
            # Arc 2 PR #71: silently converting every load failure into
            # missing-source-profile hid _resolve_topology_seam's real 422
            # behind a wrong 409). Refuse via the SAME 422 topology-invalid
            # shape _resolve_topology_seam uses below — one error vocabulary
            # for "the topology itself is bad", not two.
            _audit_awx_write(
                request, user, action="deploy", target=key, request_id=request_id, reason=reason,
                outcome="topology-invalid",
            )
            return None, JSONResponse(
                {"error": "topology-invalid", "detail": terr, "request_id": request_id},
                status_code=422,
            )
        multiplier = capacity.topology_source_count(topology_params)
        source_demand, source_reason = capacity.read_topology_source_profile_demand(topology_params)
        if source_demand is None:
            demand, demand_reason = None, source_reason
        else:
            demand = (
                demand[0] + source_demand[0] * multiplier,
                demand[1] + source_demand[1] * multiplier,
            )

    if override:
        result = None
        refusal_kind = demand_reason
        if demand is not None:
            # R3-6: these are blocking urllib/HTTP reads — never call them
            # directly on the event loop from this async handler.
            ee_reserve = await run_in_threadpool(
                capacity.read_ee_reserve,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                ssl_verify=settings.awx.ssl_verify,
                floor_cpu_m=settings.l3.ee_floor_cpu_millicores,
                floor_mem_b=settings.l3.ee_floor_memory_mib * 1024 * 1024,
            )
            supply = await run_in_threadpool(capacity.read_node_supply, prom_url=settings.prometheus.url)
            if isinstance(supply, capacity.NodeSupply):
                cpu_m, mem_b = demand
                result = capacity.evaluate_preflight(
                    demand_items=[(key, cpu_m, mem_b)],
                    ee_reserve=ee_reserve,
                    supply=supply,
                )
                refusal_kind = None
            else:
                refusal_kind = supply
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-override",
            capacity=_capacity_audit_summary(result, refusal_kind=refusal_kind),
        )
        return {
            "l3_request_id": request_id,
            "l3_preflight_verdict": "override",
            "l3_override": True,
            "l3_override_reason": reason,
        }, None

    if demand is None:
        if demand_reason.startswith("invalid-budget"):
            kind = "invalid-budget"
        elif demand_reason.startswith("invalid-source-profile"):
            kind = "invalid-source-profile"
        else:
            kind = demand_reason
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-denied", capacity=_capacity_audit_summary(refusal_kind=demand_reason),
        )
        return None, JSONResponse(
            {
                "error": "capacity-preflight-refused",
                "kind": kind,
                "detail": demand_reason,
                "request_id": request_id,
            },
            status_code=409,
        )
    cpu_m, mem_b = demand

    # R3-6: blocking urllib/HTTP reads — offload to the threadpool so the
    # event loop isn't blocked for the duration of the AWX/Prometheus calls.
    ee_reserve = await run_in_threadpool(
        capacity.read_ee_reserve,
        api_url=settings.awx.api_url,
        api_token=settings.awx.api_token,
        ssl_verify=settings.awx.ssl_verify,
        floor_cpu_m=settings.l3.ee_floor_cpu_millicores,
        floor_mem_b=settings.l3.ee_floor_memory_mib * 1024 * 1024,
    )

    supply = await run_in_threadpool(capacity.read_node_supply, prom_url=settings.prometheus.url)
    if not isinstance(supply, capacity.NodeSupply):
        # Fail-closed: no supply data is never treated as fit.
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-denied", capacity=_capacity_audit_summary(refusal_kind=supply),
        )
        return None, JSONResponse(
            {"error": "capacity-preflight-refused", "kind": supply, "request_id": request_id},
            status_code=409,
        )

    result = capacity.evaluate_preflight(
        demand_items=[(key, cpu_m, mem_b)], ee_reserve=ee_reserve, supply=supply,
    )

    if result.verdict == "no-fit":
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="capacity-denied", capacity=_capacity_audit_summary(result),
        )
        return None, JSONResponse(
            {
                "error": "capacity-preflight-refused",
                "kind": "no-fit",
                "report": result.report,
                "text": result.text,
                "request_id": request_id,
            },
            status_code=409,
        )

    return {"l3_request_id": request_id, "l3_preflight_verdict": "fit"}, None


def _build_launch_extra_vars(
    workload: str | None, envelope: dict | None, topology_params: dict | None = None,
) -> dict | None:
    """Merge the #239 workload_slug, the #202 L3 envelope, and the #201 WP3a
    topology_params object into one extra_vars dict.

    Mirrors the pre-existing ``{"workload_slug": workload} if workload else
    None`` contract: an empty result stays ``None`` (bit-compatible with
    pre-#239 launches when L3 itself is disabled), not an empty dict.

    The envelope merges in ALWAYS, including a ``skipped`` verdict —
    ``l3.enabled=False`` is the ONLY condition that produces ``skipped``
    (R2-1/R3-5: an unconfigured Prometheus with L3 enabled is a
    fail-closed REFUSAL, never a skip). Every catalog JT already has
    ``ask_variables_on_launch`` (#239), so an unreferenced var is a no-op
    for playbooks that don't read it. Omitting the envelope on skip would
    mean the launcher can't tell "console run, preflight skipped" from
    "direct run, no console at all", breaking the §3.2 divergence-report's
    request_id correlation.

    ``topology_params`` (umbrella #201 WP3a, spec §3.2) rides as a single
    ``topology_params`` key carrying the WHOLE object unchanged — not
    spread into individual extra_vars keys — per the spec's "the object
    rides extra_vars unchanged" provenance rule. Only present for entries
    with a ``topology_ref`` (see ``_resolve_topology_seam``); absent for
    every other entry, so this stays byte-identical to today for them.
    """
    extra_vars: dict[str, Any] = {}
    if workload:
        extra_vars["workload_slug"] = workload
    if envelope:
        extra_vars.update(envelope)
    if topology_params:
        extra_vars["topology_params"] = topology_params
    return extra_vars or None


async def _resolve_topology_seam(  # noqa: PLR0913
    request: Request,
    user: UserIdentity,
    *,
    settings: Settings,
    entry: CatalogEntry,
    key: str,
    request_id: str,
    reason: str,
) -> tuple[dict | None, JSONResponse | None]:
    """umbrella #201 WP3a — resolve+validate the deploying entry's topology_params.

    Entries without ``topology_ref`` are untouched: returns ``(None, None)``
    immediately, so ``_build_launch_extra_vars`` gets ``topology_params=None``
    and behavior is byte-identical to today (spec §10 WP3a's own
    requirement).

    For a ``topology_ref`` entry: loads+validates the instance
    (``catalog.load_topology_instance``, fail-closed on any malformed
    shape — refuses before any AWX call, same posture as ``_l3_preflight``);
    then resolves ``target_facility`` LIVE from NetBox, replacing the
    catalog instance's illustrative placeholder (dmf-media
    catalog/topology-params.j1.yaml's own comment: "never a literal env
    slug in git"). Exactly one NetBox site is the only legal J1 shape
    (spec §3.4's resolution rule, umbrella issue #201 comment 2026-07-25);
    zero or more than one is refused fail-closed — this seam must never
    guess a facility, and must never let the placeholder ride through to
    AWX.

    Returns ``(topology_params, None)`` — the resolved object, ready to
    merge into extra_vars — to proceed, or ``(None, response)`` to refuse.
    Every refusal path audits via ``_audit_awx_write`` before returning,
    matching ``_l3_preflight``'s convention.
    """
    if not entry.topology_ref:
        return None, None

    topology_params, terr = load_topology_instance(CATALOG_DIR, entry.topology_ref)
    if terr is not None:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="topology-invalid",
        )
        return None, JSONResponse(
            {"error": "topology-invalid", "detail": terr, "request_id": request_id},
            status_code=422,
        )

    if not settings.netbox.configured:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="topology-facility-unavailable",
        )
        return None, JSONResponse(
            {
                "error": "topology-facility-unavailable",
                "detail": "NetBox is not configured — cannot resolve target_facility",
                "request_id": request_id,
            },
            status_code=503,
        )

    try:
        # NetBox read is blocking urllib I/O — off the event loop, same
        # posture as every other NetBox/AWX read in this launch path.
        sites = await run_in_threadpool(
            netbox.list_sites,
            api_url=settings.netbox.api_url,
            api_token=settings.netbox.api_token,
            ssl_verify=settings.netbox.ssl_verify,
        )
    except netbox.NetboxAPIError as exc:
        # #652: str(exc) embeds NetBox's own response body; keep it in the log.
        logger.error(
            "topology facility lookup: NetBox API error (status %s): %s",
            exc.status, _sanitize_audit_field(exc.body),
        )
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="topology-facility-error",
        )
        return None, JSONResponse(
            {"error": "topology-facility-error", "detail": _UPSTREAM_ERROR_MESSAGE, "request_id": request_id},
            status_code=502,
        )

    if len(sites) != 1:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="topology-facility-ambiguous",
        )
        return None, JSONResponse(
            {
                "error": "topology-facility-ambiguous",
                "detail": f"expected exactly 1 NetBox site, found {len(sites)} — refusing rather than guess",
                "site_count": len(sites),
                "request_id": request_id,
            },
            status_code=409,
        )

    site_slug = sites[0].get("slug")
    if not site_slug:
        _audit_awx_write(
            request, user, action="deploy", target=key, request_id=request_id, reason=reason,
            outcome="topology-facility-error",
        )
        return None, JSONResponse(
            {
                "error": "topology-facility-error",
                "detail": "the resolved NetBox site has no slug",
                "request_id": request_id,
            },
            status_code=502,
        )

    resolved = dict(topology_params)
    resolved["target_facility"] = site_slug
    return resolved, None


# uuid4().hex format — a run_id IS the originating deploy op's own
# request_id (umbrella #202 WP2, plan §4.1's request_id correlation).
_RUN_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _facility_busy_check(
    ops_store: OperationStore, *, current_target: str, current_action: str = "deploy",
    current_operation_id: str | None = None,
) -> Operation | None:
    """Advisory single-facility lock (umbrella #202 WP2, plan §4.5 P2-2).

    Console-local ONLY — no network IO, no AWX/Prometheus/k8s call. Scans
    the in-memory ops store for any BLOCKING deploy/teardown/rollback op —
    codex R3-1 REMOVED the old blanket same-target skip: plan §4.5 is
    "one run at a time, full stop" — a DIRTY op (see below) now blocks a
    new dispatch to its OWN target too, not just other targets (e.g. a
    FAILED_ROLLBACK_REQUIRED deploy of catalog key K blocks a NEW
    deploy/teardown of K until the dirty run is resolved). Wired into
    deploy, teardown, AND rollback dispatch (codex R2-6/R3-5 — teardown's
    prior cross-target exemption is also gone, see below).

    The ONLY unconditional skip is the caller's own just-created op
    (``current_operation_id``) — see "Ordering per flow" below for when
    that's even needed at all.

    A blocking op is one that is either genuinely non-terminal
    (``state not in terminal_states(op.action)`` — a run actually in
    flight), OR terminal but DIRTY (``operations.DIRTY_STATES``:
    FAILED_ROLLBACK_REQUIRED / ROLLBACK_INCOMPLETE / RUN_STATUS_UNKNOWN — a
    run that STOPPED but may have left surfaces inconsistent, or whose
    outcome the console lost track of). Dirty blocks expire only with the
    ops store's TTL GC (codex R2-6e) — this is console-advisory only; the
    WP3 launcher lock + snapshot staleness checks are the authoritative,
    non-expiring guard.

    Two narrow exceptions, both scoped to ``current_action == "rollback"``
    (codex R2-6d, refined by R3-1, corrected by R4-1, NARROWED by R5):

    * a blocking op is exempted ONLY when it's the specific DIRTY-
      RECOVERABLE DEPLOY that ``current_target`` (a run_id) is rolling
      back — ALL FOUR must hold: ``op.action == "deploy"``, its OWN
      ``run_id`` (the HYDRATED run identity, codex R3-3 — NOT
      ``request_id``, which is only this console's own dispatch bookkeeping
      id and can diverge from run_id on a reattach) equals
      ``current_target``, AND ``op.state`` is FAILED_ROLLBACK_REQUIRED or
      RUN_STATUS_UNKNOWN (the two states a rollback is actually meant to
      recover from). codex R5: a prior draft exempted on run_id-match
      alone, regardless of action/state — over-broad in three ways a
      single "rollback of run R" dispatch could hit: (1) a RUNNING (still
      LIVE, not yet dirty) deploy with run_id R would have been wrongly
      exempted, letting a rollback proceed concurrently with a deploy
      that hasn't even finished yet — one run at a time means a rollback
      of a live run must wait for it to reach a terminal (dirty) state,
      not race it; (2) a ROLLBACK_INCOMPLETE op (action=="rollback") whose
      OWN run_id happens to COINCIDENTALLY equal some unrelated
      current_target R (run_id is just that rollback's own dispatch
      correlator, an arbitrary hex32 — see ``_run_rollback_operation``)
      would have wrongly exempted itself from blocking a genuinely
      unrelated new rollback of R; (3) same collision for a
      RUN_STATUS_UNKNOWN teardown. Only a DEPLOY op's run_id is ever a
      real snapshot-identity claim a rollback command legitimately
      targets; a rollback/teardown op's run_id is just its own
      housekeeping correlator and must never be treated as "the run it
      recovers". Harmless for deploy/teardown dispatch, where
      ``current_target`` is a catalog key and can never equal a run_id's
      uuid4-hex shape.
    * a blocking op that is ROLLBACK_INCOMPLETE AND shares the SAME target
      (i.e. a PRIOR rollback attempt for this exact run_id) is exempted —
      a retry of an incomplete rollback for the same run must not be
      blocked by its own previous incomplete attempt. This is narrower
      than the old blanket same-target skip: it applies ONLY to
      ROLLBACK_INCOMPLETE + only when retrying that SAME rollback, not to
      any other same-target dirty state.

    Ordering per flow (codex R3-1 — prefer checking BEFORE creating an op,
    which needs no self-skip and no un-wedge-on-refusal dance):

    * Rollback (async + sync): the dedupe here is a plain (non-exclusive)
      ``get_or_create`` — the caller peeks via ``ops_store.find_active``
      first; if that WOULD reattach, the facility check is skipped
      entirely (a reattach is never facility-gated) and ``get_or_create``
      runs directly. If it would NOT reattach, the facility check runs
      FIRST, with ``current_operation_id=None`` — nothing has been created
      yet, so there's nothing to self-skip and nothing to un-wedge on a
      refusal.
    * Deploy/teardown (async): dedupe is ``get_or_create_exclusive``, which
      atomically resolves reattach-vs-conflict-vs-create in one locked
      pass — there's no race-free way to peek "would this create fresh"
      without either duplicating that logic or introducing a genuine
      TOCTOU gap in the conflict check itself. These flows keep the
      pre-existing order (create first, then facility-check with
      ``current_operation_id=op.operation_id`` to self-skip, un-wedging to
      ERROR on a refusal) — the safer choice given get_or_create_exclusive
      is the one place here that guards a genuine invariant (deploy XOR
      teardown), not just advisory dedupe.
    * Deploy/teardown (sync): no ops-store dedupe happens before dispatch
      at all (the sync flow's own idempotency guard is AWX-side, via
      ``find_active_job_for_template``) — an Operation is only created
      AFTER a successful launch (codex R2-5). So the facility check
      already runs before any op exists here; ``current_operation_id`` is
      always None.

    "Advisory" (plan §4.5): the launcher tier (WP3) recomputes and enforces
    the real facility run-lock in-cluster; this is only the early,
    best-effort, console-local heads-up — it can race (TOCTOU) and is
    never the authoritative lock.
    """
    for op in ops_store.list_all():
        if op.operation_id == current_operation_id:
            continue
        if op.action not in ("deploy", "teardown", "rollback", "finalise-purge"):
            continue
        if (
            current_action == "rollback"
            and op.action == "deploy"
            and op.run_id == current_target
            and op.state in (OperationState.FAILED_ROLLBACK_REQUIRED, OperationState.RUN_STATUS_UNKNOWN)
        ):
            continue
        if (
            current_action == "rollback"
            and op.target == current_target
            and op.state == OperationState.ROLLBACK_INCOMPLETE
        ):
            continue
        is_dirty = op.state in DIRTY_STATES
        if op.state in terminal_states(op.action) and not is_dirty:
            continue
        return op
    return None


# AWX job statuses: a job that has stopped, and one that has not.
_JOB_FINISHED = frozenset({"successful", "failed", "canceled", "error"})
_JOB_RUNNING = frozenset({"new", "pending", "waiting", "running"})


# What a facility-busy 409 tells the caller about its blocker (dmfdeploy/dmfdeploy#311).
# ``message`` is the sentence; a dirty blocker also carries ``message_detail``.
_FACILITY_BUSY_TEXTS = {
    "dirty": (
        "An earlier operation that was not confirmed clean blocks this action.",
        "An administrator can acknowledge it. The console also forgets the operation when it restarts, "
        "or at its first check more than an hour after the operation last changed.",
    ),
    "running": (
        "Another operation is still in progress on this facility, so this action did not start. "
        "Retry after it finishes.",
        None,
    ),
    "hidden": ("Another operation blocks this facility, so this action did not start.", None),
}


def _facility_busy_body(blocking: Operation, request_id: str, *, visible: bool = True) -> dict:
    """The 409 body for a facility-busy refusal. ``visible=False`` names no blocker."""
    body: dict = {"error": "facility-busy", "advisory": True, "request_id": request_id}
    if not visible:
        return {**body, "message": _FACILITY_BUSY_TEXTS["hidden"][0]}
    message, detail = _FACILITY_BUSY_TEXTS["dirty" if blocking.state in DIRTY_STATES else "running"]
    body.update(blocking_operation=blocking.to_dict(), message=message)
    if detail:
        body["message_detail"] = detail
    return body


# umbrella dmf-cms#108 fix-round 4: moved to log_safety.py, its own module
# with no imports of anything else in this package, so leaf modules main.py
# itself imports FROM (catalog.py, media_workloads.py, switch_source.py)
# can use the SAME sanitizer without a circular import. Aliased back to
# this name so none of this module's many existing call sites needed
# touching. See log_safety.sanitize_audit_field for the full reasoning.
_sanitize_audit_field = sanitize_audit_field

# #430: the client-facing text for an upstream (AWX / Authentik) HTTP error.
# The upstream body is untrusted and may carry internal detail, so it goes to
# the server log only.
_UPSTREAM_ERROR_MESSAGE = "upstream request failed"


def _awx_degraded_reason(exc: BaseException, *, autoscale_enabled: bool) -> str:
    """Reason token for an AWX that did not answer (#292).

    Same vocabulary as ``/api/changes/jobs``: a refused connection under
    autoscale is the scale-to-zero signature (``awx-not-running``); anything
    else that never produced a response is ``awx-unreachable``.
    """
    if autoscale_enabled and is_connection_refused(exc):
        return "awx-not-running"
    return "awx-unreachable"


def _upstream_error_response(
    exc: Exception, *, source: str, request_id: str | None = None
) -> JSONResponse:
    """Return a stable error body for an upstream ``*APIError``; log the detail."""
    status = int(getattr(exc, "status", 502))
    logger.error(
        "%s API error (status %s): %s",
        source, status, _sanitize_audit_field(str(getattr(exc, "body", ""))),
    )
    payload: dict[str, object] = {"error": _UPSTREAM_ERROR_MESSAGE, "upstream": source}
    if request_id is not None:
        payload["request_id"] = request_id
    return JSONResponse(payload, status_code=status)


_INVENTORY_WRITE_REFUSAL_DETAIL = {
    "inventory-stale": (
        "The facility inventory could not be read just now, so the console cannot confirm "
        "it is current. No change was sent. Retry after the inventory has been read again."
    ),
    "inventory-degraded": (
        "The facility inventory could not be read, so the console cannot confirm what is "
        "deployed. No change was sent. Retry after the inventory has been read again."
    ),
}


async def _inventory_write_refusal(
    request: Request, user: UserIdentity, request_id: str
) -> JSONResponse | None:
    """Refuse a write unless this process has a successful inventory read for the caller's scope.

    Every mutating catalog and media-workloads route calls this once, so a
    stale or unread inventory licenses no write whatever client sent it.
    Returns the 409 response, or None when the write may proceed. A scope
    this process has not read yet is read first, through the normal grouped
    read, so a restart cannot open a window where NetBox is unreachable and
    a write is still accepted; that read is bounded by
    ``media_workloads.COLD_READ_TIMEOUT_SECONDS`` and a timeout refuses. The
    route writes its own audit line with the literal outcome
    ``inventory-unconfirmed``; the response body says whether the read is
    stale or degraded. See ``media_workloads.inventory_write_block`` for what
    counts as blocked.
    """
    settings = request.app.state.settings
    if not settings.netbox.configured:
        return None
    netbox_url = settings.netbox.api_url
    tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
    try:
        # On a timeout the request stops waiting; the read finishes in the background.
        await asyncio.wait_for(
            anyio.to_thread.run_sync(
                media_workloads.ensure_inventory_read,
                netbox_url,
                tenant_slugs,
                functools.partial(
                    media_workloads.list_workloads_grouped,
                    netbox_url,
                    settings.netbox.api_token,
                    settings.netbox.ssl_verify,
                    tenant_slugs,
                    settings.prometheus.url if settings.prometheus.configured else "",
                    settings.mxl.sidecar_namespaces,
                    settings.mxl.sidecar_ports,
                    catalog_dir=CATALOG_DIR,
                ),
                abandon_on_cancel=True,
            ),
            timeout=media_workloads.COLD_READ_TIMEOUT_SECONDS,
        )
        code = media_workloads.inventory_write_block(netbox_url, tenant_slugs, require_read=True)
    except (asyncio.TimeoutError, TimeoutError):
        code = "inventory-degraded"
    if code is None:
        return None
    return JSONResponse(
        {
            "error": code,
            "detail": _INVENTORY_WRITE_REFUSAL_DETAIL[code],
            "request_id": request_id,
        },
        status_code=409,
    )


def _audit_awx_write(  # noqa: PLR0913
    request: Request,
    user: UserIdentity,
    *,
    action: str,
    target: str,
    request_id: str,
    reason: str,
    outcome: str,
    workload: str | None = None,
    capacity: str | None = None,
    linked_request_id: str | None = None,
) -> None:
    """Emit the C5 quartet audit line for a DMF-initiated AWX write.

    deploy / teardown / launch are consequential automated actions, so they
    carry a durable record: actor + effective role + request-id + reason +
    outcome. ``real_role`` is included only when a
    view-as downgrade is active, so an admin acting-as-viewer stays attributable
    (B+E composition). The structured log line is the audit record until the
    console-local Activity lane subsumes it (#174).

    Scope (codex WP-E P2-4): the C5 quartet is recorded HERE (the dmf-cms log +
    the console-local Activity record), NOT injected into AWX job ``extra_vars``.
    The console is the authoritative audit surface (ADR-0028); threading C5
    into AWX itself is deferred.

    ``workload`` (#239) records what was requested, not just target=key — an
    optional trailing field, blank when omitted, so existing callers (launch,
    teardown) need no changes.

    ``capacity`` (#202 WP1) is a compact budget-numbers summary for
    ``capacity-override``/``capacity-denied`` outcomes (plan §3.3: "the C5
    quartet ... + the budget numbers") — same optional-trailing-field pattern
    as ``workload``, blank when omitted.

    ``linked_request_id`` (dmfdeploy/dmfdeploy#419, gate round 5, lkirc):
    ``None`` (the default) omits the trailing field entirely, same as
    every existing caller today — no behavior change for them. Callers
    that DO pass it are correlating this line to a DIFFERENT run's own
    stable identity, the same trailing-field mechanism
    ``_maybe_auto_trigger_rollback``/``_audit_watch_terminal`` already use
    from outside this function (hand-assembled there because they run
    with no ``Request``); this is the ONE caller of ``_audit_awx_write``
    itself that needs it, for the reattach case — see the deploy/teardown
    reattach call sites' own comments for why. audit_events.py's
    ``_parse_new_format_line`` gates which (action, outcome) pairs may
    carry it; passing it from a call site that isn't on that allowlist
    produces a line the reader drops entirely (fails closed, same as any
    other malformed trailing field), never a silently-ignored value.
    """
    # gate round 6 (lkirc, PR review): the invariant "an audit row that
    # describes an EXISTING operation must carry that operation's
    # identity" has now been forgotten independently at two call sites in
    # a row (reattached, round 5; already-active, round 6) — remembering
    # harder at each call site is not a fix. Enforced HERE instead, once,
    # against audit_events.REFERENCES_EXISTING_OPERATION_TOKENS (derived
    # from that module's own dispatch-token vocabulary, never a second
    # copy that could drift). Scoped to deploy/teardown only — the only
    # actions this lane's terminal join covers this round; launch/
    # rollback/finalise-purge emit these SAME tokens but have no join to
    # ever consume the link, so requiring one there would be unenforceable
    # ceremony with no reader, not a real fix, and touching those four
    # call sites is outside this round's scope.
    #
    # Logged, never raised: _audit_awx_write is called synchronously,
    # inline, from every one of its ~40 call sites with NO exception
    # handling around any of them — for a reattach/already-active branch
    # specifically, the underlying operation has ALREADY succeeded (an
    # existing op was correctly found) by the time this runs, so letting
    # a bug HERE turn into a raised exception would abort an
    # already-successful response with a spurious 500, trading a
    # correlation gap for a broken request — strictly worse. The row is
    # still written (unjoinable, same degraded shape the bug already
    # produced — but now VISIBLE rather than silent) and this exact log
    # line is what a dedicated test asserts against, so a THIRD omission
    # fails the test suite, not a live request.
    if (
        action in ("deploy", "teardown")
        and outcome in audit_events.REFERENCES_EXISTING_OPERATION_TOKENS
        and not linked_request_id
    ):
        logger.error(
            "audit: %s outcome=%r references an existing operation but was "
            "written with no linked_request_id -- this row can never receive "
            "its terminal outcome (request_id=%s target=%s)",
            action, outcome, request_id, _sanitize_audit_field(target),
        )

    real = session_user(request.session)
    real_role = real.role if (real is not None and request.session.get("view_as")) else ""
    # dmfdeploy/dmf-cms#140 (operator ruling 2026-09-03, revised same
    # day after codex found two live data-loss defects in the first
    # version of this fix): target/actor/reason/workload/capacity are
    # quoted with %r, the SAME repr treatment reason has always had — not
    # merely control-character-escaped (_sanitize_audit_field, staying on
    # one physical stdout line) but genuinely unambiguous to re-split by
    # field. Do NOT ALSO route these through _sanitize_audit_field first:
    # repr() already escapes every control character it contains (that's
    # what makes it safe to log at all), and pre-escaping before repr'ing
    # would double-escape a literal newline into text that reads as an
    # escape sequence rather than what was actually sent — reason has
    # never been sanitized for exactly this reason. workload/capacity
    # default to "" (never the literal text "None") when omitted, same as
    # before. actor is quoted as of THIS revision (it was left plain in
    # the first version): user.subject is an IdP claim that
    # user_from_claims never validates, and this field is parsed BEFORE
    # target in the reader's classification scan — see audit_events.py's
    # module STATUS NOTE for the full reasoning.
    #
    # The leading `fmt=2` token is a POSITIONAL DISPATCH MARKER, not a
    # data field — it tells the reader this line uses the one grammar it
    # accepts, so it never has to infer the grammar from any field's own
    # content (the root cause of the defects codex found). There is no
    # second grammar to dispatch to: a line without a valid `fmt=2`
    # marker is dropped, not parsed by a weaker fallback — an operator
    # decision (2026-09-03) once a forged pre-marker line and a
    # legitimate one were proven byte-identical, making retained
    # pre-marker lines fundamentally unauthenticatable. See
    # audit_events.py's module STATUS NOTE and parse_awx_write_line for
    # the dispatch itself.
    fmt = (
        "awx write: fmt=2 action=%s actor=%r role=%s real_role=%s request_id=%s "
        "target=%r reason=%r outcome=%s workload=%r capacity=%r"
    )
    fmt_args = [
        action,
        user.subject,
        user.role,
        real_role,
        request_id,
        target,
        reason,
        outcome,
        workload or "",
        capacity or "",
    ]
    if linked_request_id is not None:
        fmt += " linked_request_id=%s"
        fmt_args.append(linked_request_id)
    audit_logger.info(fmt, *fmt_args)


def _bootstrap_console_groups(settings: Settings) -> None:
    """Seed dmf-console-* groups and assign bootstrap user to admin (startup only)."""
    if not settings.authentik.configured:
        logger.info("Authentik API not configured — skipping console group bootstrap")
        return

    logger.info("Authentik API configured — bootstrapping DMF Console groups")
    seed_groups = [next(iter(ROLE_GROUPS[role])) for role in ROLE_ORDER]
    seed_groups.append(MEDIA_ENGINEERS_GROUP)
    for name in seed_groups:
        try:
            created = ensure_group(
                api_url=settings.authentik.api_url,
                api_token=settings.authentik.api_token,
                name=name,
            )
            if created:
                logger.info("Created Authentik group: %s", name)
            else:
                logger.info("Group already exists: %s", name)
        except (AuthentikAPIError, OSError) as exc:
            # OSError covers urllib URLError (DNS/TLS/connection). Group seeding is
            # best-effort at startup; a transient Authentik back-channel failure
            # must not crashloop the console.
            # umbrella dmf-cms#108 fix-round 4: exc may be AuthentikAPIError,
            # whose str() embeds its own raw response body.
            logger.warning("Failed to ensure group %s: %s", name, _sanitize_audit_field(str(exc)))

    # Assign the bootstrap user (from dev login settings) to dmf-console-admin
    bootstrap_user = settings.dev_username
    if bootstrap_user:
        try:
            added = add_user_to_group(
                api_url=settings.authentik.api_url,
                api_token=settings.authentik.api_token,
                username=bootstrap_user,
                group_name="dmf-console-admin",
            )
            if added:
                logger.info("Added bootstrap user '%s' to dmf-console-admin", bootstrap_user)
            else:
                logger.info("Bootstrap user '%s' already in dmf-console-admin or not found", bootstrap_user)
        except (AuthentikAPIError, OSError) as exc:
            logger.warning(
                "Failed to assign bootstrap user to dmf-console-admin: %s", _sanitize_audit_field(str(exc)),
            )


def _start_console_group_bootstrap(settings: Settings) -> threading.Thread:
    """Seed the console groups without holding up startup or shutdown.

    Running it before the app serves let a slow Authentik (five calls, up to
    15 s each) outlast the liveness probe, so the pod restarted before it ever
    answered. It runs on a daemon thread, not the request worker pool, whose
    threads keep the process alive until their current call returns.

    A late seeding only delays two things: /api/admin/groups listing the
    console groups, and the bootstrap user joining the admin group.
    """
    def run() -> None:
        try:
            _bootstrap_console_groups(settings)
        except Exception as exc:
            logger.warning("console group bootstrap failed: %s", _sanitize_audit_field(str(exc)))

    thread = threading.Thread(target=run, name="console-group-bootstrap", daemon=True)
    thread.start()
    return thread


@asynccontextmanager
async def lifespan(app: FastAPI):
    _start_console_group_bootstrap(app.state.settings)
    app.state.operations = OperationStore(ttl_seconds=3600)
    app.state.operation_tasks: set[asyncio.Task] = set()
    # Watchers live in this process. The audit read compares a dispatch row's
    # time with this instant: an older row with no outcome is one this
    # process cannot vouch for.
    app.state.started_ns = time.time_ns()
    # umbrella #201 WP5: a dedicated store, not folded into OperationStore —
    # see switch_source.SwitchCommandStore's own docstring for why.
    app.state.switch_commands = SwitchCommandStore(ttl_seconds=3600)
    yield


async def _post_wake_template_lookup(settings, name: str) -> dict | None:
    """Resolve a job template on the FIRST authenticated call after a wake (#295).

    Every ``ensure_awx_awake`` → first-authenticated-AWX-call sequence in
    this module goes through here, so the post-wake policy is defined in one
    place instead of being re-derived (or forgotten) per operation.

    Why a deadline and not another attempt count: the reproduced failure was
    a bare Django 500 on this exact call ~13s after dispatch, while the old
    3-attempt/fixed-3s wrapper had already given up at ~6s. The helper-side
    readiness gate is best-effort by construction (different identity,
    different path), so this is the definitive race-closer — see
    ``awx.call_with_readiness_retry``.

    Safe to retry because it is a GET. The launch POST that follows is NOT,
    and is deliberately sent exactly once.
    """
    return await run_in_threadpool(
        call_with_readiness_retry,
        functools.partial(
            lookup_job_template_by_name,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            name=name,
            ssl_verify=settings.awx.ssl_verify,
        ),
    )


async def _job_status_or_none(settings, job_id: int | None) -> str | None:
    """An AWX job's status, or None if it cannot be read.

    With autoscale on, wakes AWX first and retries the read as the other
    post-wake reads do (#295). Any failure means "not proven finished".
    """
    if job_id is None or not settings.awx.configured:
        return None

    def read_job(timeout: float | None = None):
        return get_job_status(
            api_url=settings.awx.api_url, api_token=settings.awx.api_token,
            job_id=job_id, ssl_verify=settings.awx.ssl_verify,
        )

    try:
        if settings.awx_autoscale.enabled:
            await run_in_threadpool(
                ensure_awx_awake,
                helper_url=settings.awx_autoscale.helper_url,
                bearer_token=settings.awx_autoscale.bearer_token,
                max_startup_wait=settings.awx_autoscale.max_startup_wait,
            )
            return (await run_in_threadpool(call_with_readiness_retry, read_job)).status
        return (await run_in_threadpool(read_job)).status
    except Exception as exc:  # noqa: BLE001 - any failure to read the job means "not proven finished"
        logger.warning("acknowledge: job read failed: %s", _sanitize_audit_field(str(exc)))
        return None


async def _run_launch_operation(app: FastAPI, operation_id: str, workflow_name: str) -> None:
    """Background task to wake AWX and launch a workflow job."""
    settings = app.state.settings
    ops_store = app.state.operations

    try:
        # Wake AWX (threadpooled to avoid blocking event loop)
        await run_in_threadpool(
            ensure_awx_awake,
            helper_url=settings.awx_autoscale.helper_url,
            bearer_token=settings.awx_autoscale.bearer_token,
            max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )

        # Update state to launching
        ops_store.update(operation_id, state=OperationState.LAUNCHING)

        # Lookup job template — first authenticated call after the wake (#295)
        template = await _post_wake_template_lookup(settings, workflow_name)
        if template is None:
            ops_store.update(
                operation_id,
                state=OperationState.ERROR,
                error=f"AWX job template not found: {workflow_name}",
            )
            return

        # Check for existing active job (idempotency)
        active_job_id = await run_in_threadpool(
            find_active_job_for_template,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
        )
        if active_job_id is not None:
            ops_store.update(
                operation_id,
                state=OperationState.LAUNCHED,
                job_id=active_job_id,
            )
            return

        # Launch job
        job_id = await run_in_threadpool(
            launch_job,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
        )

        ops_store.update(
            operation_id,
            state=OperationState.LAUNCHED,
            job_id=job_id,
        )
    except AWXAutoscaleError as exc:
        # Log raw error server-side only, sanitize for client. umbrella
        # dmf-cms#108 fix-round 4: exc.body is upstream-supplied — AWX's
        # (or the autoscale helper's) own raw response body — the same
        # "upstream response content" category as the Authentik exc.body
        # fixed above. Every one of this action's sibling handlers below
        # (deploy/teardown/rollback/finalise-purge × autoscale/API-error)
        # carries the identical pattern and gets the identical fix; not
        # re-explained at each one.
        logger.error("AWX autoscale error in launch operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX wake failed",
        )
    except AWXAPIError as exc:
        # Log raw error server-side only, sanitize for client
        logger.error("AWX API error in launch operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX API error while launching",
        )
    except Exception as exc:
        logger.exception("Unexpected error in launch operation %s", operation_id)
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="Unexpected error while launching",
        )


# AWX job statuses that are terminal — mirrors AWXJobInfo.is_done's set.
_TERMINAL_JOB_STATUSES = {"successful", "failed", "canceled", "error"}

# See the module docstring's "L3 outcome marker contract" (umbrella #202
# WP2 §4.6, transport revised WP3 R2b) for the full shape this parses.
_L3_OUTCOME_RE = re.compile(r"^DMF_L3_OUTCOME: (?P<token>[a-z0-9_-]+)(?: (?P<kv>.*))?$")

# R2b: the dedicated ansible.builtin.debug task name every DMF_L3_OUTCOME
# emission routes through (roles/l3_run_guard/tasks/_emit_outcome.yml in
# dmf-runbooks) — the job-events fetch is anchored to THIS exact name, not
# just the marker string's own shape, so an identically-formatted string
# emitted by some other, differently-named task is structurally invisible
# to this contract (the provenance binding codex demanded).
_L3_OUTCOME_TASK_NAME = "dmf-l3-outcome"

# codex R2-3: tokens meaning the launcher refused BEFORE mutating anything —
# a started-then-failed DEPLOY carrying one of these is not dirty, it just
# never got past its own preflight. See _watch_job_operation. R2b: extended
# with the launcher's two new pre-lock/pre-mutation refusal tokens
# (preflight-error, lock-unavailable) — post-mutation-failed is
# DELIBERATELY excluded, see the module docstring.
_PRE_MUTATION_TOKENS = frozenset({
    "facility-busy", "lock-unavailable", "preflight-error",
    "no-fit", "missing-budget", "no-snapshot", "stale-snapshot",
})

# codex R2-9/R3-7 §6 public-safety: the outcome marker's optional kv
# detail is untrusted text straight from a job's own stdout — only these
# specific keys, each with its OWN strict per-key value rule (never a
# shared generic charset — R3-7 killed the prior draft's broad
# [A-Za-z0-9_.,:/-] pattern, which let dot/colon-shaped values through and
# could leak an IP-shaped string). Everything else is silently dropped,
# never partially-included. R3-7's original "detail" key was a FREE-TEXT
# field (any charset-matching string) — that one is still gone entirely.
# R3b (umbrella #202 WP3, codex round-2, the cross-repo gap R3a's own
# report flagged) brought 'detail' back, but as a CLOSED ENUM, not free
# text — the launcher's own refusal paths need SOME way to surface their
# specific reason, and a frozen enum carries zero free-text risk (no
# dots/colons/slashes can ever ride in this way — the R3-7 posture holds,
# this is not a relaxation of it).
#
# R5b (umbrella #202 WP3 R5b, codex round-4 P2-2): _KV_DETAIL_TOKENS
# re-enumerated from the ACTUAL staged dmf-runbooks tree (every literal
# `detail=<x>` kv value grepped from roles/l3_run_guard/tasks/*.yml after
# R5a), not carried forward from memory — R4 already found the enum had
# silently drifted behind the runbooks' own emissions once (missing
# snapshot-race/helm-values-fetch-failed/reserved-var-run-id); this is
# the same drift class, now closed with tests/test_l3_token_registry.py's
# own cross-repo-aware registry test rather than trusted to stay in sync
# by hand a second time. The 'snapshot' kv key (and its own
# _KV_SNAPSHOT_TOKENS enum) is REMOVED entirely — see the module
# docstring's own R5b paragraph for why.
#
# umbrella #320/#321: the frozenset itself now lives in l3_detail_tokens.py
# (re-exported here as _KV_DETAIL_TOKENS for every existing call site) so
# switch_source.py's new switch-outcome parser can validate a
# DMF_L3_SWITCH_OUTCOME refused detail value against the SAME allowlist without a
# circular import (main.py already imports switch_source.py). The set now
# also carries the switch/topology detail values dmf-runbooks 0.4.3 emits
# for the switch play (switch-*, topology-*) — see l3_detail_tokens.py's
# own docstring.
_KV_ALLOWED_KEYS = frozenset({"surfaces", "request_id", "run_id", "detail"})
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_KV_SURFACES_ALLOWED = frozenset({"netbox", "helm", "monitoring"})
_KV_DETAIL_TOKENS = l3_detail_tokens.KV_DETAIL_TOKENS
_KV_MAX_LEN = 500


def _kv_value_ok(key: str, value: str) -> bool:
    """Per-key strict value validation (codex R3-7, enum key added R3b,
    re-enumerated R5b) — no shared charset; the enum key accepts ONLY its
    frozen member set, never an arbitrary string."""
    if key in ("request_id", "run_id"):
        return bool(_HEX32_RE.fullmatch(value))
    if key == "surfaces":
        parts = value.split(",")
        return bool(parts) and all(p in _KV_SURFACES_ALLOWED for p in parts)
    if key == "detail":
        return value in _KV_DETAIL_TOKENS
    return False


def _sanitize_kv(kv: str | None) -> str | None:
    """Allow-list the outcome marker's kv detail with PER-KEY strict value
    rules (codex R2-9, tightened by R3-7, enum key added R3b,
    re-enumerated R5b).

    ``kv`` is space-separated ``key=value`` tokens straight from a job's
    stdout — untrusted free text. Only tokens whose key is in
    ``_KV_ALLOWED_KEYS`` AND whose value passes that key's OWN validator
    (``_kv_value_ok`` — request_id/run_id must fullmatch a bare 32-char
    lowercase hex uuid; surfaces must be a comma-joined subset of
    ``_KV_SURFACES_ALLOWED``; detail must be an exact member of its own
    frozen enum, ``_KV_DETAIL_TOKENS``) survive; a malformed token (no
    ``=``, disallowed key, or a value that fails its key's rule) is
    dropped, not partially kept or escaped. The reassembled result is
    capped at ``_KV_MAX_LEN`` chars. Returns
    ``None`` if nothing survives (an absent kv, or a kv that was entirely
    noise).
    """
    if not kv:
        return None
    kept = []
    for token in kv.split():
        key, sep, value = token.partition("=")
        if not sep or key not in _KV_ALLOWED_KEYS or not _kv_value_ok(key, value):
            continue
        kept.append(f"{key}={value}")
    if not kept:
        return None
    return " ".join(kept)[:_KV_MAX_LEN]


async def _fetch_l3_outcome_from_events(app: FastAPI, job_id: int) -> tuple[str | None, str | None]:
    """Fetch a job's ``dmf-l3-outcome`` task events and parse the marker.

    R2b (codex round-1 P1-2): replaces the WP3-D stdout-tail approach
    entirely — the marker is fetched via AWX job events, filtered to the
    dedicated ``_L3_OUTCOME_TASK_NAME`` task, never by scanning stdout.
    This binds the contract to STRUCTURE (a specific task's own events),
    not TEXT POSITION — an identically-formatted ``DMF_L3_OUTCOME: ...``
    string emitted by some OTHER, differently-named task's own debug
    output is invisible here: both because ``get_job_events_for_task``
    already asks AWX to filter server-side by task name, AND (defense in
    depth) because this function separately re-checks each event's own
    ``task`` field against ``_L3_OUTCOME_TASK_NAME`` before ever looking at
    its ``msg`` — which a stdout-tail scan could never guarantee at all.

    Tolerates ``get_job_events_for_task`` failure (network error, events
    not yet available, the job template never running the named task at
    all, ...): returns ``(None, None)`` rather than raising — a missing
    outcome must never crash the watcher; ``l3_outcome`` just stays unset
    and the AWX job status remains the fallback source of truth. Each
    event's own shape is validated defensively (dict checks at every
    level) since it's untrusted data straight from the AWX API — a
    malformed/missing ``event_data``/``res``/``msg`` chain on any one
    event also falls through to ``(None, None)`` for that event, never a
    crash.

    Multiple events for the task (should not normally happen — the
    emitter task runs exactly once per play — but the wire contract
    doesn't forbid a caller from including it more than once): the LAST
    event (AWX's own ``order_by=counter`` ordering) wins, same "last one
    wins" semantics as the old stdout-based contract had for multiple
    marker lines.

    The returned kv (if any) has already been through ``_sanitize_kv`` —
    every caller gets the sanitized form for free, there is no raw-kv path.
    """
    settings = app.state.settings
    try:
        events = await run_in_threadpool(
            get_job_events_for_task,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_id=job_id,
            task_name=_L3_OUTCOME_TASK_NAME,
            ssl_verify=settings.awx.ssl_verify,
        )
    except Exception:
        return None, None

    if not events:
        return None, None

    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        # Defense in depth: even though get_job_events_for_task already
        # asked AWX to filter server-side by task name, re-check each
        # event's own ``task`` field here too — an identically-formatted
        # DMF_L3_OUTCOME string on a DIFFERENTLY-named task's event must
        # never match, regardless of how it ended up in this list (the
        # provenance binding is "this exact task", not "any event whose
        # msg happens to look right").
        if event.get("task") != _L3_OUTCOME_TASK_NAME:
            continue
        event_data = event.get("event_data")
        if not isinstance(event_data, dict):
            continue
        res = event_data.get("res")
        if not isinstance(res, dict):
            continue
        msg = res.get("msg")
        if not isinstance(msg, str):
            continue
        match = _L3_OUTCOME_RE.match(msg.strip())
        if match:
            token, kv = match.group("token"), match.group("kv")
            return token, _sanitize_kv(kv)

    return None, None


# umbrella #347 (Arc 2b): finalise-purge's OWN marker — a genuinely separate
# contract from DMF_L3_OUTCOME above (different task name, different tiny
# vocabulary: success|refused — see roles/l3_run_guard/tasks/
# _emit_purge_outcome.yml on dmf-runbooks branch arc2b-finalise-purge for the
# full non-forgeability argument). Read via job events, anchored to this
# task name, exactly like _L3_OUTCOME_RE/_fetch_l3_outcome_from_events —
# never conflated with that marker's own vocabulary or task.
_L3_PURGE_OUTCOME_RE = re.compile(r"^DMF_L3_PURGE_OUTCOME: (?P<token>[a-z0-9_-]+)(?: (?P<kv>.*))?$")
_L3_PURGE_OUTCOME_TASK_NAME = "dmf-l3-purge-outcome"


async def _fetch_l3_purge_outcome_from_events(app: FastAPI, job_id: int) -> tuple[str | None, str | None]:
    """Fetch a finalise-purge job's ``dmf-l3-purge-outcome`` task events and
    parse the ``DMF_L3_PURGE_OUTCOME`` marker (umbrella #347).

    Byte-for-byte the same task-name-anchored, job-events-only fetch
    discipline as ``_fetch_l3_outcome_from_events`` (see that function's own
    docstring for the full defensive-parsing rationale) — same "last event
    wins", same per-level dict validation, same tolerance of the AWX fetch
    itself failing. The only difference is the task name and marker regex,
    since finalise-purge is a structurally different, NetBox-only action
    with its own small vocabulary.

    Provenance ONLY — unlike the rollback marker, this token/kv is never
    authoritative for the operation's own outcome. The fresh post-job NetBox
    re-read (``media_workloads.purge_residue_present``) is the sole absence
    authority (Console Constitution Art. 1); see ``_watch_job_operation``'s
    finalise-purge branch.
    """
    settings = app.state.settings
    try:
        events = await run_in_threadpool(
            get_job_events_for_task,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_id=job_id,
            task_name=_L3_PURGE_OUTCOME_TASK_NAME,
            ssl_verify=settings.awx.ssl_verify,
        )
    except Exception:
        return None, None

    if not events:
        return None, None

    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        if event.get("task") != _L3_PURGE_OUTCOME_TASK_NAME:
            continue
        event_data = event.get("event_data")
        if not isinstance(event_data, dict):
            continue
        res = event_data.get("res")
        if not isinstance(res, dict):
            continue
        msg = res.get("msg")
        if not isinstance(msg, str):
            continue
        match = _L3_PURGE_OUTCOME_RE.match(msg.strip())
        if match:
            token, kv = match.group("token"), match.group("kv")
            return token, _sanitize_kv(kv)

    return None, None


# dmfdeploy/dmfdeploy#390 (Phase 1, "the throbber"): a THIRD, genuinely
# separate marker contract — dmf-runbooks' roles/l3_run_guard/tasks/
# _emit_milestone.yml emits these from a task literally named
# 'dmf-l3-milestone', same transport/parse shape as DMF_L3_OUTCOME/
# DMF_L3_PURGE_OUTCOME above (task-name-anchored job events, never stdout).
# Structurally different from both of those, though: this marker reports
# IN-FLIGHT PROGRESS, never a run's terminal outcome, and is fetched
# repeatedly DURING a run (see the poll site in _watch_job_operation below),
# not once at terminal. No kv — the vocabulary is deliberately small, flat,
# and closed; it carries no per-run detail.
_L3_MILESTONE_RE = re.compile(r"^DMF_L3_MILESTONE: (?P<token>[a-z0-9_-]+)$")
_L3_MILESTONE_TASK_NAME = "dmf-l3-milestone"

# The milestone vocabulary, in EMISSION ORDER, per watched action — must
# match dmf-runbooks' own call sites exactly (roles/l3_run_guard/tasks/
# _emit_milestone.yml's callers in playbooks/launch-*.yml and
# playbooks/teardown-*.yml). Only the two Placement-1 actions (decisions-
# file §3) get milestone polling at all — "rollback"/"finalise-purge" have
# no entry here and are never polled for this (see the guard at the
# _watch_job_operation call site).
#
# Deliberately NOT hard-coded to "exactly three" anywhere below — every
# consumer derives its bound from len(...) / tuple.index(...), so adding a
# fourth token to either tuple here (paired with one more _emit_milestone
# call on the dmf-runbooks side) is the whole change; no other logic needs
# to move.
_L3_MILESTONE_ORDER: dict[str, tuple[str, ...]] = {
    "deploy": ("preflight-passed", "provisioning", "configuring"),
    "teardown": ("preflight-passed", "tearing-down", "finalising"),
}


async def _fetch_l3_milestone_from_events(app: FastAPI, job_id: int) -> str | None:  # noqa: C901
    """Fetch a job's ``dmf-l3-milestone`` task events and return the latest
    (highest-``counter``) milestone token, or ``None``.

    Same defensive-parsing discipline as ``_fetch_l3_outcome_from_events``
    (per-level dict validation, a defense-in-depth per-event task-name
    re-check even though ``get_job_events_for_task`` already filters
    server-side, never raises — a fetch failure or a malformed event just
    yields ``None``). The differences are the task name/regex and that
    there is no kv to sanitize.

    codex adversarial review (feat/390-throbber, T4): "latest" is decided
    by EXPLICITLY COMPARING each event's own ``counter`` field, never by
    trusting the list's return order — unlike the terminal outcome
    parsers above (which iterate ``reversed(events)`` and return the
    first match, relying on ``get_job_events_for_task``'s
    ``order_by=counter`` request actually landing ascending). Milestones
    are read repeatedly, mid-run, into a monotonic-ordinal guard — if AWX
    ever returned events in a different order than requested (or the
    ordering param were dropped somewhere upstream), a reversed-list scan
    would silently return the OLDEST marker instead of the newest, moving
    the displayed step backward and defeating that guard at its own
    source. Selecting by explicit max-``counter`` is correct regardless of
    what order the list arrives in — an event with a missing or
    non-integer ``counter`` is skipped, same "malformed shape -> skip,
    never crash" posture as every other per-level check here. An event
    whose SHAPE is valid but whose ``counter`` is merely tied with the
    current best keeps the earlier-seen one (arbitrary but deterministic;
    AWX counters are not expected to collide in practice).

    Callers poll this repeatedly, mid-run — unlike the terminal markers
    above, which are fetched once. A ``None`` result here must never be
    treated as "nothing will ever arrive"; it means "nothing observed on
    THIS fetch", and the caller is expected to try again next tick.
    """
    settings = app.state.settings
    try:
        events = await run_in_threadpool(
            get_job_events_for_task,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_id=job_id,
            task_name=_L3_MILESTONE_TASK_NAME,
            ssl_verify=settings.awx.ssl_verify,
        )
    except Exception:
        return None

    if not events:
        return None

    best_counter: int | None = None
    best_token: str | None = None
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("task") != _L3_MILESTONE_TASK_NAME:
            continue
        counter = event.get("counter")
        if not isinstance(counter, int):
            continue
        event_data = event.get("event_data")
        if not isinstance(event_data, dict):
            continue
        res = event_data.get("res")
        if not isinstance(res, dict):
            continue
        msg = res.get("msg")
        if not isinstance(msg, str):
            continue
        match = _L3_MILESTONE_RE.match(msg.strip())
        if not match:
            continue
        if best_counter is None or counter > best_counter:
            best_counter = counter
            best_token = match.group("token")

    return best_token


# umbrella #202 WP3 R3b (codex round-2 P2-1): a bounded, settings-free cap
# on the EXTRA polls _await_event_ingestion_finished waits for AWX's own
# event_processing_finished flag. AWX's job-events ingestion can lag the
# job's own terminal STATUS transition by a few seconds — job.status flips
# to "successful"/"failed" before every job_event row has necessarily
# landed. Never poll forever: a job whose ingestion never finishes (a
# genuinely stuck/crashed AWX event processor) must not hang this
# operation's terminal transition indefinitely.
_L3_EVENT_INGESTION_MAX_EXTRA_POLLS = EVENT_INGESTION_MAX_EXTRA_POLLS


async def _await_event_ingestion_finished(app: FastAPI, job: dict, job_id: int, poll_interval: float) -> None:
    """Poll ``get_job`` up to ``_L3_EVENT_INGESTION_MAX_EXTRA_POLLS`` extra
    times, waiting for AWX's own ``event_processing_finished`` flag on the
    job detail (umbrella #202 WP3 R3b, codex round-2 P2-1) before the
    caller fetches the outcome marker.

    Fetching the marker (``_fetch_l3_outcome_from_events``) immediately on
    terminal STATUS risks a false "no marker" classification purely
    because the marker's own event hasn't been ingested yet — which, for a
    PRE-MUTATION refusal (a token in ``_PRE_MUTATION_TOKENS``), would
    wrongly fall through to FAILED_ROLLBACK_REQUIRED and dispatch a
    pointless (no-snapshot) auto-rollback — codex's exact scenario.

    Bounded, never infinite: after the cap, the caller proceeds with its
    OWN single ``_fetch_l3_outcome_from_events`` call and classifies
    whatever it finds — exactly as if ingestion HAD finished (the marker
    may simply not exist yet, which is treated identically to "no marker",
    the existing, already-safe fallback). This function itself never
    fetches the marker — it only waits, then returns.

    umbrella #202 WP3 R4b (codex round-3 P2-3): a transient ``get_job``
    exception mid-wait no longer ends the wait early. The R3b draft
    ``return``ed immediately on ANY exception, treating it as equivalent to
    "ingestion finished" — but that can recreate the EXACT lagging-event
    misclassification this whole function exists to prevent: a single
    transient hiccup on, say, poll 2 of 6 would abandon the wait right
    there, the caller's own single marker fetch would then run against a
    still-lagging AWX event pipeline, and a genuine pre-mutation refusal
    would misclassify as FAILED_ROLLBACK_REQUIRED exactly as if this
    function had never run at all. Fixed by mirroring the OUTER watcher
    loop's own consecutive-failure idiom (see its own docstring/loop body,
    3-consecutive-failures-gives-up, reset to 0 on any success): a
    transient exception here now just costs one of the bounded
    ``_L3_EVENT_INGESTION_MAX_EXTRA_POLLS`` iterations and the loop
    continues — only 3 CONSECUTIVE exceptions (a real "AWX API looks down"
    signal, not a single blip) ends the wait early. The outer bound
    (``_L3_EVENT_INGESTION_MAX_EXTRA_POLLS`` total iterations) is untouched
    either way — this can never poll longer than before, only more
    resiliently within the same budget.
    """
    if not isinstance(job, dict) or job.get("event_processing_finished", False):
        return
    settings = app.state.settings
    consecutive_failures = 0
    for _ in range(_L3_EVENT_INGESTION_MAX_EXTRA_POLLS):
        await asyncio.sleep(poll_interval)
        try:
            job = await run_in_threadpool(
                get_job,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_id=job_id,
                ssl_verify=settings.awx.ssl_verify,
            )
        except Exception:
            consecutive_failures += 1
            logger.warning(
                "event ingestion wait: get_job failed for job %s, attempt %d/3",
                job_id, consecutive_failures,
            )
            if consecutive_failures >= 3:
                return
            continue
        consecutive_failures = 0
        if isinstance(job, dict) and job.get("event_processing_finished", False):
            return


def _append_kv(base: str, kv: str | None) -> str:
    return f"{base} {kv}" if kv else base


def _extract_run_id_from_job(job: dict, *, action: str) -> str | None:
    """Hydrate a run's identity from a raw AWX job detail (codex R3-3,
    made ACTION-AWARE by R4-2).

    Used ONLY when REATTACHING to an AWX job this console instance didn't
    itself just launch (an already-active job found via
    ``find_active_job_for_template``/AWX query, or the rollback JT's own
    already-active check) — a fresh dispatch already knows its own
    identity (its own request_id) without needing this.

    codex R4-2: the wire contract differs by ACTION —
    ``extra_vars.l3_request_id`` is a per-LAUNCH dispatch correlator (a
    fresh one every time something is dispatched, including every
    individual rollback attempt — see ``_run_rollback_operation``), while
    ``extra_vars.l3_run_id`` is ONLY threaded into rollback launches and is
    the actual snapshot-correlated target the rollback is acting on:

    * ``action in ("deploy", "teardown")``: identity is
      ``extra_vars.l3_request_id`` — for these actions that field IS this
      run's stable identity (what a rollback command would target via
      run_id, and what the launcher's snapshot ConfigMap is keyed by).
    * ``action == "rollback"``: identity is ``extra_vars.l3_run_id`` — a
      rollback job's OWN ``l3_request_id`` is just that particular launch
      attempt's correlator, never the run being rolled back. Using
      l3_request_id here would silently attribute a reattached rollback
      job to the WRONG run (see the identity-verification gate in the
      rollback already-active path, ``api_run_rollback``'s sync branch —
      this function alone doesn't verify a match against any expected
      value, it just extracts the right field for the caller to check).

    AWX returns ``extra_vars`` as a JSON-ENCODED STRING field on the job
    resource (not a nested object) — defensive throughout: any shape
    mismatch, parse failure, absent/non-string value, or a value that
    doesn't fullmatch the run_id shape (``_RUN_ID_RE`` — codex R4-4, the
    SAME pattern the manual rollback endpoint validates against) yields
    None, never raises. A run whose identity can't be recovered this way
    is genuinely unknown to the console — see ``Operation.run_id`` and
    ``_maybe_auto_trigger_rollback``'s "identity-unknown" handling; it is
    NEVER guessed or defaulted to something else.
    """
    raw = job.get("extra_vars")
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    key = "l3_run_id" if action == "rollback" else "l3_request_id"
    value = parsed.get(key)
    if not isinstance(value, str) or not _RUN_ID_RE.fullmatch(value):
        return None
    return value


async def _track_sync_reattach(  # noqa: PLR0913
    app: FastAPI, ops_store: OperationStore, request_id: str, initiator: str, *,
    action: str, target: str, job_id: int,
) -> str:
    """Bridge a sync-flow AWX-side already-active job into the ops store
    (codex R3-4). DEPLOY/TEARDOWN only — rollback's shared job template
    needs an identity check first; see ``_track_sync_rollback_reattach``.

    The sync dispatch flow has no ops-store dedupe before checking AWX
    directly for an in-flight job (``find_active_job_for_template``) — a
    prior draft returned "already-active" with ZERO tracking when one was
    found, meaning the facility check / auto-rollback / outcome surfacing
    never saw that run at all. This bridges it: get_or_create (NOT
    exclusive — this is retroactive observability of a run already
    in-flight on AWX, not a new dispatch decision, so there's nothing to
    conflict-check), hydrate run_id from the job's own extra_vars exactly
    like an async reattach (this console didn't launch it, so its identity
    — if any — lives on the AWX job, not in anything we already know), and
    spawn the watcher. Returns the operation_id for the caller to echo in
    its response.

    codex R4-3: idempotent under a concurrent duplicate call — get_or_create
    reattaches a SECOND already-active POST for the same (action, target)
    to the SAME op the first call created; only the first (``created``
    True) gets job_id/run_id set and a watcher spawned. A live op is never
    retargeted or double-watched by a later call, even if the currently-
    active AWX job_id somehow differs from what's already recorded on it —
    that discrepancy resolves at the existing watcher's own terminality,
    not by this function reaching into a running op's fields.
    """
    settings = app.state.settings
    op, created = ops_store.get_or_create(
        action=action, target=target, request_id=request_id, initiator=initiator,
    )
    if not created:
        return op.operation_id
    run_id = None
    try:
        # Blocking AWX read: off the loop so a stalled AWX cannot hold up
        # /healthz or other requests.
        job_detail = await run_in_threadpool(
            get_job,
            api_url=settings.awx.api_url, api_token=settings.awx.api_token,
            job_id=job_id, ssl_verify=settings.awx.ssl_verify,
        )
        run_id = _extract_run_id_from_job(job_detail, action=action)
    except Exception:
        pass  # identity stays unknown (None) — never guess
    ops_store.update(op.operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=run_id)
    _spawn_job_watcher(app, op.operation_id, job_id, action, target)
    return op.operation_id


async def _track_sync_rollback_reattach(  # noqa: PLR0913
    app: FastAPI, ops_store: OperationStore, request_id: str, initiator: str, *,
    run_id: str, job_id: int,
) -> tuple[str | None, bool]:
    """Bridge a sync rollback dispatch's AWX-side already-active job into
    the ops store — WITH an identity check first (codex R4-2b).

    Unlike deploy/teardown (each with their own dedicated per-entry job
    template), the rollback job template (``settings.l3.rollback_jt_name``)
    is SHARED across every run being rolled back — "some rollback job is
    active" doesn't mean it's rolling back THIS run_id. Fetches the active
    job's own detail and requires its hydrated identity
    (``_extract_run_id_from_job(..., action="rollback")`` —
    extra_vars.l3_run_id, NOT l3_request_id, per that function's
    action-aware wire contract) to equal ``run_id`` BEFORE ever creating or
    reattaching an Operation. Anything short of a CONFIRMED match — a
    different run_id, an unparseable/absent identity, or the job-detail
    fetch itself failing — refuses: returns ``(None, True)`` and creates
    nothing. The caller must turn that into a 409, never fall through to
    blind attribution: silently reattaching to another run's job would let
    THAT run's own outcome marker resolve THIS run's Operation — a
    false-complete for a rollback that never actually ran against this
    run's snapshot.

    Returns ``(operation_id, False)`` on a confirmed match — same
    get_or_create + R4-3 idempotent tracking as ``_track_sync_reattach``
    otherwise (only a newly-created op gets job_id/run_id set + a watcher).
    """
    settings = app.state.settings
    try:
        job_detail = await run_in_threadpool(
            get_job,
            api_url=settings.awx.api_url, api_token=settings.awx.api_token,
            job_id=job_id, ssl_verify=settings.awx.ssl_verify,
        )
    except Exception:
        return None, True  # can't verify identity at all -> refuse, never guess

    active_run_id = _extract_run_id_from_job(job_detail, action="rollback")
    if active_run_id != run_id:
        return None, True

    op, created = ops_store.get_or_create(
        action="rollback", target=run_id, request_id=request_id, initiator=initiator,
    )
    if created:
        ops_store.update(op.operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=active_run_id)
        _spawn_job_watcher(app, op.operation_id, job_id, "rollback", run_id)
    return op.operation_id, False


def _spawn_job_watcher(app: FastAPI, operation_id: str, job_id: int, action: str, key: str) -> None:
    """Spawn the L3 job-terminal watcher (umbrella #202 WP2) as a background
    task, registered in app.state.operation_tasks like every other
    operation task so app shutdown can await it.
    """
    op = app.state.operations.get(operation_id)
    if op is not None:
        _audit_job_attached(action, key, op.request_id, job_id, is_auto_rollback=op.auto_rollback_dispatch)
    task = asyncio.create_task(_watch_job_operation(app, operation_id, job_id, action, key))
    app.state.operation_tasks.add(task)
    task.add_done_callback(app.state.operation_tasks.discard)


def _spawn_drain_verification(app: FastAPI, operation_id: str, run_id: str) -> None:
    """Spawn the WP4 monitoring-drain verification poll (umbrella #202 WP4)
    as a background task — same registration pattern as
    ``_spawn_job_watcher`` (app.state.operation_tasks + self-discard)."""
    task = asyncio.create_task(_verify_drain_and_finalize(app, operation_id, run_id))
    app.state.operation_tasks.add(task)
    task.add_done_callback(app.state.operation_tasks.discard)


async def _prepare_drain_verification(app: FastAPI, run_id: str) -> list[drain.DrainTarget] | None:
    """D2: recover the run's catalog key (F6-hardened: ALL deploy ops
    carrying this run_id must agree on one target), load its CatalogEntry,
    and resolve the expected drain set. ``None`` means unrecoverable —
    identity is gone/ambiguous, or the drain-target NetBox read failed
    (drain.resolve_drain_targets is itself fail-closed). codex round-1 F8:
    the NetBox read is blocking urllib I/O — run off the event loop, same
    as the watcher's own AWX polling.
    """
    settings = app.state.settings
    ops_store = app.state.operations

    deploy_ops = drain.find_deploy_ops_for_run(ops_store.list_all(), run_id)
    if not deploy_ops:
        return None
    target = deploy_ops[0].target

    entries = {e.key: e for e in load_catalog_entries()}
    entry = entries.get(target)
    if entry is None:
        return None

    return await run_in_threadpool(
        drain.resolve_drain_targets,
        entry,
        netbox_url=settings.netbox.api_url,
        netbox_token=settings.netbox.api_token,
        ssl_verify=settings.netbox.ssl_verify,
    )


def _strip_detail_token(base: str, token: str) -> str:
    """Remove a specific ``detail=<token>`` kv from an already-built error
    string (codex round-1 F9) — so a final terminal update never leaves
    contradictory detail tokens (e.g. both pending and verified) visible
    on the operator surface after a late recheck."""
    marker = f"detail={token}"
    return " ".join(p for p in base.split() if p != marker)


def _mark_drain_verified(ops_store: OperationStore, operation_id: str, run_id: str) -> bool:
    """codex round-1 F1 (facility-coherence): a verified drain doesn't just
    finalize the rollback op itself — ``_facility_busy_check`` also still
    sees the run's own correlated ops as dirty, so without resolving THEM
    too the facility would stay blocked until TTL GC even though the run's
    rollback is now verified clean across all three surfaces.

    codex round-2 F1: returns ``True`` iff ``operation_id`` was actually
    finalized to RUN_COMPLETE, ``False`` if the finalize-time correlation
    guard below refused instead. CALLERS MUST BRANCH ON THIS — logging or
    auditing "drained"/success unconditionally after calling this function
    false-greens the exact case the guard exists to catch (codex's own
    endpoint repro: HTTP 200 ``drained: true`` with a body that still says
    ``state=rollback_incomplete``).

    TOCTOU guard (round-2 R2b-1): re-derives ``find_deploy_ops_for_run``
    FRESH here, at finalization time — never trusts the resolution
    ``_prepare_drain_verification`` made when the poll started. Correlation
    can become ambiguous mid-poll (a disagreeing deploy op reattaches, or
    the correlated op gets GC'd) between that earlier resolution and this
    call. If it's ambiguous NOW, nothing upgrades — not even this rollback
    op itself: a drain verified against a now-disputed identity is not a
    verified rollback, fail-closed to pending instead.
    """
    all_ops = ops_store.list_all()
    deploy_ops = drain.find_deploy_ops_for_run(all_ops, run_id)
    if deploy_ops is None:
        _mark_drain_pending(ops_store, operation_id, "correlation-changed-mid-poll")
        return False

    op = ops_store.get(operation_id)
    base = op.error or "" if op is not None else ""
    ops_store.update(
        operation_id,
        state=OperationState.RUN_COMPLETE,
        l3_outcome="rollback_complete",
        # F9: never show both pending and verified on the final surface.
        error=_append_kv(_strip_detail_token(base, drain.DRAIN_PENDING_DETAIL), f"detail={drain.DRAIN_VERIFIED_DETAIL}"),
    )

    # F1(a): the run's own deploy op(s) — honest terminal. The DEPLOY
    # itself still failed; only its rollback is now verified clean — never
    # RUN_COMPLETE for a failed deploy.
    for deploy_op in deploy_ops:
        if deploy_op.state in (OperationState.FAILED_ROLLBACK_REQUIRED, OperationState.RUN_STATUS_UNKNOWN):
            ops_store.update(
                deploy_op.operation_id, state=OperationState.RUN_FAILED,
                error=_append_kv(deploy_op.error or "", f"detail={drain.ROLLBACK_VERIFIED_DETAIL}"),
            )

    # F1(b): any OTHER rollback op at this same target still stuck
    # ROLLBACK_INCOMPLETE (a superseded earlier attempt). codex round-2 F4
    # (REVERSES round-1's directive): that attempt did NOT itself complete
    # — rewriting its state to RUN_COMPLETE and overwriting its l3_outcome
    # to rollback_complete falsifies whatever the launcher actually
    # reported for it (e.g. a stale-snapshot refusal masquerading as
    # success), while its own job_id/AWX result never changed. Truthful
    # resolution: RUN_FAILED (a non-dirty terminal — still unblocks the
    # facility) with l3_outcome and the rest of error's content LEFT
    # UNTOUCHED; only the superseding detail is appended (still stripping
    # any pending token first, per F9). The console-originated
    # rollback_complete exception (operations.py) applies ONLY to the
    # single op directly verified above, never to a superseded one.
    for other in all_ops:
        if (
            other.operation_id != operation_id
            and other.action == "rollback"
            and other.target == run_id
            and other.state == OperationState.ROLLBACK_INCOMPLETE
        ):
            ops_store.update(
                other.operation_id, state=OperationState.RUN_FAILED,
                error=_append_kv(
                    _strip_detail_token(other.error or "", drain.DRAIN_PENDING_DETAIL),
                    f"detail={drain.SUPERSEDED_BY_VERIFIED_ROLLBACK_DETAIL}",
                ),
            )

    return True


def _mark_drain_pending(ops_store: OperationStore, operation_id: str, cause: str) -> None:
    op = ops_store.get(operation_id)
    if op is None:
        return
    base = op.error or ""
    if drain.DRAIN_PENDING_DETAIL not in base:
        ops_store.update(operation_id, error=_append_kv(base, f"detail={drain.DRAIN_PENDING_DETAIL}"))
    logger.info("drain: monitoring drain pending for operation %s — %s", operation_id, cause)


def _find_rollback_op_for_run(ops_store: OperationStore, run_id: str) -> Operation | None:
    """Most-recently-updated rollback op whose target == run_id, if any."""
    candidates = [op for op in ops_store.list_all() if op.action == "rollback" and op.target == run_id]
    if not candidates:
        return None
    return max(candidates, key=lambda o: o.updated_at)


async def _verify_drain_and_finalize(app: FastAPI, operation_id: str, run_id: str) -> None:
    """WP4 (umbrella #202): bounded poll verifying monitoring drain for an
    eligible rollback (D1), then finalizes RUN_COMPLETE on drained (D6), or
    leaves ROLLBACK_INCOMPLETE with a ``monitoring-drain-pending`` detail on
    window-exhausted / unverifiable / any-crash (one token for all soft
    causes; the cause is only logged). Entirely fail-closed — nothing in
    this function may ever upgrade a dirty facility without a confirmed
    drained check.
    """
    settings = app.state.settings
    ops_store = app.state.operations
    try:
        drain_targets = await _prepare_drain_verification(app, run_id)
        if drain_targets is None:
            _mark_drain_pending(ops_store, operation_id, "drain-identity-unrecoverable")
            return

        deadline = datetime.now(timezone.utc) + timedelta(seconds=settings.l3.drain_timeout_seconds)
        poll_interval = settings.l3.drain_poll_interval_seconds
        while True:
            if ops_store.get(operation_id) is None:
                return  # op GC'd mid-poll — nothing left to finalize
            # F8: three urllib seam reads with 30s timeouts each — off the
            # event loop, same posture as the watcher's own AWX polling.
            drained = await run_in_threadpool(
                drain.check_drained, drain_targets,
                promsd_url=settings.promsd.url, prometheus_url=settings.prometheus.url,
            )
            if drained:
                # F1: branch on the return — a refusal (correlation changed
                # mid-poll) already marked pending inside; logging
                # "confirmed drained" here regardless would false-green it.
                #
                # umbrella dmf-cms#108 fix-round 3: run_id sanitized here too
                # (and in the except block below) — the SAME run_id
                # fix-round 2 sanitized at the auto-rollback audit sites,
                # reaching the SAME stdout stream from a non-audit call.
                # A forged line does not need to originate from an audit
                # call site to read as one once it is on the same stream.
                if _mark_drain_verified(ops_store, operation_id, run_id):
                    completed_op = ops_store.get(operation_id)
                    if completed_op is not None:
                        _audit_watch_terminal(
                            "rollback", completed_op.target, completed_op.request_id,
                            OperationState.RUN_COMPLETE, "rollback_complete",
                            is_auto_rollback=completed_op.auto_rollback_dispatch,
                        )
                    logger.info(
                        "drain: monitoring surface confirmed drained for operation %s (run %s)",
                        operation_id, _sanitize_audit_field(run_id),
                    )
                else:
                    logger.info(
                        "drain: correlation changed mid-poll for operation %s (run %s) — staying pending",
                        operation_id, _sanitize_audit_field(run_id),
                    )
                return
            if datetime.now(timezone.utc) > deadline:
                _mark_drain_pending(ops_store, operation_id, "window-exhausted")
                return
            await asyncio.sleep(poll_interval)
    except Exception:
        logger.exception(
            "drain: unexpected crash verifying operation %s (run %s)", operation_id, _sanitize_audit_field(run_id),
        )
        _mark_drain_pending(ops_store, operation_id, "drain-verify-crashed")


def _watch_lost_terminal_state(action: str, seen_started: bool) -> OperationState:
    """Conservative give-up terminal state (codex R2-4, remapped by R3-2).

    When the watcher gives up WITHOUT a clean terminal job read (TTL
    timeout, 3 consecutive ``get_job`` failures, or an unexpected crash —
    see ``_watch_job_operation``'s outer try/except), it must still leave
    the op in SOME terminal state, never stranded mid-flight.

    codex R3-2: FAILED_ROLLBACK_REQUIRED is reserved EXCLUSIVELY for a
    CONFIRMED terminal AWX job failure observed inside the main poll loop
    (the branch that also calls ``_maybe_auto_trigger_rollback`` — the
    auto-trigger contract must only fire when we actually KNOW the job
    failed after starting). A give-up path never confirmed anything — the
    job may still be running happily on AWX's side, unobserved. So:

    * ``seen_started`` (remembered across every poll, not just the final
      one — the give-up path usually has no fresh job dict to read
      ``started`` from) AND ``action == "rollback"`` -> ROLLBACK_INCOMPLETE
      (rollback's own fail-closed dirty terminal — consistent with its
      marker-driven "never assume clean" posture from R2-1).
    * ``seen_started`` and any OTHER action (deploy/teardown) ->
      RUN_STATUS_UNKNOWN — dirty (blocks the facility, see
      ``_facility_busy_check``) but explicitly NOT a confirmed failure:
      never auto-triggers a rollback. A deploy stuck here surfaces to the
      operator, who can dispatch a rollback manually once its run_id is
      known (or once the run is confirmed one way or the other).
    * never started -> RUN_FAILED (nothing observed to have mutated
      anything; safe to just report, not dirty).
    """
    if seen_started:
        return OperationState.ROLLBACK_INCOMPLETE if action == "rollback" else OperationState.RUN_STATUS_UNKNOWN
    return OperationState.RUN_FAILED


# dmfdeploy/dmfdeploy#419: the actor literal identifying a terminal-outcome
# join record — must exactly match audit_events.py's own copy of this
# string (that module is read-path only and deliberately not import-coupled
# to main.py, the same layering that already holds for
# "system:auto-rollback"; see that module's own comment on the mirrored
# constant). classify_record() special-cases this actor to never render
# its own row — it exists purely to be joined onto the dispatch row it
# corresponds to.
_JOB_WATCH_ACTOR = "system:job-watch"


def _audit_watch_terminal(  # noqa: PLR0913
    action: str, key: str, request_id: str | None, state: OperationState, l3_outcome: str | None,
    *, is_auto_rollback: bool = False,
) -> None:
    """Emit the terminal-outcome join record for a watched deploy, teardown,
    or automatic rollback operation (dmfdeploy/dmfdeploy#419/#554/#560), from inside
    ``_watch_job_operation`` at every point it resolves such an op to a
    final state — including its give-up paths (TTL timeout, 3 lost
    ``get_job`` calls, an unexpected crash), which map to the lane's
    honest 'unknown' outcome rather than leaving the row to silently keep
    reading its dispatch-time "dispatched" forever.

    Manual rollback stays outside the Activity scope. A rollback emits only
    when its operation was dispatched by ``system:auto-rollback``; callers
    supply that fact rather than inferring it from an audit field. Other
    actions remain no-ops, so callers do not need their own action guard.

    Follows ``_maybe_auto_trigger_rollback``'s exact precedent, quoted from
    its own docstring: "Runs from inside the watcher (a background task, no
    ``Request`` object) — the C5 audit line is hand-assembled here in the
    same 'awx write:' shape ``_audit_awx_write`` emits, on ``audit_logger``
    ..., with actor [...] and a ``linked_request_id`` trailing field tying
    it back to the [original] request's own request_id for correlation."
    This is the SAME shape, on the SAME logger, with the SAME trailing-
    field correlation mechanism — never a second, parallel audit-line
    format. audit_events.py's ``_parse_new_format_line`` is extended to
    permit ``linked_request_id`` for this actor the same way it already
    does for ``system:auto-rollback``; nothing else about the grammar
    changes.

    ``request_id`` is the ORIGINAL dispatch's own op.request_id — ``None``
    means the dispatch itself never got one (should not happen in
    practice, but "never guess" applies here exactly as it does to
    ``_maybe_auto_trigger_rollback``'s own ``run_id is None`` case): no
    write, the row simply has nothing to join against and keeps reading
    its dispatch-time outcome.

    ``outcome=`` carries the terminal ``state`` (an ``OperationState``
    value — code-generated, closed vocabulary) optionally suffixed
    ``:<l3_outcome>`` when a launcher-side marker was fetched — the SAME
    compound-token convention ``_audit_awx_write``'s own callers already
    use for e.g. ``outcome=f"awx-error:{exc.status}"``. Both halves stay
    plain (never quoted): ``state`` is one of a handful of enum values,
    and ``l3_outcome`` is regex-anchored to ``[a-z0-9_-]+`` by
    ``_L3_OUTCOME_RE`` before it ever reaches here — neither is
    externally-sourced free text.

    gate round 4 (lkirc B2): ``state`` here is the AUDIT claim, deliberately
    NOT always the same value the caller just wrote to the ops store.
    Every give-up call site (TTL timeout, 3 lost ``get_job`` calls, a
    crash) passes ``OperationState.RUN_STATUS_UNKNOWN`` here regardless of
    what ``_watch_lost_terminal_state`` returned for the ops store itself
    (``RUN_FAILED`` when the job was never even seen to start) — none of
    those paths ever achieved a clean read of the job, so reporting
    ``RUN_FAILED`` to this audit trail would assert a CONFIRMED failure
    nobody observed. Same separation this module already keeps between
    ``auto_rollback`` and ``l3_outcome`` on the deploy op: one value for
    what the internal state machine needs, a different one for what gets
    asserted to a reader.
    """
    if action not in ("deploy", "teardown", "rollback"):
        return
    if action == "rollback" and not is_auto_rollback:
        return
    if request_id is None:
        return
    outcome = state.value if l3_outcome is None else f"{state.value}:{l3_outcome}"
    reason = f"job watch: {action} on {key} reached terminal state {state.value}"
    audit_logger.info(
        "awx write: fmt=2 action=%s actor='system:job-watch' role=system real_role= "
        "request_id=%s target=%r reason=%r outcome=%s workload='' capacity='' linked_request_id=%s",
        action, uuid.uuid4().hex, key, reason, outcome, request_id,
    )


def _audit_job_attached(
    action: str, key: str, request_id: str | None, job_id: int,
    *, is_auto_rollback: bool = False,
) -> None:
    """Record which AWX job a watched request is following, from the moment
    its watcher attaches.

    The dispatch line is written before the job exists (the async flow wakes
    AWX first), so it cannot carry the job id. This second line does, and the
    audit read uses it two ways: to name the job on a row whose outcome the
    console lost in a restart, and to give a request the outcome of the same
    job when a retry attached a different request to it.

    Same emitter shape and scope as ``_audit_watch_terminal``; the outcome
    token is not a terminal state, so the reader never treats it as one.
    """
    if action not in ("deploy", "teardown", "rollback"):
        return
    if action == "rollback" and not is_auto_rollback:
        return
    if request_id is None:
        return
    audit_logger.info(
        "awx write: fmt=2 action=%s actor='system:job-watch' role=system real_role= "
        "request_id=%s target=%r reason=%r outcome=job-attached workload='' capacity='' "
        "job_id=%d linked_request_id=%s",
        action, uuid.uuid4().hex, key, f"job watch: {action} on {key} attached to its job", job_id, request_id,
    )


def _resolve_in_flight_age_bound(request: Request) -> int | None:
    """dmfdeploy/dmfdeploy#419, gate round 2 (codex F2): the /api/audit/
    events endpoint's own `max_in_flight_age_seconds` bound, resolved HERE
    — outside that endpoint's broad `except Exception` — so a missing
    `app.state.operations` can never fall into it. That store only exists
    once the app's ASGI lifespan has actually run (see test_audit_events_
    endpoint.py's own `_client()` helper for the one place that wasn't
    already true); a TestClient invoked without it, or a genuinely failed/
    partial startup, would otherwise raise AttributeError reading
    `.ttl_seconds` mid-request, and the endpoint's generic handler would
    mislabel that as ``reason="loki-unreachable"`` — a real, working Loki
    read reported to the operator as if Loki itself were down, the exact
    "surface stating something untrue about why it cannot show you
    something" failure this whole issue exists to remove.

    Fails OPEN (returns None, disabling staleness aging for this one
    read) rather than closed (aging every in_flight row unconditionally):
    fail-closed would actively mislabel a fresh, genuinely-still-running
    dispatch as "outcome unknown" — a STRONGER false claim than simply
    not aging a stale one this one time. Never silent either way: logged
    at ERROR, distinctly NOT as a Loki fault. The events themselves are
    still read and returned completely normally regardless — only the
    staleness-aging refinement degrades.
    """
    operations = getattr(request.app.state, "operations", None)
    if operations is None:
        logger.error(
            "audit events: app.state.operations is unavailable (lifespan "
            "never ran, or startup failed/incomplete) — in-flight "
            "staleness aging is skipped for this read; this is NOT a "
            "Loki fault, and real audit rows are still read normally"
        )
        return None
    # The store is present but reading its bound can still raise (a partly
    # initialised or misbehaving store). Same fail-open answer, same
    # distinct log: a console-side fault, never a Loki one.
    try:
        return operations.ttl_seconds
    except Exception:
        logger.exception(
            "audit events: app.state.operations.ttl_seconds could not be "
            "read — in-flight staleness aging is skipped for this read; "
            "this is NOT a Loki fault, and real audit rows are still read "
            "normally"
        )
        return None


async def _watch_job_operation(app: FastAPI, operation_id: str, job_id: int, action: str, key: str) -> None:  # noqa: C901, PLR0912, PLR0915
    """Poll an AWX job to its terminal state and resolve the operation (umbrella #202 WP2).

    The pre-WP2 ops store terminated at LAUNCHED — the console never
    observed AWX job completion. WP2's advisory facility lock and
    failed_rollback_required auto-trigger (WP2-B) both need the run
    tracked to its job-terminal state; this loop is that tracking.

    Spawned for action in {"deploy", "teardown", "rollback"} from BOTH the
    async (autoscale-enabled) and — since codex R2-5 — the sync
    (autoscale-disabled) flow; see the call sites in
    _run_deploy_operation/_run_teardown_operation/_run_rollback_operation
    and the sync branches of api_catalog_deploy/api_catalog_teardown/
    api_run_rollback.

    Polls ``get_job`` every ``settings.l3.job_poll_interval_seconds``.  On
    the first poll that finds the job still non-terminal, promotes the op
    to RUNNING (idempotent — re-set on every non-terminal poll, harmless).
    Every poll response is validated (dict with a string ``status``,
    codex R2-4c) and, if it ever carries a truthy ``started``, that's
    remembered for the lifetime of this watch (``seen_started`` — see
    ``_watch_lost_terminal_state``), not just read fresh at the terminal
    poll.

    On a terminal job status (§4.6 outcome surfacing — R3b: first
    ``_await_event_ingestion_finished`` waits, bounded, for AWX's own
    event-ingestion lag to clear, then ``_fetch_l3_outcome_from_events``
    is called, and its token/detail stored on ``l3_outcome``/appended to
    ``error``, for any FAILED terminal on a watched deploy/teardown op, and
    for ANY terminal on a rollback op — BEFORE classifying the deploy case,
    codex R2-3, since a pre-mutation refusal token changes the outcome):

    * ``action != "rollback"``:
        * ``successful`` -> RUN_COMPLETE (no outcome fetch — success never
          needs a marker to explain itself).
        * failed/error/canceled, job never started (no ``started``
          timestamp) -> RUN_FAILED (nothing mutated, safe to just report).
        * failed/error/canceled, job DID start, ``action == "deploy"``,
          outcome token in ``_PRE_MUTATION_TOKENS`` -> RUN_FAILED, no
          auto-trigger (codex R2-3: the launcher refused BEFORE mutating
          anything — "started" here just means the AWX job process ran,
          not that the play got past its own preflight).
        * failed/error/canceled, job DID start, ``action == "deploy"``,
          any other/no outcome token -> FAILED_ROLLBACK_REQUIRED (surfaces
          may be dirty, plan §4.5's auto-rollback trigger state) — then
          ``_maybe_auto_trigger_rollback``.
        * failed/error/canceled, job DID start, ``action == "teardown"``
          -> RUN_FAILED, not FAILED_ROLLBACK_REQUIRED — teardown is itself
          an idempotent cleanup action; an operator retry is the recovery
          path, not an auto-rollback of a cleanup.
    * ``action == "rollback"``: the marker, not the bare AWX job status, is
      authoritative (partial-failure posture §4.5 — never false-green a
      rollback the job merely didn't error on, codex R2-1):
        * ``successful`` status AND an exact ``rollback_complete`` marker
          -> RUN_COMPLETE. This is the ONLY combination that completes.
        * every other combination (job failed regardless of marker, no
          marker found, the stdout fetch itself failed, or the marker is
          any token other than ``rollback_complete``) -> ROLLBACK_INCOMPLETE,
          a DIRTY terminal state (``operations.DIRTY_STATES`` —
          ``_facility_busy_check`` keeps treating it as blocking).
    * ``action == "finalise-purge"`` (umbrella #347): the INVERSE posture
      from rollback — the ``DMF_L3_PURGE_OUTCOME`` marker is fetched on
      every terminal but is provenance ONLY, never authoritative. On
      ``successful``, a fresh, unscoped NetBox re-read
      (``media_workloads.purge_residue_present``) is the sole absence
      authority (Console Constitution Art. 1): residue confirmed gone ->
      RUN_COMPLETE with ``purge_verified_at`` stamped; residue still present
      -> RUN_FAILED (job-success is never sufficient on its own); the
      re-read itself failing -> RUN_STATUS_UNKNOWN (unverified, never
      assumed clean). Any non-successful job status -> RUN_FAILED, no
      re-read attempted.

    Gives up via ``_watch_lost_terminal_state`` (never leaves the op
    stranded mid-flight, codex R2-4):
    * TTL timeout (op.created_at + the store's configured ttl_seconds
      elapses) -> error="job-watch-timeout".
    * 3 consecutive ``get_job`` failures (transient AWX hiccups tolerated
      up to 2) -> error="job-watch-lost".
    * ANY other unexpected exception in the loop body (a malformed
      ``get_job`` response, per R2-4c's validation, included) ->
      error="job-watch-crashed" (the STABLE token only — codex R3-7 §6:
      the exception's own repr goes to the server-side logger via
      ``logger.exception``, never into this public field) — the entire
      loop runs inside a fail-closed outer try/except for exactly this
      case.
    """
    settings = app.state.settings
    ops_store = app.state.operations

    op = ops_store.get(operation_id)
    if op is None:
        return
    deadline = op.created_at + timedelta(seconds=ops_store.ttl_seconds)

    poll_interval = settings.l3.job_poll_interval_seconds
    consecutive_failures = 0
    seen_running = False
    seen_started = False
    # dmfdeploy/dmfdeploy#390: loop-local milestone progress, same pattern
    # as seen_started/seen_running above — NOT read back from the op store,
    # tracked here so the monotonic-ordinal check below never needs a lock
    # round-trip just to see what it last set. -1 means "nothing observed
    # yet" (below every real index, including 0).
    milestone_ordinal = -1

    try:
        while True:
            if datetime.now(timezone.utc) > deadline:
                give_up_state = _watch_lost_terminal_state(action, seen_started)
                ops_store.update(
                    operation_id,
                    state=give_up_state,
                    error="job-watch-timeout",
                )
                # gate round 4 (lkirc B2): the AUDIT claim, not the
                # internal ops-store state — see the comment on the next
                # give-up site below for why these must never be the same
                # argument here.
                _audit_watch_terminal(
                    action, key, op.request_id, OperationState.RUN_STATUS_UNKNOWN, None,
                    is_auto_rollback=op.auto_rollback_dispatch,
                )
                return

            try:
                job = await run_in_threadpool(
                    get_job,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    job_id=job_id,
                    ssl_verify=settings.awx.ssl_verify,
                )
                consecutive_failures = 0
            except Exception:
                consecutive_failures += 1
                logger.warning(
                    "job watch: get_job failed for operation %s (job %s, target %s), attempt %d/3",
                    # umbrella dmf-cms#108 fix-round 4: key is externally
                    # influenced — for action="launch" it's the raw
                    # workflow_name path parameter, the SAME value
                    # fix-round 1 first caught unsanitized in the audit
                    # line, threaded through to this watcher regardless of
                    # whether it corresponds to anything real.
                    operation_id, job_id, _sanitize_audit_field(key), consecutive_failures,
                )
                if consecutive_failures >= 3:
                    give_up_state = _watch_lost_terminal_state(action, seen_started)
                    ops_store.update(
                        operation_id,
                        state=give_up_state,
                        error="job-watch-lost",
                    )
                    # gate round 4 (lkirc B2): every give-up path here
                    # (this one, the TTL-before-first-poll site above, and
                    # the crash handler below) never achieves a CLEAN read
                    # of the job — that is the definition of "gave up",
                    # not "observed to fail". `give_up_state` (RUN_FAILED
                    # when the job was never even seen to start,
                    # RUN_STATUS_UNKNOWN otherwise) is correct and
                    # unchanged for the INTERNAL ops store — rollback
                    # eligibility and _facility_busy_check's dirty-state
                    # handling both still need that exact distinction, and
                    # neither is touched here. But reporting RUN_FAILED to
                    # the AUDIT trail would tell the operator this job was
                    # CONFIRMED to have failed, which nobody ever observed
                    # — it may still be running, or may have already
                    # succeeded. So the audit claim on every give-up path
                    # is unconditionally RUN_STATUS_UNKNOWN (already the
                    # exact token _TERMINAL_STATE_RESULT maps to 'unknown'
                    # — no new vocabulary needed), regardless of what
                    # `give_up_state` itself resolved to. Same separation
                    # of concerns this module already keeps between
                    # `auto_rollback` and `l3_outcome` on the deploy op —
                    # one field for what the internal state machine needs,
                    # a DIFFERENT one for what gets asserted to a reader.
                    _audit_watch_terminal(
                        action, key, op.request_id, OperationState.RUN_STATUS_UNKNOWN, None,
                        is_auto_rollback=op.auto_rollback_dispatch,
                    )
                    return
                await asyncio.sleep(poll_interval)
                continue

            # Capture started-evidence BEFORE the shape validation below —
            # even a response that's malformed in its `status` can still
            # carry a legitimate `started` timestamp, and seen_started must
            # reflect every dict-shaped response that had one.
            if isinstance(job, dict) and job.get("started"):
                seen_started = True

            # codex R2-4c: a malformed response (wrong shape entirely, or a
            # non-string status) must never propagate into the status
            # comparisons below — raise so the outer fail-closed handler
            # terminalizes instead of the watcher silently misbehaving.
            if not isinstance(job, dict) or not isinstance(job.get("status"), str):
                raise ValueError(f"malformed get_job response: {job!r}")

            status = job["status"]
            if status in _TERMINAL_JOB_STATUSES:
                started = job.get("started")

                # §4.6: fetch + parse the outcome marker whenever it could
                # matter — any failure on a watched op, or ANY terminal on a
                # rollback op (rollback's real pass/fail is the marker, not
                # just the job's own status). Fetched BEFORE classifying a
                # started-then-failed deploy (codex R2-3): a pre-mutation
                # refusal token changes that classification.
                outcome_token = outcome_kv = None
                if action in ("rollback", "finalise-purge") or status != "successful":
                    await _await_event_ingestion_finished(app, job, job_id, poll_interval)
                    if action == "finalise-purge":
                        outcome_token, outcome_kv = await _fetch_l3_purge_outcome_from_events(app, job_id)
                    else:
                        outcome_token, outcome_kv = await _fetch_l3_outcome_from_events(app, job_id)

                if action == "finalise-purge":
                    # umbrella #347: job-success is never sufficient on its
                    # own (Console Constitution Art. 1) — the fresh,
                    # post-job NetBox re-read is the ONLY absence authority.
                    # The marker token/kv above is attached for provenance/
                    # audit only and never gates this classification.
                    if status == "successful":
                        try:
                            residue_present = await run_in_threadpool(
                                media_workloads.purge_residue_present,
                                settings.netbox.api_url, settings.netbox.api_token,
                                settings.netbox.ssl_verify, key,
                            )
                        except Exception:
                            logger.exception(
                                "finalise-purge: post-job source read failed for operation %s (slug %s)",
                                operation_id, _sanitize_audit_field(key),
                            )
                            ops_store.update(
                                operation_id, state=OperationState.RUN_STATUS_UNKNOWN,
                                error="purge-verify-unreachable", l3_outcome=outcome_token,
                            )
                        else:
                            if residue_present:
                                ops_store.update(
                                    operation_id, state=OperationState.RUN_FAILED,
                                    error=_append_kv("purge-incomplete:residue-present", outcome_kv),
                                    l3_outcome=outcome_token,
                                )
                            else:
                                ops_store.update(
                                    operation_id, state=OperationState.RUN_COMPLETE,
                                    l3_outcome=outcome_token, purge_verified_at=_utc_now().isoformat(),
                                )
                    else:
                        ops_store.update(
                            operation_id, state=OperationState.RUN_FAILED,
                            error=_append_kv(f"job-{status}", outcome_kv), l3_outcome=outcome_token,
                        )
                    return

                if action == "rollback":
                    # codex R2-1: RUN_COMPLETE requires BOTH a successful
                    # job status AND the exact rollback_complete marker —
                    # every other combination fails closed to
                    # ROLLBACK_INCOMPLETE, never false-green.
                    if status == "successful" and outcome_token == "rollback_complete":
                        ops_store.update(operation_id, state=OperationState.RUN_COMPLETE, l3_outcome=outcome_token)
                    elif outcome_token is None:
                        # No marker at all (successful-but-silent job, a
                        # failed job with no marker, or the stdout fetch
                        # itself failed) — unverified, never assume clean.
                        ops_store.update(
                            operation_id, state=OperationState.ROLLBACK_INCOMPLETE,
                            error="rollback-outcome-unverified", l3_outcome=outcome_token,
                        )
                    else:
                        # WP4 (umbrella #202): classification is BYTE-FOR-
                        # BYTE identical to pre-WP4 here — the eligible case
                        # (D1: successful + rollback_incomplete +
                        # surfaces=monitoring exactly) still lands on
                        # ROLLBACK_INCOMPLETE with the same marker-derived
                        # error, same as every other rollback_incomplete
                        # case. WP4 only ADDS an async follow-up: a bounded
                        # drain-verification poll that may later upgrade
                        # this op to RUN_COMPLETE, or append a pending
                        # detail if it can't confirm drain within the
                        # window.
                        ops_store.update(
                            operation_id, state=OperationState.ROLLBACK_INCOMPLETE,
                            error=_append_kv(f"rollback-incomplete:{outcome_token}", outcome_kv),
                            l3_outcome=outcome_token,
                        )
                        if drain.is_eligible_for_drain_verification(
                            status=status, outcome_token=outcome_token, outcome_kv=outcome_kv,
                        ):
                            _spawn_drain_verification(app, operation_id, key)
                    _audit_watch_terminal(
                        action, key, op.request_id, ops_store.get(operation_id).state, outcome_token,
                        is_auto_rollback=op.auto_rollback_dispatch,
                    )
                    return

                # dmfdeploy/dmfdeploy#419/#554: every branch below is the
                # deploy/teardown terminal classification (rollback and
                # finalise-purge already returned above) — each one now
                # also writes the terminal-outcome join record so the
                # dispatch row's own Activity entry stops reading
                # "dispatched" once this resolves. See
                # _audit_watch_terminal's own docstring for the shape.
                if status == "successful":
                    ops_store.update(operation_id, state=OperationState.RUN_COMPLETE)
                    _audit_watch_terminal(action, key, op.request_id, OperationState.RUN_COMPLETE, None)
                elif not started:
                    ops_store.update(
                        operation_id, state=OperationState.RUN_FAILED,
                        error=_append_kv(f"job-{status}", outcome_kv), l3_outcome=outcome_token,
                    )
                    _audit_watch_terminal(action, key, op.request_id, OperationState.RUN_FAILED, outcome_token)
                elif action == "deploy":
                    if outcome_token in _PRE_MUTATION_TOKENS:
                        # codex R2-3: the launcher refused up front — the
                        # job process "started" but nothing was mutated,
                        # so this is a plain failure, not a dirty run.
                        ops_store.update(
                            operation_id, state=OperationState.RUN_FAILED,
                            error=_append_kv(f"job-{status}", outcome_kv), l3_outcome=outcome_token,
                        )
                        _audit_watch_terminal(action, key, op.request_id, OperationState.RUN_FAILED, outcome_token)
                    else:
                        ops_store.update(
                            operation_id, state=OperationState.FAILED_ROLLBACK_REQUIRED,
                            error=_append_kv(f"job-{status}", outcome_kv), l3_outcome=outcome_token,
                        )
                        _audit_watch_terminal(
                            action, key, op.request_id, OperationState.FAILED_ROLLBACK_REQUIRED, outcome_token,
                        )
                        await _maybe_auto_trigger_rollback(app, operation_id, key)
                else:
                    ops_store.update(
                        operation_id, state=OperationState.RUN_FAILED,
                        error=_append_kv(f"job-{status}", outcome_kv), l3_outcome=outcome_token,
                    )
                    _audit_watch_terminal(action, key, op.request_id, OperationState.RUN_FAILED, outcome_token)
                return

            if not seen_running:
                ops_store.update(operation_id, state=OperationState.RUNNING)
                seen_running = True

            # dmfdeploy/dmfdeploy#390 (Phase 1, "the throbber"): best-effort,
            # SIDE-CHANNEL milestone poll — Placement-1 actions only, and
            # only once the job has actually started (nothing can have been
            # emitted before then). A DELIBERATE design choice, not an
            # oversight: this does NOT call _await_event_ingestion_finished
            # before fetching, unlike the terminal outcome fetch above. That
            # bounded wait is correct exactly once, immediately before the
            # authoritative terminal classification — blocking THIS tick on
            # it would delay the loop's real job (tracking status to
            # terminal) for no operator-visible benefit, since a milestone
            # missed on one tick is invisible (the UI just holds its last-
            # known step text and picks it up next tick once AWX has
            # actually ingested the event). Do not "fix" this by adding the
            # wait here.
            # codex adversarial review (feat/390-throbber, T1/P1): the
            # side-channel guarantee this block exists to keep — a
            # milestone-path failure can NEVER affect state/l3_outcome/
            # auto_rollback — was not actually total. _fetch_l3_milestone_
            # from_events already swallows its OWN failures and returns
            # None, but this block's ops_store.update(...) call (or any
            # other unexpected exception here) still sat INSIDE the
            # watcher's OUTER try/except below, which treats ANY exception
            # as a real crash: state=_watch_lost_terminal_state(...),
            # error="job-watch-crashed". RUN_STATUS_UNKNOWN is a DIRTY
            # state that blocks further dispatch — so a purely cosmetic
            # progress-display bug could have dirtied a facility. This
            # nested try/except is the fix: NOTHING in this block can ever
            # reach the outer handler. A failure here just means this
            # tick's progress update is lost — exactly as invisible to the
            # operator as a missed milestone fetch already is (see the
            # comment above), and worth exactly as little ceremony.
            try:
                vocab = _L3_MILESTONE_ORDER.get(action)
                if vocab is not None and seen_started and milestone_ordinal < len(vocab) - 1:
                    milestone_token = await _fetch_l3_milestone_from_events(app, job_id)
                    if milestone_token in vocab:
                        new_ordinal = vocab.index(milestone_token)
                        # Monotonic guard: a lagged or reordered fetch can
                        # only ever hold the displayed step or advance it,
                        # never move it backward. An unrecognized token
                        # (None, or a string outside this action's own
                        # vocabulary) is silently ignored — same fail-open
                        # posture as an outcome-marker fetch that finds
                        # nothing.
                        if new_ordinal > milestone_ordinal:
                            milestone_ordinal = new_ordinal
                            ops_store.update(operation_id, progress_step=milestone_token)
            except Exception:
                logger.exception(
                    "job watch: milestone-progress update failed for operation %s "
                    "(job %s, target %s) — side channel only, op state untouched",
                    operation_id, job_id, _sanitize_audit_field(key),
                )

            await asyncio.sleep(poll_interval)
    except Exception:
        # codex R2-4b: fail-closed outer boundary — an AttributeError on a
        # malformed get_job response (or any other unexpected crash) must
        # never strand a LAUNCHED/RUNNING op mid-flight.
        #
        # codex R3-7 §6 public-safety: the exception's own repr (which may
        # embed a job dict, a URL, or other server-internal detail) goes to
        # the server-side logger ONLY, via logger.exception's traceback —
        # never into op.error, which is a PUBLIC field surfaced through
        # /api/operations/{id} to any authenticated user.
        logger.exception(
            "job watch: unexpected crash for operation %s (job %s, target %s)",
            operation_id, job_id, _sanitize_audit_field(key),
        )
        give_up_state = _watch_lost_terminal_state(action, seen_started)
        ops_store.update(
            operation_id,
            state=give_up_state,
            error="job-watch-crashed",
        )
        # gate round 4 (lkirc B2): same give-up-path separation as the two
        # sites above — see the get_job-failure site's own comment. No
        # clean job read happened here either, so the audit claim is
        # unconditionally RUN_STATUS_UNKNOWN regardless of `give_up_state`.
        _audit_watch_terminal(
            action, key, op.request_id, OperationState.RUN_STATUS_UNKNOWN, None,
            is_auto_rollback=op.auto_rollback_dispatch,
        )


async def _maybe_auto_trigger_rollback(app: FastAPI, operation_id: str, key: str) -> None:
    """Auto-dispatch the rollback command on a deploy's failed_rollback_required
    transition (umbrella #202 WP2, plan §4.5(a)), gated by settings.l3.auto_rollback.

    codex R3-3: the rollback's run_id is the failed deploy op's ``run_id``
    field, NOT its ``request_id`` — for a FRESH dispatch they're the same
    value (run_id is set to request_id explicitly at launch), but for a
    REATTACH to an AWX job this console didn't itself launch, request_id is
    only THIS console instance's bookkeeping id, while run_id is hydrated
    from the job's own extra_vars (or None if unknown — see Operation.run_id's
    docstring). Auto-triggering against the wrong id would dispatch a
    rollback correlated to nothing real. Dedupe is via ``get_or_create``,
    not the exclusive variant: a concurrent MANUAL rollback of the same
    run_id (same action, same target) reattaches to whichever dispatch won
    the race, it never conflicts — there is nothing for it to conflict
    with at this target (a run_id, not a catalog key).

    Runs from inside the watcher (a background task, no ``Request``
    object) — the C5 audit line is hand-assembled here in the same
    "awx write:" shape ``_audit_awx_write`` emits, on ``audit_logger``
    (dmfdeploy/dmf-cms#140, eighth round: the reader now checks that
    identity, so this can no longer be the plain module logger), with
    actor "system:auto-rollback" and a ``linked_request_id`` trailing
    field tying it back to the failed deploy's own request_id for
    correlation.

    codex R2-3: the outcome is recorded on the deploy op's ``auto_rollback``
    field, kept SEPARATE from ``l3_outcome`` — ``l3_outcome`` always keeps
    the RAW launcher marker token (set moments earlier by the watcher's
    terminal-handling block) and is never overwritten here.

    * ``deploy_op.run_id is None`` (codex R3-3): identity unknown — never
      guess; no dispatch, ``auto_rollback="identity-unknown"``. The op
      stays FAILED_ROLLBACK_REQUIRED/RUN_STATUS_UNKNOWN for an operator to
      resolve manually (they can supply the real run_id once known — the
      rollback command itself doesn't require an Operation to exist).
    * ``settings.l3.auto_rollback`` False: no dispatch — the op stays
      FAILED_ROLLBACK_REQUIRED for an operator to act on;
      ``auto_rollback="disabled"``.
    * A concurrent rollback already owns this run_id (``created`` False,
      codex R2-8 — a prior manual POST, or a prior auto-trigger from a
      race on the same op): no new dispatch; ``auto_rollback=
      "already-in-progress"``. The audit line's ``request_id`` reflects the
      EXISTING rollback op's own identity, not the freshly-minted id this
      call generated and then discarded — that fresh id was never actually
      used for anything.
    * Otherwise: dispatch: ``auto_rollback="triggered"``.
    """
    settings = app.state.settings
    ops_store = app.state.operations

    deploy_op = ops_store.get(operation_id)
    if deploy_op is None:
        return

    if deploy_op.run_id is None:
        ops_store.update(operation_id, auto_rollback="identity-unknown")
        return

    if not settings.l3.auto_rollback:
        ops_store.update(operation_id, auto_rollback="disabled")
        return

    run_id = deploy_op.run_id
    fresh_request_id = uuid.uuid4().hex
    reason = f"auto: deploy {key} failed after start (failed_rollback_required)"

    rollback_op, created = ops_store.get_or_create(
        action="rollback", target=run_id,
        request_id=fresh_request_id, initiator="system:auto-rollback",
        auto_rollback_dispatch=True,
    )

    # umbrella dmf-cms#108 fix-round 2: run_id's provenance was checked, not
    # assumed. On a FRESH dispatch it is this console's own request_id
    # (uuid4 hex — see the l3_request_id extra_var call sites), but
    # _extract_run_id_from_job (used when REATTACHING to an AWX job this
    # console instance did not itself just launch — see that function's own
    # docstring) hydrates it by reading extra_vars BACK OUT of AWX's job
    # detail. That is a genuinely different trust boundary: a job template
    # launched directly through AWX (not through this console) controls its
    # own extra_vars, so a hostile l3_request_id/l3_run_id there is not
    # ruled out by anything dmf-cms enforces. Quoted (%r) for the same
    # reason target is quoted in _audit_awx_write's own emission
    # (dmfdeploy/dmf-cms#140, the writer fix) rather than merely
    # control-character-sanitized — this is the SAME "awx write:" shape on
    # the SAME reader, so it needs the SAME boundary guarantee, including
    # the leading `fmt=2` dispatch marker (a fixed literal here — actor is
    # ALSO a fixed literal, quoted as `'system:auto-rollback'` purely so
    # this line satisfies the fmt=2 grammar's contract, not because it is
    # externally influenced; workload/capacity are always blank on this
    # path, quoted-empty for the same reason).
    #
    # dmfdeploy/dmf-cms#140, eighth round (vector-8, provenance): emitted
    # on `audit_logger`, not the plain module `logger`, as of this fix —
    # the reader now requires a record's ACTUAL logger identity to equal
    # `audit_logger`'s own name before it will look at the message at all
    # (audit_events.py's module STATUS NOTE, mechanism 2). `audit_logger`
    # is used for NOTHING else anywhere in this codebase; keeping this
    # dispatch on it is what makes that exclusivity — and therefore the
    # reader's provenance check — actually true for every covered class,
    # not just _audit_awx_write's own.
    if not created:
        # codex R2-8: reattached to an already-in-progress rollback (manual
        # or a racing auto-trigger) — the fresh_request_id we minted above
        # was never persisted anywhere, so the audit line must cite the
        # EXISTING op's own request_id, not that discarded one.
        ops_store.update(operation_id, auto_rollback="already-in-progress")
        audit_logger.info(
            "awx write: fmt=2 action=rollback actor='system:auto-rollback' role=system real_role= "
            "request_id=%s target=%r reason=%r outcome=already-in-progress workload='' capacity='' linked_request_id=%s",
            rollback_op.request_id, run_id, reason, deploy_op.request_id,
        )
        return

    ops_store.update(operation_id, auto_rollback="triggered")

    audit_logger.info(
        "awx write: fmt=2 action=rollback actor='system:auto-rollback' role=system real_role= "
        "request_id=%s target=%r reason=%r outcome=auto-triggered workload='' capacity='' linked_request_id=%s",
        fresh_request_id, run_id, reason, deploy_op.request_id,
    )

    _spawn_rollback_task(app, rollback_op.operation_id, run_id, reason)


def _spawn_rollback_task(app: FastAPI, operation_id: str, run_id: str, reason: str) -> None:
    """Spawn _run_rollback_operation as a tracked background task."""
    task = asyncio.create_task(_run_rollback_operation(app, operation_id, run_id, reason))
    app.state.operation_tasks.add(task)
    task.add_done_callback(app.state.operation_tasks.discard)


async def _run_deploy_operation(  # noqa: C901, PLR0913
    app: FastAPI, operation_id: str, key: str, jt_name: str, workload: str | None = None,
    opposite_jt_name: str | None = None, l3_envelope: dict | None = None,
    topology_params: dict | None = None,
) -> None:
    """Background task to wake AWX and deploy a catalog entry.

    workload (#239) is the validated slug, if the operator supplied one; it
    rides through to AWX as extra_vars={"workload_slug": workload}.

    opposite_jt_name (#24) is the finalise (teardown) job template for this
    same catalog entry, if any — used for the cross-JT running-job guard
    below.

    l3_envelope (#202 WP1) is the capacity preflight's result, computed
    synchronously by the caller (api_catalog_deploy) BEFORE this background
    task is even spawned — the gate must refuse before dispatch, not after.
    Merged into extra_vars alongside workload_slug via
    _build_launch_extra_vars.

    topology_params (umbrella #201 WP3a) is the resolved topology_params
    object (target_facility already replaced with the env's real NetBox
    site slug), computed synchronously by the caller
    (_resolve_topology_seam) BEFORE this background task is spawned — same
    refuse-before-dispatch posture as l3_envelope. None for entries without
    a topology_ref.
    """
    settings = app.state.settings
    ops_store = app.state.operations

    try:
        # Wake AWX (threadpooled to avoid blocking event loop)
        await run_in_threadpool(
            ensure_awx_awake,
            helper_url=settings.awx_autoscale.helper_url,
            bearer_token=settings.awx_autoscale.bearer_token,
            max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )

        # Update state to launching
        ops_store.update(operation_id, state=OperationState.LAUNCHING)

        # Lookup job template
        # First authenticated call after the wake (#295).
        template = await _post_wake_template_lookup(settings, jt_name)
        if template is None:
            ops_store.update(
                operation_id,
                state=OperationState.ERROR,
                error=f"AWX job template '{jt_name}' not found",
            )
            return

        # Check for existing active job (idempotency)
        active_job_id = await run_in_threadpool(
            find_active_job_for_template,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
        )
        if active_job_id is not None:
            # codex R3-3: this is a REATTACH to an AWX job this console
            # didn't itself just launch — hydrate run_id from the job's own
            # extra_vars rather than assuming it's this op's request_id
            # (which is only this NEW dispatch attempt's bookkeeping id).
            run_id = None
            try:
                active_job_detail = await run_in_threadpool(
                    get_job,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    job_id=active_job_id,
                    ssl_verify=settings.awx.ssl_verify,
                )
                run_id = _extract_run_id_from_job(active_job_detail, action="deploy")
            except Exception:
                pass  # identity stays unknown (None) — never guess
            ops_store.update(
                operation_id,
                state=OperationState.LAUNCHED,
                job_id=active_job_id,
                run_id=run_id,
            )
            _spawn_job_watcher(app, operation_id, active_job_id, "deploy", key)
            return

        # Cross-JT guard (#24): a teardown job for this same catalog entry may
        # be running under the finalise job template. Checked here, after the
        # own-JT idempotency reattach (unchanged) and before launch. Plain
        # lookup, not the transient-retry wrapper — this isn't the first
        # post-wake AWX call. Residual check-to-launch TOCTOU window; the
        # AWX-layer concurrency cap (umbrella #254) is the backstop, not
        # closed here.
        if opposite_jt_name:
            opposite_template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=opposite_jt_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if opposite_template is not None:
                opposite_active = await run_in_threadpool(
                    find_active_job_for_template,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    job_template_id=opposite_template["id"],
                    ssl_verify=settings.awx.ssl_verify,
                )
                if opposite_active is not None:
                    ops_store.update(
                        operation_id,
                        state=OperationState.ERROR,
                        error="Conflicting lifecycle operation in progress",
                    )
                    return
            else:
                logger.debug(
                    "Opposite job template '%s' not found in AWX; skipping cross-JT guard for deploy operation %s",
                    opposite_jt_name, operation_id,
                )

        # Launch job
        job_id = await run_in_threadpool(
            launch_job,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
            extra_vars=_build_launch_extra_vars(workload, l3_envelope, topology_params),
        )

        # codex R3-3: a FRESH dispatch's run identity IS its own
        # request_id, set explicitly here — not round-tripped through
        # extra_vars (that's only needed for reattach, above).
        op = ops_store.get(operation_id)
        ops_store.update(
            operation_id,
            state=OperationState.LAUNCHED,
            job_id=job_id,
            run_id=(op.request_id if op is not None else None),
        )
        _spawn_job_watcher(app, operation_id, job_id, "deploy", key)
    except AWXAutoscaleError as exc:
        # Log raw error server-side only, sanitize for client
        logger.error("AWX autoscale error in deploy operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX wake failed",
        )
    except AWXAPIError as exc:
        # Log raw error server-side only, sanitize for client
        logger.error("AWX API error in deploy operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX API error while deploying",
        )
    except urllib.error.URLError as exc:
        logger.error("AWX unreachable in deploy operation %s: %s", operation_id, exc.reason)
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX unreachable while deploying",
        )
    except Exception as exc:
        logger.exception("Unexpected error in deploy operation %s", operation_id)
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="Unexpected error while deploying",
        )


async def _run_teardown_operation(  # noqa: C901
    app: FastAPI, operation_id: str, key: str, jt_name: str,
    opposite_jt_name: str | None = None,
) -> None:
    """Background task to wake AWX and teardown a catalog entry.

    opposite_jt_name (#24) is the configure (deploy) job template for this
    same catalog entry, if any — used for the cross-JT running-job guard
    below.
    """
    settings = app.state.settings
    ops_store = app.state.operations

    try:
        # Wake AWX (threadpooled to avoid blocking event loop)
        await run_in_threadpool(
            ensure_awx_awake,
            helper_url=settings.awx_autoscale.helper_url,
            bearer_token=settings.awx_autoscale.bearer_token,
            max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )

        # Update state to launching
        ops_store.update(operation_id, state=OperationState.LAUNCHING)

        # Lookup job template
        # First authenticated call after the wake (#295).
        template = await _post_wake_template_lookup(settings, jt_name)
        if template is None:
            ops_store.update(
                operation_id,
                state=OperationState.ERROR,
                error=f"AWX job template '{jt_name}' not found",
            )
            return

        # Check for existing active job (idempotency)
        active_job_id = await run_in_threadpool(
            find_active_job_for_template,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
        )
        if active_job_id is not None:
            # codex R3-3: reattach — hydrate run_id from the job's own
            # extra_vars (see the matching comment in _run_deploy_operation).
            run_id = None
            try:
                active_job_detail = await run_in_threadpool(
                    get_job,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    job_id=active_job_id,
                    ssl_verify=settings.awx.ssl_verify,
                )
                run_id = _extract_run_id_from_job(active_job_detail, action="teardown")
            except Exception:
                pass
            ops_store.update(
                operation_id,
                state=OperationState.LAUNCHED,
                job_id=active_job_id,
                run_id=run_id,
            )
            _spawn_job_watcher(app, operation_id, active_job_id, "teardown", key)
            return

        # Cross-JT guard (#24, symmetric with deploy): a deploy job for this
        # same catalog entry may be running under the configure job template.
        # Checked here, after the own-JT idempotency reattach (unchanged) and
        # before launch. Plain lookup, not the transient-retry wrapper — this
        # isn't the first post-wake AWX call. Residual check-to-launch TOCTOU
        # window; the AWX-layer concurrency cap (umbrella #254) is the
        # backstop, not closed here.
        if opposite_jt_name:
            opposite_template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=opposite_jt_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if opposite_template is not None:
                opposite_active = await run_in_threadpool(
                    find_active_job_for_template,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    job_template_id=opposite_template["id"],
                    ssl_verify=settings.awx.ssl_verify,
                )
                if opposite_active is not None:
                    ops_store.update(
                        operation_id,
                        state=OperationState.ERROR,
                        error="Conflicting lifecycle operation in progress",
                    )
                    return
            else:
                logger.debug(
                    "Opposite job template '%s' not found in AWX; skipping cross-JT guard for teardown operation %s",
                    opposite_jt_name, operation_id,
                )

        # Launch job
        job_id = await run_in_threadpool(
            launch_job,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
        )

        # codex R3-3: fresh dispatch — run_id is this op's own request_id.
        op = ops_store.get(operation_id)
        ops_store.update(
            operation_id,
            state=OperationState.LAUNCHED,
            job_id=job_id,
            run_id=(op.request_id if op is not None else None),
        )
        _spawn_job_watcher(app, operation_id, job_id, "teardown", key)
    except AWXAutoscaleError as exc:
        # Log raw error server-side only, sanitize for client
        logger.error("AWX autoscale error in teardown operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX wake failed",
        )
    except AWXAPIError as exc:
        # Log raw error server-side only, sanitize for client
        logger.error("AWX API error in teardown operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX API error while tearing down",
        )
    except urllib.error.URLError as exc:
        logger.error("AWX unreachable in teardown operation %s: %s", operation_id, exc.reason)
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="AWX unreachable while tearing down",
        )
    except Exception as exc:
        logger.exception("Unexpected error in teardown operation %s", operation_id)
        ops_store.update(
            operation_id,
            state=OperationState.ERROR,
            error="Unexpected error while tearing down",
        )


async def _run_rollback_operation(app: FastAPI, operation_id: str, run_id: str, reason: str) -> None:
    """Background task to wake AWX and launch the rollback command for a run
    (umbrella #202 WP2, plan §4.5/§4.6).

    Simpler than _run_deploy_operation/_run_teardown_operation: rollback
    targets a run_id, not a catalog entry, so there's no per-entry cross-JT
    guard and no L3 capacity preflight (this is recovery, not new demand).
    ``settings.l3.rollback_jt_name`` must be a REGISTERED AWX job template
    (WP3 lands the actual play) — its absence is a loud ERROR, never a
    silent no-op skip.

    The ``l3_request_id`` threaded into extra_vars is the dispatching op's
    OWN ``request_id`` (codex R2-7 — a prior draft minted a fresh id here;
    that made the launcher-side extra_vars and the console's own audited/
    dispatched request_id diverge for no reason). Falls back to a fresh
    mint only if the op has somehow already been GC'd out from under this
    background task by the time this runs (defensive, shouldn't happen —
    the op is non-terminal for the op's own lifetime).
    """
    settings = app.state.settings
    ops_store = app.state.operations

    try:
        await run_in_threadpool(
            ensure_awx_awake,
            helper_url=settings.awx_autoscale.helper_url,
            bearer_token=settings.awx_autoscale.bearer_token,
            max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )

        ops_store.update(operation_id, state=OperationState.LAUNCHING)

        # First authenticated call after the wake (#295).
        template = await _post_wake_template_lookup(settings, settings.l3.rollback_jt_name)
        if template is None:
            ops_store.update(
                operation_id,
                state=OperationState.ERROR,
                error="rollback-jt-not-registered",
            )
            return

        op = ops_store.get(operation_id)
        l3_request_id = op.request_id if (op is not None and op.request_id) else uuid.uuid4().hex

        job_id = await run_in_threadpool(
            launch_job,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
            extra_vars={
                "l3_run_id": run_id,
                "l3_rollback_reason": reason,
                "l3_request_id": l3_request_id,
            },
        )

        # codex R3-3: rollback ops never reattach (no active-job idempotency
        # check exists for this action) — always a fresh dispatch, so
        # this OP's OWN run_id field (distinct from the `run_id` param
        # above, which is the DEPLOY's identity this rollback targets) is
        # simply its own request_id.
        ops_store.update(operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=l3_request_id)
        _spawn_job_watcher(app, operation_id, job_id, "rollback", run_id)
    except AWXAutoscaleError as exc:
        logger.error("AWX autoscale error in rollback operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX wake failed")
    except AWXAPIError as exc:
        logger.error("AWX API error in rollback operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX API error while rolling back")
    except urllib.error.URLError as exc:
        logger.error("AWX unreachable in rollback operation %s: %s", operation_id, exc.reason)
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX unreachable while rolling back")
    except Exception:
        logger.exception("Unexpected error in rollback operation %s", operation_id)
        ops_store.update(operation_id, state=OperationState.ERROR, error="Unexpected error while rolling back")


# umbrella #347: the finalise-purge JT name is FROZEN by the launcher
# contract (dmf-runbooks playbooks/finalise-purge.yml's own header) — not
# yet registered in AWX as of this landing (registration rides the next
# release cycle); dmf-cms codes against the name regardless, same posture
# as every other not-yet-registered JT this codebase has shipped against.
_FINALISE_PURGE_JT_NAME = "media-finalise-purge"


async def _run_finalise_purge_operation(  # noqa: PLR0913
    app: FastAPI, operation_id: str, slug: str, expected_service_ids: list[int],
    actor: str, role: str, reason: str,
) -> None:
    """Background task to wake AWX and launch finalise-purge for a workload
    (umbrella #347 WO-A2b-2, operator ruling 2026-08-02: delete permanently).

    Mirrors ``_run_rollback_operation``'s shape, not ``_run_teardown_operation``'s:
    the finalise-purge job template is SHARED across every workload slug
    (like the rollback JT is shared across every run being rolled back),
    not a per-entry template — so, like rollback, this never reattaches to
    an AWX-side already-active job for the JT (there is no identity-safe
    way to do that across slugs without the rollback JT's own dedicated
    run_id wire contract, which finalise-purge's launch contract doesn't
    carry). The ops store's own ``get_or_create_exclusive`` (the caller,
    before this task is ever spawned) is this action's ONLY dedupe.

    extra_vars follow the frozen launcher contract byte-for-byte
    (playbooks/finalise-purge.yml's own header, dmf-runbooks branch
    arc2b-finalise-purge, PR #37): ``workload_slug``,
    ``purge_expected_service_ids`` (MAY be empty — tag-only residue is a
    valid purge target), ``purge_actor``, ``purge_role``, ``purge_reason``,
    and ``l3_request_id`` (this op's own request_id, the same
    dispatch-identity convention ``_run_rollback_operation`` uses).
    """
    settings = app.state.settings
    ops_store = app.state.operations

    try:
        await run_in_threadpool(
            ensure_awx_awake,
            helper_url=settings.awx_autoscale.helper_url,
            bearer_token=settings.awx_autoscale.bearer_token,
            max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )

        ops_store.update(operation_id, state=OperationState.LAUNCHING)

        # First authenticated call after the wake (#295).
        template = await _post_wake_template_lookup(settings, _FINALISE_PURGE_JT_NAME)
        if template is None:
            ops_store.update(
                operation_id,
                state=OperationState.ERROR,
                error="finalise-purge-jt-not-registered",
            )
            return

        op = ops_store.get(operation_id)
        l3_request_id = op.request_id if (op is not None and op.request_id) else uuid.uuid4().hex

        job_id = await run_in_threadpool(
            launch_job,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            job_template_id=template["id"],
            ssl_verify=settings.awx.ssl_verify,
            extra_vars={
                "workload_slug": slug,
                "purge_expected_service_ids": expected_service_ids,
                "purge_actor": actor,
                "purge_role": role,
                "purge_reason": reason,
                "l3_request_id": l3_request_id,
            },
        )

        ops_store.update(operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=l3_request_id)
        _spawn_job_watcher(app, operation_id, job_id, "finalise-purge", slug)
    except AWXAutoscaleError as exc:
        logger.error("AWX autoscale error in finalise-purge operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX wake failed")
    except AWXAPIError as exc:
        logger.error("AWX API error in finalise-purge operation %s: %s", operation_id, _sanitize_audit_field(exc.body))
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX API error while purging")
    except urllib.error.URLError as exc:
        logger.error("AWX unreachable in finalise-purge operation %s: %s", operation_id, exc.reason)
        ops_store.update(operation_id, state=OperationState.ERROR, error="AWX unreachable while purging")
    except Exception:
        logger.exception("Unexpected error in finalise-purge operation %s", operation_id)
        ops_store.update(operation_id, state=OperationState.ERROR, error="Unexpected error while purging")


# umbrella #320/#321 fix-round (gate finding): the read-path fail-closed
# contract (_resolve_observed_active_source below) closed the RENDER-time
# gap, but the WRITE seam (POST switch-source) still trusted whatever
# source_instance the client sent with no re-check of observed truth —
# a client could arm a switch while fresh and still fire it after the
# observation had gone stale/unknown. OBSERVED_SOURCE_STALE_SECONDS is
# the SAME 15s window the frontend's own OBSERVED_SOURCE_STALE_MS enforces
# (InstanceLiveModal.tsx) — one canonical Python-side constant, frozen at
# 15s by the gate ruling; keep both in lock-step by convention (there is
# no shared codegen between the two languages, consistent with this
# codebase's stated preference against extra build-time tooling).
OBSERVED_SOURCE_STALE_SECONDS = 15

# A dedicated, narrowly-scoped clock seam — used ONLY by the observed-flow
# staleness contract below (the stamp in _resolve_observed_active_source
# and the check in _observed_at_is_fresh), never by any other datetime.now()
# call site in this module. Deliberately NOT just "datetime.now" inline:
# monkeypatching the bare `datetime` class globally in a test would risk
# perturbing unrelated code paths in the same request; patching this one
# function lets a test hand back a scripted (stamp-time, check-time) pair
# to prove the staleness branch is real and reachable, without touching
# anything else.
def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _observed_at_is_fresh(observed_at: Optional[str]) -> bool:
    """Fail-closed: a missing or unparseable timestamp is never fresh."""
    if not observed_at:
        return False
    try:
        stamped = datetime.fromisoformat(observed_at)
    except ValueError:
        return False
    return (_utc_now() - stamped).total_seconds() < OBSERVED_SOURCE_STALE_SECONDS


def _switch_source_error_status_code(code: str) -> int:
    """Shared 404/422 mapping for SwitchSourceError — used by both the
    topology read and the switch-source write's pre-dispatch resolve."""
    return 404 if code in ("receiver-not-found", "receiver-not-topology") else 422


_APP_LOGGER_NAME = "dmf_cms"
_STDOUT_HANDLER_NAME = "dmf_cms-stdout"


def _configure_logging() -> None:
    """Give the ``dmf_cms`` logger tree a handler so INFO+ reaches stdout.

    umbrella #425: this module never configured logging anywhere, and
    uvicorn's own default LOGGING_CONFIG only sets up the uvicorn /
    uvicorn.error / uvicorn.access loggers — it leaves the root logger
    without a handler. Every ``logger.info()`` call in this codebase
    (``audit_logger`` above included — the C5 audit record
    ``_audit_awx_write`` emits) therefore fell through to
    ``logging.lastResort``, whose floor is WARNING: INFO records were
    created and immediately dropped before reaching any stream. That is
    why the audit line never appeared in a deployed pod's log despite the
    code being correct and unit-tested (see dmfdeploy#425 — a caplog test
    cannot see this defect, since caplog installs its own handler
    independent of this one).

    Attaches ONE handler to the "dmf_cms" package logger — the parent of
    every ``getLogger(__name__)`` in this codebase — rather than one
    handler per module, and rather than touching the root logger (so
    nothing else sharing this process's logging tree is affected). uvicorn
    itself is unaffected the other direction too: its dictConfig call
    leaves ``disable_existing_loggers`` False and never mentions
    "dmf_cms", so this handler survives regardless of whether it runs
    before or after uvicorn configures its own loggers.

    Idempotent by handler name: ``create_app()`` runs exactly once in a
    real deployment, but the test suite calls it well over a hundred times
    in the same process (one fixture-created app per test in many files).
    Without this guard, each call would stack another handler onto
    "dmf_cms" and every subsequent ``logger.info()`` would print once per
    accumulated handler.

    DECIDED (umbrella dmf-cms#108 fix-round 1): ``propagate`` on "dmf_cms"
    (and therefore on every child logger, ``audit_logger`` included) is
    left at its default, True — NOT set False here. That is a considered
    choice, not an oversight: 19 assertions across 10 test files
    (``test_awx_write_gate.py`` and friends) already depend on the audit
    line propagating all the way to the ROOT logger, because pytest's
    ``caplog`` fixture attaches its capture handler THERE. Setting
    ``propagate=False`` would silently blind every one of them —
    `caplog.records` would just stay empty, no error, tests still green,
    testing nothing. That is a materially worse failure mode than the
    alternative: today, in the actually deployed configuration, this
    "dmf_cms" handler is the ONLY handler anywhere in the chain (uvicorn's
    own dictConfig never touches it — see above), so propagating past it
    lands on nothing and produces no duplicate. If some future change
    ever adds a root handler (a stray ``logging.basicConfig()``, most
    plausibly), every audit line would then print twice — a real but
    strictly less bad outcome (a duplicate line) than losing this
    package's entire caplog-based test coverage would be today. This
    exact property — one write, one stdout line, under the real deployed
    setup — is pinned by
    ``test_awx_write_audit_line_appears_exactly_once_on_stdout_under_deployed_config``
    in ``tests/test_audit_log_stdout.py``, which is what would actually
    catch that future regression.

    NOT DONE (declined, same fix round): the check-then-add above
    (``if any(...): return`` / ``addHandler``) is not atomic — two
    concurrent ``create_app()`` calls in the same process could both
    observe no handler yet and both add one. Nothing in this codebase
    calls ``create_app()`` concurrently: module import (the real
    deployment: ``app = create_app()`` at import time) and uvicorn's own
    single-process serving are both serial, and the test suite's ~120
    calls are sequential test-by-test, never threaded against each other.
    Guarding it (a lock, or an import-time sentinel) would be defending
    against a call pattern that does not exist here — left as a plain
    idempotency check, not a concurrency-safe one, deliberately.
    """
    app_logger = logging.getLogger(_APP_LOGGER_NAME)
    if any(h.get_name() == _STDOUT_HANDLER_NAME for h in app_logger.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.set_name(_STDOUT_HANDLER_NAME)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)


def create_app(settings: Settings | None = None, contract: AppContract | None = None) -> FastAPI:  # noqa: C901, PLR0915
    _configure_logging()
    settings = settings or load_settings()
    if settings.runtime_mode != "local":
        if settings.dev_login_enabled:
            raise RuntimeError("DMF_CONSOLE_DEV_LOGIN_ENABLED is only allowed in local runtime mode")
        if not settings.oidc.configured:
            raise RuntimeError("Authentik OIDC must be configured when DMF_CONSOLE_RUNTIME_MODE is not local")
        if not settings.secret_key.strip() or settings.secret_key.strip().lower() in PLACEHOLDER_SECRET_KEYS:
            raise RuntimeError(
                "DMF_CONSOLE_SECRET_KEY must be set to a random value when DMF_CONSOLE_RUNTIME_MODE is not local"
                " (for example, the output of `openssl rand -hex 32`)"
            )
    contract = contract or load_app_contract(settings.app_contract_path)

    app = FastAPI(
        title=settings.display_name,
        docs_url=None,
        redoc_url=None,
        root_path=settings.base_path if settings.base_path != "/" else "",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.contract = contract
    app.state.setup_request_writer = KubernetesReceiptWriter()
    # Per-app 5s TTL cache of the scope-filtered service list, so the live-view
    # endpoints (polled per-tile) don't re-query NetBox on every tick (WP-D).
    scoped_service_cache = media_workloads.ScopedServiceCache()
    # Added first so it runs inside the proxy-header and base-path middleware:
    # it sees the public scheme and host, and the path without the base prefix.
    # The SameSite=Lax cookie does not stop writes from sibling apps on the same
    # site, so every API write must prove it came from this console's own pages.
    @app.middleware("http")
    async def require_same_origin_for_writes(request: Request, call_next):
        if request.method not in _SAFE_METHODS and request.url.path.startswith("/api/"):
            if not _same_origin_post(request):
                return JSONResponse({"error": "same-origin request required"}, status_code=403)
        return await call_next(request)

    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
    if settings.base_path != "/":
        app.add_middleware(BasePathMiddleware, base_path=settings.base_path)
    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, same_site="lax", https_only=False)
    app.mount("/static", StaticFiles(directory=str(PACKAGE_ROOT / "static"), check_dir=False), name="static")

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "product": settings.display_name,
                "apps": len(contract.apps),
                "auth_mode": "oidc" if settings.oidc.configured else "dev-login",
            }
        )

    @app.get("/api/version", include_in_schema=False)
    async def version() -> JSONResponse:
        return JSONResponse({"version": importlib.metadata.version("dmf-cms")})

    @app.get("/auth/login", response_class=HTMLResponse, name="login")
    async def login(request: Request):
        if settings.oidc.configured:
            discovery = await run_in_threadpool(discovery_document, settings.oidc)
            state = new_state()
            nonce = new_state()
            code_verifier = new_pkce_verifier()
            request.session["oidc_state"] = state
            request.session["oidc_nonce"] = nonce
            request.session["oidc_code_verifier"] = code_verifier
            redirect_uri = str(request.url_for("oidc_callback"))
            return RedirectResponse(
                url=build_authorize_url(
                    discovery,
                    settings.oidc,
                    redirect_uri,
                    state,
                    nonce,
                    pkce_challenge(code_verifier),
                ),
                status_code=302,
            )

        if settings.dev_login_enabled:
            store_user(request.session, dev_user(settings))
            return RedirectResponse(url=_base_path_url("/", settings), status_code=302)

        # OIDC not configured and dev login disabled — show error
        return HTMLResponse(
            content=(
                '<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>Login unavailable</title>'
                '<style>body{background:#0b121f;color:#e2e8f0;font-family:sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}'
                '.card{background:#151e2d;border:1px solid #1f2937;border-radius:.5rem;padding:2rem;text-align:center;max-width:400px}'
                'h1{font-size:1.25rem;margin-bottom:.5rem}p{color:#9ca3af;font-size:.875rem;margin-bottom:1rem}'
                'a{color:#3b82f6;font-size:.875rem}</style></head><body>'
                '<div class="card"><h1>Login unavailable</h1>'
                '<p>Authentik OIDC is not configured for this environment. Configure OIDC or enable dev login for local development.</p>'
                '<a href="/auth/login">Retry</a></div></body></html>'
            ),
            status_code=503,
        )

    @app.get("/auth/logout", response_class=HTMLResponse, name="logout")
    async def logout(request: Request):
        request.session.clear()
        # Use an intermediate HTML page so the cleared-session cookie is set
        # on console.<domain> before the browser leaves this domain.
        # A direct 302 to an external URL may not persist the cookie update.
        # Fallback to "/" (current origin root) — never hardcode a domain
        # that may be stale (e.g. the dmf.example.com placeholder).
        landing = settings.oidc.logout_redirect_url or "/"
        # RP-initiated logout: route the browser through the IdP end-session
        # endpoint so the *SSO* session is terminated, not merely the console
        # session — otherwise Authentik's session survives and the next login is
        # silent (handoff §5b). We deliberately do NOT pass id_token_hint: that
        # would require persisting the id_token in the client-side signed session
        # cookie (browser-stored token material + cookie bloat, codex WP-E P2).
        # RP logout rides client_id + post_logout_redirect_uri instead — the IdP
        # shows a confirm interstitial but the SSO session is still terminated.
        # Falls back to the plain landing when OIDC is unconfigured or the IdP
        # advertises no end-session endpoint.
        if settings.oidc.configured:
            try:
                discovery = await run_in_threadpool(discovery_document, settings.oidc)
                end_session = build_end_session_url(
                    discovery,
                    settings.oidc,
                    post_logout_redirect_uri=landing,
                )
                if end_session:
                    landing = end_session
            except Exception as exc:  # discovery fetch / parse is best-effort
                # umbrella dmf-cms#108 fix-round 4: genuinely ambiguous, not
                # a clean *APIError.body case — discovery_document uses a
                # raw urlopen, so exc is typically an HTTPError (whose str()
                # is a short status/reason phrase) or a JSONDecodeError
                # (whose message can echo a snippet of the fetched body).
                # Sanitized per the "ambiguous -> sanitize" rule.
                logger.warning(
                    "logout: could not build end-session URL, using plain landing: %s",
                    _sanitize_audit_field(str(exc)),
                )
        return HTMLResponse(
            content=(
                f'<!doctype html><html><head><meta charset="utf-8">'
                f'<meta http-equiv="refresh" content="0;url={landing}">'
                f'<title>Logging out…</title>'
                f'<style>body{{background:#0b121f;color:#e2e8f0;font-family:sans-serif;'
                f'display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}}'
                f'.msg{{text-align:center}}h1{{font-size:1.25rem;margin-bottom:.5rem}}'
                f'p{{color:#9ca3af;font-size:.875rem}}</style></head><body>'
                f'<div class="msg"><h1>Logging out…</h1>'
                f'<p>If you are not redirected, <a href="{landing}" style="color:#3b82f6">click here</a>.</p></div>'
                f'</body></html>'
            ),
            status_code=200,
        )

    @app.get("/auth/callback", response_class=HTMLResponse, name="oidc_callback")
    async def oidc_callback(request: Request, code: str | None = None, state: str | None = None):
        if not settings.oidc.configured:
            return RedirectResponse(url="/auth/login", status_code=302)
        if not code or not state or request.session.get("oidc_state") != state:
            return RedirectResponse(url="/auth/login", status_code=302)

        discovery = await run_in_threadpool(discovery_document, settings.oidc)
        code_verifier = str(request.session.get("oidc_code_verifier", ""))
        token = await run_in_threadpool(
            exchange_code_for_token,
            discovery,
            settings.oidc,
            code,
            str(request.url_for("oidc_callback")),
            code_verifier or None,
        )
        access_token = str(token.get("access_token", ""))
        if not access_token:
            return RedirectResponse(url="/", status_code=302)
        claims = await run_in_threadpool(fetch_userinfo, discovery, access_token)
        store_user(request.session, user_from_claims(claims))
        return RedirectResponse(url=_base_path_url("/", settings), status_code=302)

    @app.post("/api/admin/invitations")
    async def create_passkey_invitation(request: Request):
        # Self-scoped action, not admin surface: the handler below takes no
        # request body and no target-user parameter, minting an invitation
        # only for the caller's own subject/email/display_name. There is no
        # cross-user reach here for a role floor to protect, so this gate
        # exists solely to require an authenticated session (viewer is the
        # floor of ROLE_ORDER, and current_role() already falls back to it).
        # The view-as concern GATE-G24 raised does not apply: view-as only
        # lowers effective_user.role, never subject/email/display_name, so a
        # downgraded admin still mints an invitation for themselves alone.
        user, err = _require_min_role(request, "viewer")
        if err is not None:
            return err

        if not settings.authentik.configured:
            return JSONResponse({"error": "authentik API not configured"}, status_code=503)

        if not settings.authentik.enrollment_flow_slug:
            return JSONResponse({"error": "no enrollment flow configured"}, status_code=503)

        try:
            result = await run_in_threadpool(
                create_invitation,
                api_url=settings.authentik.api_url,
                api_token=settings.authentik.api_token,
                flow_slug=settings.authentik.enrollment_flow_slug,
                username=user.subject,
                email=user.email,
                display_name=user.display_name,
                ttl_hours=settings.authentik.invitation_ttl_hours,
                public_base_url=settings.authentik.enrollment_base_url,
            )
            return JSONResponse({
                "enrollment_url": result["enrollment_url"],
                "expires": result["expires"],
            })
        except AuthentikAPIError as exc:
            # Log raw error server-side only, sanitize for client (matches
            # the AWX error paths elsewhere in this module). This gate was
            # just lowered from admin to viewer (dmfdeploy/dmfdeploy#423),
            # so a raw Authentik response body reaching the client is no
            # longer bounded by an admin-trust assumption.
            #
            # umbrella dmf-cms#108 fix-round 4: that same PR #107 fix round
            # (15109be) moved exc.body OUT of the HTTP response (JSON-
            # encoded, so control characters were already escaped there)
            # and INTO this log line (not JSON, %s-formatted) — closing a
            # disclosure vector and opening an injection one in the same
            # edit. Both fields here are externally influenced: user.subject
            # is an OIDC claim, and exc.body is upstream-supplied — the ONE
            # value in this whole sweep that a third party (Authentik, or
            # anything able to shape its error responses) controls most
            # directly, not merely something dmf-cms passes through
            # unvalidated.
            logger.error(
                "Authentik API error minting passkey invitation for %s: %s",
                _sanitize_audit_field(user.subject), _sanitize_audit_field(exc.body),
            )
            return JSONResponse({"error": "authentik API error"}, status_code=exc.status)

    @app.post("/api/setup-requests/born-inventory-secretid-issue")
    async def create_born_inventory_setup_request(request: Request):  # noqa: C901
        """Persist one authenticated, immutable C5 receipt for setup-only 694."""
        settings = request.app.state.settings
        # Authentication and session authorization come first, so a caller who
        # is not allowed in cannot learn whether the action is configured.
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        real_user = session_user(request.session)
        if real_user is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        # Break-glass is recognised by either name signal (the OIDC subject
        # can be opaque, so the login name is checked too) or by group. A
        # session whose subject came from a fallback and not from the OIDC sub
        # claim has no attributable actor, so it is rejected as well.
        if (
            settings.runtime_mode != "cluster"
            or settings.dev_login_enabled
            or not real_user.subject_from_claim
            or real_user.subject in BREAK_GLASS_USERNAMES
            or real_user.username in BREAK_GLASS_USERNAMES
            or BREAK_GLASS_GROUP in real_user.groups
        ):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not settings.oidc.configured or not settings.setup_requests.configured:
            return JSONResponse({"error": "setup request action unavailable"}, status_code=503)

        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return JSONResponse({"error": "application/json required"}, status_code=415)
        try:
            raw_body = await request.body()
            if len(raw_body) > 4096:
                return JSONResponse({"error": "request body too large"}, status_code=413)
            body = json.loads(raw_body)
        except (ValueError, json.JSONDecodeError):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict) or set(body) != {"reason"}:
            return JSONResponse({"error": "request must contain only reason"}, status_code=400)
        reason = body.get("reason")
        if not isinstance(reason, str):
            return JSONResponse({"error": "invalid reason"}, status_code=400)

        try:
            receipt = make_receipt(
                env_id=settings.setup_requests.env_id,
                cluster_uid=settings.setup_requests.cluster_uid,
                actor=real_user.subject,
                role=user.role,
                reason=reason,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        data = receipt["data"]
        assert isinstance(data, dict)
        # The audit line records the same actor, effective role, request id
        # and reason as the receipt. The reason is bounded, operator-supplied
        # free text that the plan requires to be non-secret. Both the receipt
        # and this line record it after surrounding whitespace is trimmed
        # (control characters are rejected before trimming). Each call spells
        # out a literal action, which the outcome-completeness test requires.
        receipt_name = f"request-{data['request_id']}"
        try:
            await asyncio.to_thread(
                request.app.state.setup_request_writer.create_and_verify,
                receipt,
            )
        except ReceiptAlreadyExists:
            _audit_awx_write(
                request, user, action="born-inventory-secretid-issue", target=receipt_name,
                request_id=str(data["request_id"]), reason=str(data["reason"]),
                outcome="request-id-collision",
            )
            return JSONResponse({"error": "request id collision; retry"}, status_code=409)
        except ReceiptStoreError:
            _audit_awx_write(
                request, user, action="born-inventory-secretid-issue", target=receipt_name,
                request_id=str(data["request_id"]), reason=str(data["reason"]),
                outcome="store-failed",
            )
            return JSONResponse({"error": "setup request could not be recorded"}, status_code=503)

        _audit_awx_write(
            request, user, action="born-inventory-secretid-issue", target=receipt_name,
            request_id=str(data["request_id"]), reason=str(data["reason"]),
            outcome="issued",
        )
        return JSONResponse(
            {
                "request_id": data["request_id"],
                "action": SETUP_REQUEST_ACTION,
                "expires_at": int(data["expires_at"]),
            },
            status_code=201,
        )

    # ------------------------------------------------------------------
    # Async operation tracking endpoints
    # ------------------------------------------------------------------
    @app.get("/api/operations/{operation_id}")
    async def api_operation_status(request: Request, operation_id: str):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        op = request.app.state.operations.get(operation_id)
        if op is None:
            return JSONResponse({"error": "operation not found"}, status_code=404)
        # Knowing an operation_id must not confer authorization: apply the
        # same scoped-disclosure guard the finalise-purge paths use. A hidden
        # op answers exactly like an unknown id, so existence is not confirmed.
        user = session_user(request.session)
        tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
        if not purge_op_visible_to_scope(op, tenant_slugs):
            return JSONResponse({"error": "operation not found"}, status_code=404)
        return JSONResponse(op.to_dict())

    # ------------------------------------------------------------------
    # AWX workflow endpoints
    # ------------------------------------------------------------------
    @app.get("/api/workflows")
    async def api_workflows_list(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.awx.configured:
            return JSONResponse({"error": "AWX API not configured"}, status_code=503)
        # Default: the catalog-launcher allow-list only, so internal/spike AWX
        # templates never render on any default surface (Art. 3). An ADMIN may
        # opt into the full, unfiltered AWX inventory (the expert view) with
        # ?all=true — nothing is lost, it just isn't the default. A non-admin
        # passing ?all=true is still filtered (fail-closed).
        want_all = request.query_params.get("all", "").strip().lower() in ("1", "true", "yes")
        user = effective_user(request.session)
        show_all = want_all and user is not None and role_at_least(user.role, "admin")
        # Only the AWX call is guarded: an OSError from the catalog read below
        # is a local failure after AWX replied, so it must not be labelled as
        # AWX state. It takes the framework's generic 500 (no detail leaks).
        try:
            templates = await run_in_threadpool(
                list_job_templates,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                ssl_verify=settings.awx.ssl_verify,
            )
        except AWXAPIError as exc:
            return _upstream_error_response(exc, source="AWX")
        except OSError as exc:
            # #292: AWX asleep (connection refused) or unreachable is an
            # expected state for this poller, not a 500.
            reason = _awx_degraded_reason(exc, autoscale_enabled=settings.awx_autoscale.enabled)
            logger.warning("workflows list: AWX did not answer (%s): %s", reason, _sanitize_audit_field(str(exc)))
            return JSONResponse({"templates": [], "reason": reason})
        if not show_all:
            allowed = _catalog_launcher_jt_names()
            templates = [t for t in templates if t.get("name") in allowed]
        return JSONResponse({
            "filtered": not show_all,
            "templates": [
                {
                    "id": t["id"],
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "type": t.get("type", "job_template"),
                }
                for t in templates
            ]
        })

    @app.post("/api/workflows/{workflow_name}/launch")
    async def api_workflow_launch(request: Request, workflow_name: str):  # noqa: C901
        # Operator+ gate (was login-only — a viewer could launch by curl).
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        # C5: validate reason + allocate request_id BEFORE any early return
        # (incl. the config 503s) so EVERY post-auth path is audited and echoes
        # request_id, and a missing reason is a 400 even when AWX is dark.
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex
        if not settings.awx.configured:
            _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="awx-not-configured")
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)
        # #24: a catalog lifecycle JT (configure/finalise) launched through
        # this generic endpoint must resolve to the SAME per-entry lock as
        # /api/catalog/{key}/deploy|teardown — see _catalog_jt_lifecycle_map.
        # Applies uniformly ahead of the async/sync split below, since
        # ambiguity is a static catalog-data property independent of
        # autoscale configuration.
        lifecycle_jt_map, ambiguous_lifecycle_jts = _catalog_jt_lifecycle_map()
        if workflow_name in ambiguous_lifecycle_jts:
            # Fail-closed (codex GATE-24R2 finding 1): refuse rather than
            # guess which catalog entry/action this JT name belongs to.
            # Never falls through to the plain launch path below — that
            # would reintroduce the #24 bypass for exactly the ambiguous JTs.
            _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="ambiguous-lifecycle-jt")
            return JSONResponse(
                {"error": "ambiguous catalog lifecycle mapping for this job template", "request_id": request_id},
                status_code=500,
            )
        lifecycle = lifecycle_jt_map.get(workflow_name)

        # codex R2-2: a JT that maps to a catalog lifecycle action is
        # REFUSED here outright — the #202 WP2 run-tracking/facility-lock/
        # auto-rollback machinery only exists on the catalog endpoints
        # (/api/catalog/{key}/deploy|teardown, /api/runs/{run_id}/rollback).
        # A prior WP2-B draft instead dispatched a mapped JT through this
        # generic endpoint using the SAME per-entry lock (#24's fix) but
        # WITHOUT any of #202's tracking/lock/rollback wiring — a working
        # bypass around every WP2 guarantee for exactly the JTs those
        # guarantees exist to protect. Applies regardless of autoscale mode
        # (checked before the async/sync split). Non-lifecycle JTs
        # (Activity lane's generic launches, internal/spike templates) are
        # entirely untouched — this only refuses JTs the catalog itself
        # declares as a configure/finalise stage.
        if lifecycle is not None:
            catalog_key, mapped_action, _opposite_jt_name = lifecycle
            _audit_awx_write(request, user, action=mapped_action, target=catalog_key, request_id=request_id, reason=reason, outcome="lifecycle-jt-refused")
            return JSONResponse(
                {"error": "use-catalog-endpoint", "catalog_key": catalog_key, "request_id": request_id},
                status_code=409,
            )

        # Async operation flow (when autoscale enabled)
        if settings.awx_autoscale.enabled:
            if not settings.awx_autoscale.configured:
                _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="autoscale-misconfigured")
                return JSONResponse({"error": "AWX autoscale enabled but misconfigured", "request_id": request_id}, status_code=503)

            ops_store = request.app.state.operations

            # Atomic dedupe: find existing or create new under one lock
            op, created = ops_store.get_or_create(
                action="launch", target=workflow_name,
                request_id=request_id, initiator=user.subject,
            )

            if not created:
                # Existing operation found - return it without spawning new task
                # v1 behavior: browser refresh loses live spinner but re-clicking
                # safely reattaches via get_or_create (no double launch)
                _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="reattached")
                return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=200)

            # Spawn background task with tracking
            task = asyncio.create_task(_run_launch_operation(
                request.app, op.operation_id, workflow_name
            ))
            request.app.state.operation_tasks.add(task)
            task.add_done_callback(request.app.state.operation_tasks.discard)

            _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="dispatched")
            return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=202)

        # Sync flow (autoscale disabled)
        try:
            template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=workflow_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if template is None:
                _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="not-found")
                return JSONResponse({"error": f"workflow '{workflow_name}' not found in AWX", "request_id": request_id}, status_code=404)

            # codex R2-2: lifecycle-mapped JTs are refused above, before the
            # async/sync split — by construction, `lifecycle` is always
            # None here. Non-catalog JTs only.
            job_id = await run_in_threadpool(
                launch_job,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
            )
            _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome="launched")
            return JSONResponse({"job_id": job_id, "status": "launched", "request_id": request_id})
        except AWXAPIError as exc:
            _audit_awx_write(request, user, action="launch", target=workflow_name, request_id=request_id, reason=reason, outcome=f"awx-error:{exc.status}")
            return _upstream_error_response(exc, source="AWX", request_id=request_id)

    @app.get("/api/workflows/jobs/{job_id}")
    async def api_workflow_job_status(request: Request, job_id: int):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.awx.configured:
            return JSONResponse({"error": "AWX API not configured"}, status_code=503)
        try:
            info = await run_in_threadpool(
                get_job_status,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_id=job_id,
                ssl_verify=settings.awx.ssl_verify,
            )
            return JSONResponse({
                "job_id": info.job_id,
                "status": info.status,
                "name": info.name,
                "url": info.url,
                "elapsed": info.elapsed,
                "failed": info.failed,
            })
        except (OSError, AWXTransportError) as exc:
            # #652: a job's status has no honest empty value, so an AWX that
            # did not answer is a 503 carrying the /api/changes/jobs reason.
            # The client wraps a read-time drop in AWXTransportError, so it is
            # caught before AWXAPIError.
            reason = _awx_degraded_reason(exc, autoscale_enabled=settings.awx_autoscale.enabled)
            logger.warning("workflow job status: AWX did not answer (%s): %s", reason, _sanitize_audit_field(str(exc)))
            note = "AWX is not running" if reason == "awx-not-running" else "AWX is unreachable"
            return JSONResponse({"error": note, "reason": reason}, status_code=503)
        except AWXAPIError as exc:
            return _upstream_error_response(exc, source="AWX")

    # ------------------------------------------------------------------
    # User and contract API endpoints (for React frontend)
    # ------------------------------------------------------------------
    @app.get("/api/me")
    async def api_current_user(request: Request):
        real = session_user(request.session)
        if real is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        user = effective_user(request.session)
        assert user is not None  # non-None whenever real is non-None
        return JSONResponse({
            "subject": user.subject,
            "display_name": user.display_name,
            "email": user.email,
            # role is always the EFFECTIVE role (what gates enforce + nav shows);
            # real_role is the identity's true ceiling; view_as_active flags the
            # simulated downgrade so the UI can surface the reset affordance.
            "role": user.role,
            "real_role": real.role,
            "view_as_active": user.role != real.role,
            "groups": user.groups,
            "awx_configured": settings.awx.configured,
            "authentik_configured": settings.authentik.configured,
            "approval_enabled": settings.approval.configured,
        })

    register_approval_routes(app, lambda request: _require_min_role(request, "admin"))

    @app.get("/api/platform-trust")
    async def api_platform_trust(request: Request):
        """Public facts about the local certificate authority and the sandbox.

        Needs a signed-in user, like /api/me. Nothing here is secret: the
        fingerprint is the value a user compares with the one on their device.
        """
        if session_user(request.session) is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        trust = settings.platform_trust
        return JSONResponse({
            "network_mode": trust.network_mode,
            "approval_page_name": trust.approval_page_name,
            "ca_fingerprint_sha256": trust.ca_fingerprint_sha256,
            "ca_not_after": trust.ca_not_after,
            "sandbox": trust.sandbox,
        })

    @app.post("/api/me/view-as")
    async def api_set_view_as(request: Request):
        """Admin-only, session-scoped, strictly-downgrade role simulation.

        Authorizes against the REAL user (never the effective one) so the
        gate can't be escaped or re-entered from inside a downgrade. Groups
        stay real; only the role is simulated (ADR-0028-safe).
        """
        real = session_user(request.session)
        if real is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if real.role != "admin":
            return JSONResponse({"error": "forbidden"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            body = None
        role = (body or {}).get("role")
        if not isinstance(role, str) or role not in VIEW_AS_ROLES:
            # Rejects admin (not a downgrade) and any unknown role — fail closed.
            return JSONResponse(
                {"error": "invalid-role", "detail": f"role must be one of {sorted(VIEW_AS_ROLES)}"},
                status_code=400,
            )
        request.session["view_as"] = role
        request_id = uuid.uuid4().hex
        # C5 audit line (actor / real role / request-id / simulated role).
        logger.info(
            "view-as set: actor=%s real_role=%s view_as=%s request_id=%s",
            _sanitize_audit_field(real.subject),
            real.role,
            role,
            request_id,
        )
        return JSONResponse({
            "role": role,
            "real_role": real.role,
            "view_as_active": True,
            "request_id": request_id,
        })

    @app.delete("/api/me/view-as")
    async def api_clear_view_as(request: Request):
        """Reset an active view-as. Authorizes against the REAL user so reset
        works while downgraded (an effective-viewer admin can still reset)."""
        real = session_user(request.session)
        if real is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        request.session.pop("view_as", None)
        request_id = uuid.uuid4().hex
        logger.info(
            "view-as cleared: actor=%s real_role=%s request_id=%s",
            _sanitize_audit_field(real.subject),
            real.role,
            request_id,
        )
        return JSONResponse({
            "role": real.role,
            "real_role": real.role,
            "view_as_active": False,
            "request_id": request_id,
        })

    @app.get("/api/contract")
    async def api_get_contract(request: Request):
        user = session_user(request.session)
        if user is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse({
            "product_name": contract.product_name,
            "facility_name": contract.facility_name,
            "catalog_source": contract.catalog_source,
            "apps": [
                {
                    "key": app.key,
                    "display_name": app.display_name,
                    "lane": app.lane,
                    "summary": app.summary,
                    "links": [{"name": link.name, "url": link.url} for link in app.deep_links],
                }
                for app in contract.apps
            ],
        })

    # ------------------------------------------------------------------
    # Admin dashboard endpoints (role: admin only)
    # ------------------------------------------------------------------
    @app.get("/api/admin/health")
    async def api_admin_health(request: Request):  # noqa: C901
        # Effective-role gate: an admin under an active view-as downgrade is
        # 403 here too, so the admin surface can't be reached from inside a
        # downgrade (WP-B: enforced server-side, not just in the nav).
        _, err = _require_min_role(request, "admin")
        if err is not None:
            return err

        def _ping_authentik() -> dict:
            if not settings.authentik.configured:
                return {"connected": False, "note": "Not configured"}
            try:
                t0 = time.monotonic()
                users = list_users(
                    api_url=settings.authentik.api_url,
                    api_token=settings.authentik.api_token,
                )
                ms = round((time.monotonic() - t0) * 1000)
                return {"connected": True, "latency_ms": ms, "user_count": len(users)}
            except AuthentikAPIError as exc:
                # #652: str(exc) embeds the upstream body; keep it in the log.
                logger.warning("admin health: Authentik API error (status %s): %s", exc.status, _sanitize_audit_field(exc.body))
                return {"connected": False, "error": f"Authentik API {exc.status}"}
            except Exception as exc:
                logger.warning("admin health: Authentik unreachable: %s", _sanitize_audit_field(str(exc)))
                return {"connected": False, "error": "Authentik is unreachable"}

        def _ping_awx() -> dict:
            if not settings.awx.configured:
                return {"connected": False, "note": "Not configured"}
            try:
                t0 = time.monotonic()
                templates = list_job_templates(
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    ssl_verify=settings.awx.ssl_verify,
                )
                ms = round((time.monotonic() - t0) * 1000)
                return {"connected": True, "latency_ms": ms, "template_count": len(templates)}
            except AWXAPIError as exc:
                # #430: str(exc) embeds the upstream body; keep it in the log.
                logger.warning("admin health: AWX API error (status %s): %s", exc.status, _sanitize_audit_field(exc.body))
                return {"connected": False, "error": f"AWX API {exc.status}"}
            except OSError as exc:
                # #292: asleep or unreachable AWX is a state, not an error.
                reason = _awx_degraded_reason(exc, autoscale_enabled=settings.awx_autoscale.enabled)
                logger.warning("admin health: AWX did not answer (%s): %s", reason, _sanitize_audit_field(str(exc)))
                note = "AWX is not running" if reason == "awx-not-running" else "AWX is unreachable"
                return {"connected": False, "reason": reason, "note": note}

        def _ping_netbox() -> dict:
            if not settings.netbox.configured:
                return {"connected": False, "note": "Not configured"}
            try:
                t0 = time.monotonic()
                netbox.ping(
                    api_url=settings.netbox.api_url,
                    api_token=settings.netbox.api_token,
                    ssl_verify=settings.netbox.ssl_verify,
                )
                ms = round((time.monotonic() - t0) * 1000)
                return {"connected": True, "latency_ms": ms}
            except netbox.NetboxAPIError as exc:
                # #652: str(exc) embeds the upstream body; keep it in the log.
                logger.warning("admin health: NetBox API error (status %s): %s", exc.status, _sanitize_audit_field(exc.body))
                return {"connected": False, "error": f"NetBox API {exc.status}"}
            except Exception as exc:
                logger.warning("admin health: NetBox unreachable: %s", _sanitize_audit_field(str(exc)))
                return {"connected": False, "error": "NetBox is unreachable"}

        def _ping_prometheus() -> dict:
            if not settings.prometheus.configured:
                return {"connected": False, "note": "Not configured"}
            try:
                t0 = time.monotonic()
                prometheus.ping(url=settings.prometheus.url)
                ms = round((time.monotonic() - t0) * 1000)
                return {"connected": True, "latency_ms": ms}
            except prometheus.PrometheusAPIError as exc:
                # #652: str(exc) embeds the upstream body; keep it in the log.
                logger.warning("admin health: Prometheus API error (status %s): %s", exc.status, _sanitize_audit_field(exc.body))
                return {"connected": False, "error": f"Prometheus API {exc.status}"}
            except Exception as exc:
                logger.warning("admin health: Prometheus unreachable: %s", _sanitize_audit_field(str(exc)))
                return {"connected": False, "error": "Prometheus is unreachable"}

        # Each ping blocks on its own socket. Run them side by side off the
        # loop so one admin request waits for the slowest upstream, not the sum.
        authentik_health, awx_health, netbox_health, prometheus_health = await asyncio.gather(
            run_in_threadpool(_ping_authentik),
            run_in_threadpool(_ping_awx),
            run_in_threadpool(_ping_netbox),
            run_in_threadpool(_ping_prometheus),
        )
        return JSONResponse({
            "authentik": authentik_health,
            "awx": awx_health,
            "netbox": netbox_health,
            "prometheus": prometheus_health,
        })

    @app.get("/api/admin/users")
    async def api_admin_users(request: Request):
        # Effective-role gate: an admin under an active view-as downgrade is
        # 403 here too, so the admin surface can't be reached from inside a
        # downgrade (WP-B: enforced server-side, not just in the nav).
        _, err = _require_min_role(request, "admin")
        if err is not None:
            return err
        if not settings.authentik.configured:
            return JSONResponse({"error": "Authentik not configured"}, status_code=503)

        raw_users = await run_in_threadpool(
            list_users,
            api_url=settings.authentik.api_url,
            api_token=settings.authentik.api_token,
        )

        def _dmf_role(group_names: set[str]) -> str:
            for role in reversed(ROLE_ORDER):
                if group_names & ROLE_GROUPS[role]:
                    return role
            return "viewer"

        def _user_type(raw_type: str) -> str:
            # human = a person's login; machine = a service/automation principal.
            # Fail-safe default for unknown/missing type is "machine": a novel
            # Authentik type is far more likely a new automation kind than a new
            # human kind, and mislabeling a machine as human is the worse failure
            # (it invites casual trust of a non-human principal). So anything not
            # explicitly a known human type stays on the machine side.
            if raw_type in _HUMAN_USER_TYPES:
                return "human"
            return "machine"

        users_out = []
        for u in raw_users:
            if not u.get("is_active", True):
                continue
            group_names = {g.get("name", "") for g in u.get("groups_obj", [])}
            username = u.get("username", "")
            users_out.append({
                "username": username,
                "display_name": u.get("name", ""),
                "email": u.get("email", ""),
                "role": _dmf_role(group_names),
                "last_login": u.get("last_login"),
                "is_active": u.get("is_active", True),
                "user_type": _user_type(u.get("type", "")),
                # ADR-0028 C4: break-glass is a sanctioned exception, never a
                # routine role — flag it so the UI can mark it distinctly.
                # Two independent signals: a known username anchor (akadmin)
                # and membership in the platform-seeded break-glass group (the
                # dmf-infra-seeded rescue admin need not be named "akadmin").
                "is_break_glass": (
                    username in BREAK_GLASS_USERNAMES
                    or BREAK_GLASS_GROUP in group_names
                ),
            })

        return JSONResponse({"users": users_out})

    @app.get("/api/admin/jobs")
    async def api_admin_jobs(request: Request):
        # Effective-role gate: an admin under an active view-as downgrade is
        # 403 here too, so the admin surface can't be reached from inside a
        # downgrade (WP-B: enforced server-side, not just in the nav).
        _, err = _require_min_role(request, "admin")
        if err is not None:
            return err
        if not settings.awx.configured:
            return JSONResponse({"jobs": []})

        raw_jobs = await run_in_threadpool(
            list_recent_jobs,
            api_url=settings.awx.api_url,
            api_token=settings.awx.api_token,
            ssl_verify=settings.awx.ssl_verify,
        )

        # Mirror the /api/workflows contract: filtered to catalog launchers by
        # default; an admin (this endpoint is already admin-gated on the
        # effective role, so a view-as downgrade is 403 above) may opt into the
        # full history with ?all=true. Response carries filtered:bool.
        want_all = request.query_params.get("all", "").strip().lower() in ("1", "true", "yes")
        if not want_all:
            allowed = _catalog_launcher_jt_names()
            raw_jobs = [j for j in raw_jobs if j.get("name", "") in allowed]

        jobs_out = [
            {
                "id": j.get("id"),
                "name": j.get("name", ""),
                "status": j.get("status", ""),
                "started": j.get("started"),
                "finished": j.get("finished"),
                "elapsed": j.get("elapsed", 0.0),
                "failed": j.get("failed", False),
            }
            for j in raw_jobs
        ]

        return JSONResponse({"filtered": not want_all, "jobs": jobs_out})

    # ------------------------------------------------------------------
    # Admin groups endpoint
    # ------------------------------------------------------------------
    @app.get("/api/admin/groups")
    async def api_admin_groups(request: Request):
        # Effective-role gate: an admin under an active view-as downgrade is
        # 403 here too, so the admin surface can't be reached from inside a
        # downgrade (WP-B: enforced server-side, not just in the nav).
        _, err = _require_min_role(request, "admin")
        if err is not None:
            return err
        if not settings.authentik.configured:
            return JSONResponse({"groups": []})

        try:
            groups_data = await run_in_threadpool(
                list_groups,
                api_url=settings.authentik.api_url,
                api_token=settings.authentik.api_token,
            )
            groups = []
            for g in groups_data:
                users = g.get("users_obj", [])
                groups.append({
                    "pk": g.get("pk"),
                    "name": g.get("name"),
                    "user_count": len(users),
                    "users": [
                        {"username": u.get("username"), "display_name": u.get("name")}
                        for u in users
                    ],
                })
            return JSONResponse({"groups": groups})
        except AuthentikAPIError as exc:
            return _upstream_error_response(exc, source="Authentik")

    # ------------------------------------------------------------------
    # Monitoring endpoints
    # ------------------------------------------------------------------
    @app.get("/api/workspace/health")
    async def api_workspace_health(request: Request):
        """Workspace "are we OK?" core signal (#174 WP2).

        Reads the live alert set (the #166 suite) via the Prometheus alerts
        API — labels AND annotations, unlike the raw ``ALERTS`` series — and
        flattens it to the console contract. Fail-soft by design: every
        outcome is a 200 with an explicit state; the three non-OK states
        (not configured / unreachable / no Watchdog) are content, never raw
        errors (Constitution Arts. 1+8). The always-firing Watchdog alert is
        the pipeline-liveness proof that lets a zero-alert answer render as
        *verified* green instead of silence.
        """
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.prometheus.configured:
            return JSONResponse(
                {
                    "configured": False,
                    "reachable": False,
                    "reason": "prometheus-not-configured",
                    "watchdog_firing": False,
                    "alerts": [],
                }
            )
        try:
            raw_alerts = await run_in_threadpool(
                prometheus.list_alerts, url=settings.prometheus.url
            )
        except Exception as exc:
            # umbrella dmf-cms#108 fix-round 4: exc may be PrometheusAPIError
            # (raised by prometheus.list_alerts), whose str() embeds its own
            # raw response body — upstream response content, same category
            # as the AWX/Authentik .body sites above.
            logger.warning("workspace health: alert fetch failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse(
                {
                    "configured": True,
                    "reachable": False,
                    "reason": "prometheus-unreachable",
                    "watchdog_firing": False,
                    "alerts": [],
                }
            )
        watchdog_firing = False
        severity_rank = {"critical": 0, "warning": 1, "info": 2}
        alerts = []
        for alert in raw_alerts:
            labels = alert.get("labels") or {}
            annotations = alert.get("annotations") or {}
            name = labels.get("alertname", "unknown")
            severity = labels.get("severity", "")
            state = alert.get("state", "")
            if name == "Watchdog" or severity == "none":
                # Deadman signal, not a problem: firing == pipeline alive.
                if state == "firing":
                    watchdog_firing = True
                continue
            if state != "firing":
                # The core contracts on firing alerts only (plan §3 WP2;
                # GATE-22 P2): an alert inside its for: pending window is
                # not yet a current problem.
                continue
            if severity in _BELOW_WARNING_SEVERITIES:
                # Severity floor (Constitution Art. 4 / Alarm Philosophy):
                # "Current problems" carries classified operator conditions
                # only. The below-warning advisory classes (info / advisory /
                # notice — the Alarm Philosophy stub's sub-warning tiers) are
                # not problems: not necessary/unique/actionable (EEMUA 191).
                # They belong on the expert Monitoring lane
                # (/api/monitoring/alerts, unfiltered), not the "are we OK?"
                # core. A firing alert with a blank/UNKNOWN severity is NOT
                # dropped (fail-safe: never hide a real condition on a bad or
                # missing label).
                continue
            # Identity is the full label set, not alertname+instance — one
            # rule can fire per namespace/pod with a shared or blank
            # instance (GATE-22 P2). The fingerprint keys UI rows; the
            # residual labels give the operator the distinguishing context.
            fingerprint = hashlib.sha256(
                "|".join(f"{k}={v}" for k, v in sorted(labels.items())).encode()
            ).hexdigest()[:16]
            context = " ".join(
                f"{k}={v}"
                for k, v in sorted(labels.items())
                if k not in ("alertname", "severity", "instance") and v
            )
            alerts.append(
                {
                    "id": fingerprint,
                    "name": name,
                    "state": state,
                    "severity": severity,
                    "instance": labels.get("instance", ""),
                    "context": context,
                    "summary": annotations.get("summary", ""),
                    "description": annotations.get("description", ""),
                    "runbook_url": annotations.get("runbook_url", ""),
                    "active_at": alert.get("activeAt", ""),
                }
            )
        # Deterministic order (severity, then name, then fingerprint):
        # unchanged data must produce an unchanged list (hard gate 5).
        alerts.sort(key=lambda a: (severity_rank.get(a["severity"], 1), a["name"], a["id"]))
        return JSONResponse(
            {
                "configured": True,
                "reachable": True,
                # watchdog-missing is an explicit reason token, not silence
                # (GATE-22 P3): rules may simply not be loaded.
                "reason": "" if watchdog_firing else "watchdog-missing",
                "watchdog_firing": watchdog_firing,
                "alerts": alerts,
            }
        )

    @app.get("/api/monitoring/alerts")
    async def api_monitoring_alerts(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.prometheus.configured:
            return JSONResponse({"alerts": []})
        try:
            alerts = await run_in_threadpool(prometheus.list_alerts, url=settings.prometheus.url)
            return JSONResponse({"alerts": [prometheus.flatten_alert(a) for a in alerts]})
        except Exception as exc:
            # #652: PrometheusAPIError's str() embeds the upstream body.
            logger.error("monitoring alerts: Prometheus request failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"error": "Failed to fetch alerts"}, status_code=500)

    @app.get("/api/monitoring/targets")
    async def api_monitoring_targets(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.prometheus.configured:
            return JSONResponse({"targets": []})
        try:
            targets = await run_in_threadpool(prometheus.list_targets, url=settings.prometheus.url)
            return JSONResponse({"targets": [prometheus.flatten_target(t) for t in targets]})
        except Exception as exc:
            # #652: PrometheusAPIError's str() embeds the upstream body.
            logger.error("monitoring targets: Prometheus request failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"error": "Failed to fetch targets"}, status_code=500)

    @app.get("/api/monitoring/metrics")
    async def api_monitoring_metrics(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.prometheus.configured:
            return JSONResponse({
                "cpu_percent": 0,
                "memory_percent": 0,
                "pod_restarts_24h": 0,
                "pvc_usage_percent": 0,
            })
        try:
            cpu_result = await run_in_threadpool(
                prometheus.query,
                url=settings.prometheus.url,
                expr='100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)',
            )
            cpu = float(cpu_result[0]["value"][1]) if cpu_result else 0

            mem_result = await run_in_threadpool(
                prometheus.query,
                url=settings.prometheus.url,
                expr="100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
            )
            mem = float(mem_result[0]["value"][1]) if mem_result else 0

            restarts_result = await run_in_threadpool(
                prometheus.query,
                url=settings.prometheus.url,
                expr="sum(increase(kube_pod_container_status_restarts_total[24h]))",
            )
            restarts = int(float(restarts_result[0]["value"][1])) if restarts_result else 0

            pvc_result = await run_in_threadpool(
                prometheus.query,
                url=settings.prometheus.url,
                expr="sum(kubelet_volume_stats_used_bytes) / sum(kubelet_volume_stats_capacity_bytes) * 100",
            )
            pvc = float(pvc_result[0]["value"][1]) if pvc_result else 0

            return JSONResponse({
                "cpu_percent": round(cpu, 1),
                "memory_percent": round(mem, 1),
                "pod_restarts_24h": restarts,
                "pvc_usage_percent": round(pvc, 1),
            })
        except Exception as exc:
            # #652: PrometheusAPIError's str() embeds the upstream body.
            logger.error("monitoring metrics: Prometheus request failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"error": "Failed to fetch metrics"}, status_code=500)

    # ------------------------------------------------------------------
    # Facility (physical infrastructure) endpoints
    #
    # S1 (#285): fail-soft, mirroring /api/workspace/health's contract —
    # every DATA outcome is a 200 with an explicit `reason` (an
    # unauthenticated request is still a 401, immediately below). These two
    # previously 500'd on any NetBox error; a facility page breaking on a
    # transient NetBox hiccup is not more informative than a designed
    # "NetBox is unreachable" state (Constitution Arts. 1+8).
    # ------------------------------------------------------------------
    @app.get("/api/facility/summary")
    async def api_facility_summary(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.netbox.configured:
            return JSONResponse(
                {"reason": "netbox-not-configured", "site_count": 0, "device_count": 0, "sites": []}
            )
        try:
            sites = await run_in_threadpool(
                netbox.list_sites,
                api_url=settings.netbox.api_url,
                api_token=settings.netbox.api_token,
                ssl_verify=settings.netbox.ssl_verify,
            )
            devices = await run_in_threadpool(
                netbox.list_devices,
                api_url=settings.netbox.api_url,
                api_token=settings.netbox.api_token,
                ssl_verify=settings.netbox.ssl_verify,
            )
            # GATE-S1 P2a: row SHAPING lives inside the guard too. A read
            # that succeeds can still hand back a row whose `site` is null
            # or whose shape we did not predict, and reaching into it out
            # here produced exactly the 500 this endpoint was converted to
            # stop emitting. Unreachable and unparseable are both honest
            # reasons; neither is a stack trace.
            # A single unparseable row degrades ITSELF, not the page. But
            # skipping silently would make the payload claim completeness it
            # doesn't have (Art. 1), so dropping any row SETS a reason the UI
            # can show alongside the rows that did parse.
            kept_sites = [x for x in sites if isinstance(x, dict)]
            kept_devices = [x for x in devices if isinstance(x, dict)]
            skipped = (len(sites) - len(kept_sites)) + (len(devices) - len(kept_devices))
            partial_reason = "netbox-rows-unparseable" if skipped else ""
            sites, devices = kept_sites, kept_devices

            device_count_by_site: dict[str, int] = {}
            for d in devices:
                site = d.get("site")
                site_name = site.get("name", "unknown") if isinstance(site, dict) else "unknown"
                device_count_by_site[site_name] = device_count_by_site.get(site_name, 0) + 1

            sites_list = [
                {
                    "name": s.get("name"),
                    "slug": s.get("slug"),
                    "device_count": device_count_by_site.get(s.get("name"), 0),
                }
                for s in sites
            ]
        except Exception as exc:
            # umbrella dmf-cms#108 fix-round 4: exc may be NetboxAPIError,
            # whose str() embeds NetBox's own raw response body.
            logger.warning("facility summary: NetBox read failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse(
                {"reason": "netbox-unreachable", "site_count": 0, "device_count": 0, "sites": []}
            )

        return JSONResponse({
            "reason": partial_reason,
            "site_count": len(sites),
            "device_count": len(devices),
            "sites": sites_list,
        })

    @app.get("/api/facility/devices")
    async def api_facility_devices(request: Request):
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.netbox.configured:
            return JSONResponse({"reason": "netbox-not-configured", "devices": []})
        try:
            devices_data = await run_in_threadpool(
                netbox.list_devices,
                api_url=settings.netbox.api_url,
                api_token=settings.netbox.api_token,
                ssl_verify=settings.netbox.ssl_verify,
            )
            # GATE-S1 P2a: shaping inside the guard. `site`, `device_type`
            # and `role` are all nullable in NetBox, and `.get("name")` on a
            # None was the reproduced 500 — a valid read with one null field
            # took the whole endpoint down.
            def _named(value):
                return value.get("name") if isinstance(value, dict) else value

            devices = [
                {
                    "id": d.get("id"),
                    "name": d.get("name"),
                    "type": (
                        d.get("device_type", {}).get("model")
                        if isinstance(d.get("device_type"), dict)
                        else d.get("device_type")
                    ),
                    "site": _named(d.get("site")),
                    "status": (
                        d.get("status", {}).get("value")
                        if isinstance(d.get("status"), dict)
                        else d.get("status")
                    ),
                    "ip": (
                        d.get("primary_ip", {}).get("address")
                        if isinstance(d.get("primary_ip"), dict)
                        else None
                    ),
                    "role": _named(d.get("role")),
                }
                for d in devices_data
                if isinstance(d, dict)
            ]
            skipped_devices = sum(1 for d in devices_data if not isinstance(d, dict))
            devices_reason = "netbox-rows-unparseable" if skipped_devices else ""
        except Exception as exc:
            # umbrella dmf-cms#108 fix-round 4: exc may be NetboxAPIError,
            # whose str() embeds NetBox's own raw response body.
            logger.warning("facility devices: NetBox read failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"reason": "netbox-unreachable", "devices": []})

        return JSONResponse({"reason": devices_reason, "devices": devices})

    @app.get("/api/facility/{site}/detail")
    async def api_facility_detail(request: Request, site: str):
        """Facility Detail page (S1, #285): node identity/arch,
        platform services with as-deployed versions + real ingress
        URLs, storage, and scheduler-truth capacity — see facility.py's
        module docstring for the full fact -> source-series map.

        Single-facility model (mirrors ``_resolve_topology_seam``): `site`
        identifies the route, not a query filter — there is exactly one
        NetBox site this console ever resolves to, so a stale/mismatched
        slug in the URL still renders that one facility's live data rather
        than a hard 404. Every DATA outcome is a 200 carrying its own
        `reason` (facility.py's fail-soft contract); an unauthenticated
        request is still a 401.
        """
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        payload = await run_in_threadpool(
            facility.build_detail_payload,
            prometheus_configured=settings.prometheus.configured,
            prometheus_url=settings.prometheus.url,
            netbox_configured=settings.netbox.configured,
            netbox_api_url=settings.netbox.api_url,
            netbox_api_token=settings.netbox.api_token,
            netbox_ssl_verify=settings.netbox.ssl_verify,
            apps=[
                facility.PlatformServiceSpec(
                    key=a.key,
                    display_name=a.display_name,
                    namespace=a.cluster_namespace,
                    image_repositories=a.cluster_image_repositories,
                )
                for a in contract.apps
            ],
        )
        payload["requested_site"] = site
        return JSONResponse(payload)

    # ------------------------------------------------------------------
    # Changes (audit trail) endpoints
    # ------------------------------------------------------------------
    @app.get("/api/changes/jobs")
    async def api_changes_jobs(request: Request):
        """Recent facility-automation runs, fail-soft (dmfdeploy/dmfdeploy#285).

        Mirrors the ``/api/workspace/health`` contract: every outcome is a
        200 with an explicit ``reason`` token, never a raw 500 (Constitution
        Arts. 1+8 — degraded states are designed content, not errors). The
        widget used to collapse *every* failure into "temporarily
        unavailable. Retrying automatically.", which read as a console bug
        on an env where AWX is simply scaled to zero on purpose.

        Reason tokens, all rendered by ``lib/changesState.ts``:
          ``""``                — AWX answered; ``jobs`` is authoritative
                                  (an empty list here genuinely means no
                                  matching runs).
          ``awx-unconfigured``  — no AWX wired into this env.
          ``awx-not-running``   — the API refused the connection while
                                  autoscale is enabled. Deliberately NOT
                                  called "asleep": see
                                  ``awx.is_connection_refused`` — we cannot
                                  discriminate asleep from stopped without
                                  reading ``spec.replicas``, which is AWX-layer
                                  state the console does not own.
          ``awx-unreachable``   — any other failure (DNS, TLS, timeout, 5xx,
                                  auth). Honest error state; the client keeps
                                  its retry cadence.
        """
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.awx.configured:
            return JSONResponse({"jobs": [], "reason": "awx-unconfigured"})
        try:
            jobs_data = await run_in_threadpool(
                list_recent_jobs,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                ssl_verify=settings.awx.ssl_verify,
            )

            # This is an ALL-ROLES default surface (Activity → History and the
            # Workspace "Recent changes" widget), so the catalog-launcher
            # allow-list is applied UNCONDITIONALLY — there is no ?all here. A
            # historical run of an internal/spike template must not render at
            # default, humanised or raw (Art. 3).
            allowed = _catalog_launcher_jt_names()
            jobs = [
                {
                    "id": j.get("id"),
                    "name": j.get("name", ""),
                    "status": j.get("status", ""),
                    "started": j.get("started"),
                    "finished": j.get("finished"),
                    "elapsed": j.get("elapsed", 0.0),
                    "failed": j.get("failed", False),
                }
                for j in jobs_data
                if j.get("name", "") in allowed
            ]

            return JSONResponse({"jobs": jobs, "reason": ""})
        except Exception as exc:
            # Autoscale enabled + refused connection is the scale-to-zero
            # signature. Anything else is an honest unreachable.
            refused = settings.awx_autoscale.enabled and is_connection_refused(exc)
            reason = "awx-not-running" if refused else "awx-unreachable"
            # umbrella dmf-cms#108 fix-round 4: exc may be AWXAPIError,
            # whose str() embeds AWX's own raw response body. reason is an
            # internal literal ("awx-not-running"/"awx-unreachable").
            logger.warning(
                "recent changes: AWX job fetch failed (%s): %s", reason, _sanitize_audit_field(str(exc)),
            )
            return JSONResponse({"jobs": [], "reason": reason})

    async def _forgejo_search(label: str):
        """Run the repository search. Returns ``(search, None)`` or ``(None, reason)``.

        Only a search that got no HTTP reply is "unreachable". Any other
        failure, including an error we cannot classify, is a failed read: the
        console cannot prove whether a reply arrived.
        """
        try:
            search = await run_in_threadpool(
                forgejo.list_repos,
                api_url=settings.forgejo.api_url,
                api_token=settings.forgejo.api_token,
            )
        except forgejo.ForgejoNoAnswer as exc:
            # exc and any Forgejo response body are upstream content.
            logger.warning("recent changes: Forgejo %s fetch failed: %s", label, _sanitize_audit_field(str(exc)))
            return None, changes_forgejo.REASON_UNREACHABLE
        except Exception as exc:
            logger.warning("recent changes: Forgejo %s fetch failed: %s", label, _sanitize_audit_field(str(exc)))
            return None, changes_forgejo.REASON_READ_FAILED
        return search, None

    def _log_repo_failure(label: str, full_name: str, exc: Exception) -> None:
        # full_name is Forgejo response content (whoever can create a repo in
        # the configured Forgejo org/user names it, and dmf-cms doesn't
        # constrain that character set), and exc may be a ForgejoAPIError,
        # whose str() embeds Forgejo's own raw response body.
        logger.warning(
            "recent changes: Forgejo %s fetch failed for %s: %s",
            label, _sanitize_audit_field(full_name), _sanitize_audit_field(str(exc)),
        )

    @app.get("/api/changes/commits")
    async def api_changes_commits(request: Request):
        """Recent commits, fail-soft (same contract as /api/changes/jobs).

        Every outcome is a 200 carrying an explicit ``reason`` token, rendered
        by ``lib/changesState.ts``'s ``classifyForgejo``, never a raw
        exception string. ``""`` means every repository asked was read.

        The repository search decides the first rung: no HTTP reply is
        ``forgejo-unreachable``; any other failure of the search is
        ``forgejo-read-failed``. After a good search, a repository whose own
        call fails counts as failed: ``forgejo-partial`` when another was read,
        ``forgejo-read-failed`` when none was. That a repository's call got no
        answer does not make source control unreachable, since the search just
        answered.

        A repository is added to the rows, and to the count of repositories
        read, only after its whole reply converted. Repositories beyond the cap
        of five are reported in ``skipped_repos``. ``repos_maybe_incomplete``
        says the search itself may have left repositories out.
        """
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        defaults = changes_forgejo.READ_FIELD_DEFAULTS
        if not settings.forgejo.configured:
            return JSONResponse({"repos": [], "reason": "forgejo-unconfigured", **defaults})
        search, search_reason = await _forgejo_search("commits")
        if search is None:
            return JSONResponse({"repos": [], "reason": search_reason, **defaults})
        try:
            repos = search.repos
            asked = repos[: changes_forgejo.REPO_CAP]
            repos_commits = []
            failed_repos = 0
            for repo in asked:
                full_name = repo.get("full_name", "")
                parts = full_name.split("/")
                owner = parts[0] if parts else ""
                repo_name = repo.get("name", "")

                try:
                    commits = await run_in_threadpool(
                        forgejo.list_commits,
                        api_url=settings.forgejo.api_url,
                        api_token=settings.forgejo.api_token,
                        owner=owner,
                        repo=repo_name,
                        limit=10,
                    )
                    entry = {
                        "name": full_name,
                        "commits": [
                            {
                                "sha_short": c.get("sha", "")[:7],
                                "message": c.get("commit", {}).get("message", ""),
                                "author": c.get("commit", {}).get("author", {}).get("name", ""),
                                "date": c.get("commit", {}).get("author", {}).get("date", ""),
                                "url": c.get("html_url", ""),
                            }
                            for c in commits
                        ],
                    }
                except Exception as exc:
                    failed_repos += 1
                    _log_repo_failure("commits", full_name, exc)
                    continue
                repos_commits.append(entry)

            return JSONResponse({
                "repos": repos_commits,
                "reason": changes_forgejo.read_state(failed=failed_repos, read=len(repos_commits)),
                "skipped_repos": max(len(repos) - changes_forgejo.REPO_CAP, 0),
                "repos_maybe_incomplete": changes_forgejo.repos_maybe_incomplete(search),
            })
        except Exception as exc:
            # exc may be an upstream-derived string.
            logger.warning("recent changes: Forgejo commits fetch failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"repos": [], "reason": changes_forgejo.REASON_READ_FAILED, **defaults})

    @app.get("/api/changes/pulls")
    async def api_changes_pulls(request: Request):
        """Recent pull requests, fail-soft. See api_changes_commits for the
        reason ladder and the ``skipped_repos`` and ``repos_maybe_incomplete``
        fields; this route adds ``disabled_repos``.

        Repos with pull requests turned off (mirror repos ship this way)
        answer 404 on their pulls endpoint, which would read as a failure.
        Forgejo reports the setting in the repo object, so those repos are left
        out before the five-repo cap and are never asked. They count as read
        because the search reply shows Forgejo answered, so another repo's
        failure makes ``forgejo-partial``, not ``forgejo-read-failed``. That
        count is not evidence that those repos have no pull requests, so
        ``disabled_repos`` reports them separately, independent of ``reason``.
        A repo object without the field, or with a null field, is asked as
        before.
        """
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        defaults = {"disabled_repos": 0, **changes_forgejo.READ_FIELD_DEFAULTS}
        if not settings.forgejo.configured:
            return JSONResponse({"pulls": [], "reason": "forgejo-unconfigured", **defaults})
        search, search_reason = await _forgejo_search("pulls")
        if search is None:
            return JSONResponse({"pulls": [], "reason": search_reason, **defaults})
        try:
            repos = search.repos
            pull_repos = [r for r in repos if r.get("has_pull_requests") is not False]
            disabled_repos = len(repos) - len(pull_repos)
            asked = pull_repos[: changes_forgejo.REPO_CAP]

            all_pulls = []
            failed_repos = 0
            read_repos = 0
            for repo in asked:
                full_name = repo.get("full_name", "")
                parts = full_name.split("/")
                owner = parts[0] if parts else ""
                repo_name = repo.get("name", "")

                try:
                    pulls = await run_in_threadpool(
                        forgejo.list_pulls,
                        api_url=settings.forgejo.api_url,
                        api_token=settings.forgejo.api_token,
                        owner=owner,
                        repo=repo_name,
                        state="all",
                    )
                    converted = [
                        {
                            "repo": full_name,
                            "number": pr.get("number"),
                            "title": pr.get("title", ""),
                            "state": pr.get("state", ""),
                            "author": pr.get("user", {}).get("login", ""),
                            "created": pr.get("created_at", ""),
                            "url": pr.get("html_url", ""),
                        }
                        for pr in pulls
                    ]
                except Exception as exc:
                    failed_repos += 1
                    _log_repo_failure("pulls", full_name, exc)
                    continue
                read_repos += 1
                all_pulls.extend(converted)

            if not asked:
                # Nothing was asked. When every listed repo is turned off, that
                # is not reported as an empty-but-read list.
                reason = changes_forgejo.REASON_PULLS_DISABLED if repos and not pull_repos else ""
            else:
                reason = changes_forgejo.read_state(
                    failed=failed_repos, read=read_repos, other_read=disabled_repos,
                )
            return JSONResponse({
                "pulls": all_pulls,
                "reason": reason,
                "disabled_repos": disabled_repos,
                "skipped_repos": max(len(pull_repos) - changes_forgejo.REPO_CAP, 0),
                "repos_maybe_incomplete": changes_forgejo.repos_maybe_incomplete(search),
            })
        except Exception as exc:
            logger.warning("recent changes: Forgejo pulls fetch failed: %s", _sanitize_audit_field(str(exc)))
            return JSONResponse({"pulls": [], "reason": changes_forgejo.REASON_READ_FAILED, **defaults})

    @app.get("/api/audit/events")
    async def api_audit_events(request: Request):
        """Durable Activity History lane (dmfdeploy/dmfdeploy#496 plan).

        Session-authenticated only — the gate here is PER RECORD CLASS, not
        one gate for the endpoint (plan §4.3): a plain viewer must be able
        to call this and get back exactly their own permitted subset (their
        switch-source rows, if they're in media-engineers; nothing
        otherwise) — the row-level gate in ``audit_events.py`` is what does
        the real work. Fail-soft, same reason-token contract as
        ``/api/changes/jobs``: a Loki outage is a distinct ``reason`` from a
        real, empty history (plan AC 7), never a raw 500 (Constitution
        Arts. 1+8). The backend builds its own bounded Loki selector/range/
        limit here — nothing from the request reaches the query (plan AC 6).
        """
        user = effective_user(request.session)
        if user is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        # gate round 1 (codex P2): the SAME bound the watcher itself gives
        # up at (_watch_job_operation's own TTL check) — read off the live
        # store, never a second hardcoded copy of the same number. No
        # watcher can still be attached to a row older than this,
        # regardless of why its own terminal write never arrived (process
        # restart, crash, or cancellation alike — see _age_stale_in_flight's
        # own docstring). gate round 2 (codex F2): resolved BEFORE the
        # try/except below, via its own dedicated helper — see
        # _resolve_in_flight_age_bound's own docstring for why a missing
        # app.state.operations must never fall into that handler.
        max_in_flight_age_seconds = _resolve_in_flight_age_bound(request)
        try:
            payload = await run_in_threadpool(
                audit_events.list_audit_events,
                loki_url=settings.loki.url,
                loki_configured=settings.loki.configured,
                role=user.role,
                groups=user.groups,
                max_in_flight_age_seconds=max_in_flight_age_seconds,
                process_started_ns=getattr(request.app.state, "started_ns", None),
            )
        except Exception as exc:
            # A bug here must not turn an audit surface into a 500 (Art. 1)
            # — fail into the same "could not ask" shape a real Loki outage
            # produces, never a raw traceback.
            logger.warning("audit events: read failed: %s", _sanitize_audit_field(str(exc)))
            payload = {
                "reason": "loki-unreachable",
                "window": {"known": False, "seconds": None, "reason": "unavailable"},
                "capped": False,
                "excluded": list(audit_events.EXCLUDED_DISCLOSURE),
                "events": [],
            }
        return JSONResponse(payload)

    # ------------------------------------------------------------------
    # Catalog endpoints — YAML catalog + NetBox tag join + AWX drive
    # ------------------------------------------------------------------
    def _catalog_index() -> dict[str, CatalogEntry]:
        """Return {key: CatalogEntry} for all loaded entries."""
        entries = load_catalog_entries()
        return {e.key: e for e in entries}

    def _catalog_launcher_jt_names() -> set[str]:
        """The AWX job-template names the catalog actually declares as
        launchers — its ``configure`` and ``finalise`` stages
        (``awx_job_template``). Derived from catalog DATA, not a hardcoded
        naming regex: the exposed workflow list is then exactly the facility's
        catalog launchers, so internal/spike templates (e.g.
        ``eso-openbao-health-check``) never render on a default surface
        (Constitution Art. 3). Empty when no catalog is loaded → the default
        list is empty (fail-closed: better to show nothing than raw internals;
        admins can still see the full inventory via ?all=true)."""
        names: set[str] = set()
        for entry in load_catalog_entries():
            for stage in (entry.configure, entry.finalise):
                jt = (stage or {}).get("awx_job_template")
                if jt:
                    names.add(str(jt))
        return names

    def _catalog_jt_lifecycle_map() -> tuple[dict[str, tuple[str, str, str | None]], frozenset[str]]:
        """Map a catalog lifecycle AWX job-template name to the entry it drives.

        jt_name -> (catalog_key, action, opposite_jt_name): a configure JT
        maps to ("deploy", opposite=finalise JT); a finalise JT maps to
        ("teardown", opposite=configure JT).

        Used so a catalog lifecycle JT launched via the generic
        /api/workflows/{name}/launch endpoint (the default surface the
        Activity JobsLane and the /api/workflows list use) resolves to the
        SAME per-entry lifecycle lock as /api/catalog/{key}/deploy|teardown —
        otherwise that path bypasses the #24 exclusion entirely (codex
        GATE-24 P1). Non-catalog JTs are simply absent from this map.

        Fail-closed (codex GATE-24R2 finding 1): a JT name is ambiguous when
        it maps to more than one (catalog_key, action) candidate — either two
        entries share it, or a single entry reuses it for both configure and
        finalise. Locking against just one candidate in that case would pick
        the WRONG lock namespace and make the C5 audit record misattribute
        the action. Ambiguous names are excluded from the returned map and
        reported separately, so the caller can refuse the launch instead of
        silently guessing.

        Returns (jt_map, ambiguous_jt_names).
        """
        candidates: dict[str, list[tuple[str, str, str | None]]] = {}
        for entry in load_catalog_entries():
            configure_jt = (entry.configure or {}).get("awx_job_template")
            finalise_jt = (entry.finalise or {}).get("awx_job_template")
            if configure_jt:
                candidates.setdefault(str(configure_jt), []).append(
                    (entry.key, "deploy", finalise_jt)
                )
            if finalise_jt:
                candidates.setdefault(str(finalise_jt), []).append(
                    (entry.key, "teardown", configure_jt)
                )

        jt_map: dict[str, tuple[str, str, str | None]] = {}
        ambiguous: set[str] = set()
        for jt_name, mappings in candidates.items():
            if len(mappings) > 1:
                ambiguous.add(jt_name)
            else:
                jt_map[jt_name] = mappings[0]
        return jt_map, frozenset(ambiguous)

    def _entry_to_dict(entry: CatalogEntry, lifecycle_status: str = "unknown") -> dict:
        """Convert a CatalogEntry + NetBox lifecycle status into a JSON-serialisable dict."""
        ebu = entry.ebu or {}
        provision = entry.provision or {}
        configure = entry.configure or {}
        finalise = entry.finalise or {}
        ingress = entry.ingress or {}
        ingress_host = ingress.get("host")
        # Suppress the link for the public example-domain placeholder so we never
        # render a dead "Open" link. A real env carries a real host (future:
        # stamped from the NetBox runtime endpoint, dmfdeploy/dmfdeploy#108) and
        # the link lights up then.
        ingress_url = (
            f"https://{ingress_host}"
            if ingress_host and not ingress_host.endswith(".example.com")
            else None
        )
        # umbrella #285 S3: the Plan stage's capacity comparison needs each
        # entry's declared demand alongside everything else this payload
        # already carries. Reuse capacity.py's own fail-closed reader
        # (read_entry_demand) rather than re-parsing provision.resources.requests
        # here — one parser, one grammar, one place a catalog author's malformed
        # quantity gets caught, instead of two that could quietly drift apart.
        # `demand` is None for both "no resources block declared" and
        # "declared but unparseable" (read_entry_demand's own two refusal
        # reasons collapse to one signal here) — the console must never guess
        # a demand the catalog didn't actually declare, so this never coerces
        # a refusal into a fabricated 0. Never raises: read_entry_demand is
        # itself fail-closed end to end, so a malformed catalog entry degrades
        # this one field to null, never the whole /api/catalog response.
        demand, _demand_refusal_reason = capacity.read_entry_demand(provision)
        if demand is not None and entry.topology_ref:
            # dmfdeploy/dmfdeploy#350: a topology-backed entry's real demand
            # is its own (viewer) profile plus N copies of the topology's
            # shared source_profile, the same aggregate the capacity gate
            # computes. Reporting the viewer alone would understate it. If
            # the topology or its source_profile cannot be read, report null
            # rather than that understatement.
            topology_params, topology_err = load_topology_instance(CATALOG_DIR, entry.topology_ref)
            source_demand, _source_reason = (
                (None, None) if topology_err is not None
                else capacity.read_topology_source_profile_demand(topology_params)
            )
            if source_demand is None:
                demand = None
            else:
                multiplier = capacity.topology_source_count(topology_params)
                demand = (
                    demand[0] + source_demand[0] * multiplier,
                    demand[1] + source_demand[1] * multiplier,
                )
        provision_demand = {"cpu_m": demand[0], "mem_b": demand[1]} if demand else None
        return {
            "key": entry.key,
            "display_name": entry.display_name,
            "summary": entry.summary,
            "ebu_layer": ebu.get("layer"),
            "ebu_vertical": ebu.get("vertical"),
            "ebu_media_function_type": ebu.get("media_function_type"),
            "ebu_lifecycle_owner": ebu.get("lifecycle_owner"),
            "lifecycle": lifecycle_status,
            "provision_image": provision.get("image", {}).get("repository") if provision.get("image") else None,
            # provision.netbox_service may be a single mapping or, since the
            # #201 topology work, an N+1 list (viewer + per-source services).
            # Normalize through the same parser every other consumer uses and
            # surface the entry's primary (first) service name.
            "provision_netbox_service": (_catalog_service_names(entry) or [None])[0],
            "configure_awx_job_template": configure.get("awx_job_template"),
            "finalise_awx_job_template": finalise.get("awx_job_template"),
            "dependencies": entry.dependencies or [],
            # Link-out to the function's own console when it declares a real host.
            "ingress_url": ingress_url,
            "provision_demand": provision_demand,
            # umbrella #401: the referenced topology instance's shared
            # source display noun (dmf-media catalog/topology-params.j1.yaml
            # source_noun) — null for every entry without a topology_ref,
            # and null when the instance has no noun of its own. Read once
            # at catalog-load time (CatalogEntry.topology_source_noun);
            # never re-derived here.
            "topology_source_noun": entry.topology_source_noun,
        }

    @app.get("/api/catalog")
    async def api_catalog_list(request: Request):
        """Return catalog entries joined with NetBox lifecycle status."""
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        index = _catalog_index()
        out = []
        for entry in index.values():
            status = "unknown"
            if settings.netbox.configured and entry.provision:
                status = await run_in_threadpool(
                    get_lifecycle_status,
                    entry,
                    settings.netbox.api_url,
                    settings.netbox.api_token,
                    ssl_verify=settings.netbox.ssl_verify,
                )
            out.append(_entry_to_dict(entry, status))
        return JSONResponse({"entries": out})

    @app.post("/api/catalog/{key}/deploy")
    async def api_catalog_deploy(request: Request, key: str):  # noqa: C901, PLR0912, PLR0915
        """Launch the AWX job template for this catalog entry (Provision/Configure).

        Operator+ gated with the C5 quartet (reason mandatory, request_id echoed
        + audited on every path once past the role and reason checks): a viewer
        can no longer deploy by curl. dmfdeploy/dmfdeploy#552: "on every path"
        overclaimed — a role or missing-reason rejection returns before
        request_id is even minted, so it writes no audit line at all.
        """
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        # C5: reason + request_id before any early return (config 503s included).
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex
        # #239: optional workload slug, validated before any AWX/config check —
        # same "validate all input up front" posture as the C5 reason gate.
        workload, werr = await _extract_workload(request, request_id)
        if werr is not None:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="invalid-workload")
            return werr
        blocked = await _inventory_write_refusal(request, user, request_id)
        if blocked is not None:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="inventory-unconfirmed")
            return blocked
        if not settings.awx.configured:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="awx-not-configured")
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)
        index = _catalog_index()
        entry = index.get(key)
        if entry is None:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="entry-not-found")
            return JSONResponse({"error": f"catalog entry '{key}' not found", "request_id": request_id}, status_code=404)
        jt_name = (entry.configure or {}).get("awx_job_template")
        if not jt_name:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="no-job-template")
            return JSONResponse({"error": f"entry '{key}' has no configure.awx_job_template", "request_id": request_id}, status_code=500)
        # #24: the opposite lifecycle stage's job template, for the cross-JT
        # running-job guard below (may be None if the entry has no finalise).
        opposite_jt_name = (entry.finalise or {}).get("awx_job_template")

        # #202 WP1 R2-7: the L3 capacity preflight gate runs AFTER the
        # dedupe/reattach checks in each flow below, not here — a reattach
        # to an already-in-flight operation or an already-active AWX job
        # must never re-run (or re-audit) a preflight; it was already run
        # (or the check is moot) for the original launch. See the gate call
        # inside each flow.

        # Async operation flow (when autoscale enabled)
        if settings.awx_autoscale.enabled:
            if not settings.awx_autoscale.configured:
                _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="autoscale-misconfigured")
                return JSONResponse({"error": "AWX autoscale enabled but misconfigured", "request_id": request_id}, status_code=503)

            ops_store = request.app.state.operations

            # Atomic dedupe + cross-action exclusion (#24): a teardown already
            # in flight for this catalog entry blocks a new deploy (and vice
            # versa) — deploy/teardown are different actions so get_or_create's
            # (action, target) dedupe alone would let both proceed.
            # #239 caveat: this keys on (action, target) only, not workload — a
            # second deploy for the same key with a DIFFERENT workload while one
            # is already in-flight reattaches to the first op (and its original
            # workload), not a new one. Acceptable for v1; revisit if workload
            # becomes a first-class dedupe axis.
            op, created, conflict = ops_store.get_or_create_exclusive(
                action="deploy", target=key, conflicts=("teardown",),
                request_id=request_id, initiator=user.subject,
            )

            if conflict is not None:
                _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="conflict-active-operation")
                return JSONResponse(
                    {
                        "error": "conflicting lifecycle operation in progress",
                        "conflicting_operation": conflict.to_dict(),
                        "request_id": request_id,
                    },
                    status_code=409,
                )

            if not created:
                # Existing operation found - return it without spawning new task
                # v1 behavior: browser refresh loses live spinner but re-clicking
                # safely reattaches via get_or_create (no double launch). No
                # preflight here (#202 R2-7): the original create already ran it.
                # gate round 5 (lkirc): THIS request's own request_id is a
                # fresh id minted above, never the run's own identity —
                # op.request_id is the ORIGINAL dispatch's id (set once at
                # creation, never overwritten on reattach — Operation's own
                # docstring) and is what the watcher's own terminal record
                # links back to. Without linking this row to it too, a
                # reattach could never receive that run's terminal outcome
                # — see audit_events.py's own run-id resolution.
                _audit_awx_write(
                    request, user, action="deploy", target=key, request_id=request_id, reason=reason,
                    outcome="reattached", linked_request_id=op.request_id,
                )
                return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=200)

            # #202 WP2 §4.5 P2-2: advisory facility check — after the
            # per-entry guards above (a reattach must never be facility-
            # gated), before the L3 preflight. Console-local only, no
            # network IO. A refusal here must also un-wedge the just-created
            # op, same reasoning as the preflight refusal below. codex R3-1:
            # get_or_create_exclusive above already atomically resolved
            # reattach-vs-conflict-vs-create — there's no race-free way to
            # peek that without duplicating its lock-held scan, so this flow
            # keeps create-then-check order (self-skip via
            # current_operation_id, since R3-1 removed the blanket
            # same-target skip that used to cover this for free).
            blocking = _facility_busy_check(
                ops_store, current_target=key, current_action="deploy", current_operation_id=op.operation_id,
            )
            if blocking is not None:
                ops_store.update(op.operation_id, state=OperationState.ERROR, error="facility-busy")
                _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="facility-busy")
                return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)

            # #202 WP1 R2-7: preflight runs only for a freshly created op, right
            # before dispatch — the earliest point after which an AWX side
            # effect could follow. A refusal here must mark the just-created op
            # terminal (ERROR) before returning, or it wedges the (action,
            # target) exclusive lock and blocks every subsequent deploy attempt
            # for this catalog entry until TTL GC.
            l3_envelope, l3_err = await _l3_preflight(
                request, user, settings=settings, entry=entry, key=key,
                request_id=request_id, reason=reason,
            )
            if l3_err is not None:
                ops_store.update(op.operation_id, state=OperationState.ERROR, error="Capacity preflight refused")
                return l3_err

            # umbrella #201 WP3a: same posture as the L3 preflight above —
            # only for a freshly created op, right before dispatch. A
            # refusal here must also mark the just-created op terminal or
            # it wedges the exclusive lock.
            topology_params, topology_err = await _resolve_topology_seam(
                request, user, settings=settings, entry=entry, key=key,
                request_id=request_id, reason=reason,
            )
            if topology_err is not None:
                ops_store.update(op.operation_id, state=OperationState.ERROR, error="Topology resolution refused")
                return topology_err

            # Spawn background task with tracking
            task = asyncio.create_task(_run_deploy_operation(
                request.app, op.operation_id, key, jt_name, workload, opposite_jt_name, l3_envelope,
                topology_params,
            ))
            request.app.state.operation_tasks.add(task)
            task.add_done_callback(request.app.state.operation_tasks.discard)

            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="dispatched", workload=workload)
            return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=202)

        # Sync flow (autoscale disabled)
        try:
            template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=jt_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if template is None:
                _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="template-not-found")
                return JSONResponse({"error": f"AWX job template '{jt_name}' not found", "request_id": request_id}, status_code=404)
            # app.state.operations is only populated by the lifespan
            # startup — getattr-guard it (test-only bare-TestClient path;
            # production always runs the lifespan). Retrieved here (rather
            # than just before the facility check, as previously) since
            # codex R3-4 needs it for the already-active branch too.
            ops_store_for_check = getattr(request.app.state, "operations", None)
            # Idempotency guard: if a deploy job for this template is already
            # in-flight, return it instead of launching a duplicate (defends
            # against double-click / two tabs / slow render — the real guard,
            # backend-side). See find_active_job_for_template.
            active = await run_in_threadpool(
                find_active_job_for_template,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
            )
            if active is not None:
                # codex R3-4: bridge this already-in-flight job into the ops
                # store too (never facility-gated — see _track_sync_reattach
                # — this is retroactive observability, not a new dispatch).
                op_id = (
                    await _track_sync_reattach(
                        request.app, ops_store_for_check, request_id, user.subject,
                        action="deploy", target=key, job_id=active,
                    )
                    if ops_store_for_check is not None else None
                )
                # gate round 6 (lkirc): the SAME defect as the async
                # reattach sites (round 5), at the SYNC already-active path
                # — op.request_id is the tracked op's own stable identity
                # (whether it was already tracked, or _track_sync_reattach
                # just created the FIRST tracking record for it moments
                # ago — either way this is what the watcher's own terminal
                # record links back to). None when no ops-store tracking
                # exists at all (ops_store_for_check was None) — never
                # guess a link that doesn't exist.
                linked_op = ops_store_for_check.get(op_id) if op_id is not None else None
                _audit_awx_write(
                    request, user, action="deploy", target=key, request_id=request_id, reason=reason,
                    outcome="already-active",
                    linked_request_id=linked_op.request_id if linked_op is not None else None,
                )
                body = {"job_id": active, "status": "already-active", "request_id": request_id}
                if op_id is not None:
                    body["operation_id"] = op_id
                return JSONResponse(body)
            # Cross-JT guard (#24): the sync flow has no store to lock across
            # actions, so check whether the OPPOSITE stage's job template has
            # an in-flight job before launching this one. Residual
            # check-to-launch TOCTOU window; the AWX-layer concurrency cap
            # (umbrella #254) is the backstop, not closed here.
            if opposite_jt_name:
                opposite_template = await run_in_threadpool(
                    lookup_job_template_by_name,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    name=opposite_jt_name,
                    ssl_verify=settings.awx.ssl_verify,
                )
                if opposite_template is not None:
                    opposite_active = await run_in_threadpool(
                        find_active_job_for_template,
                        api_url=settings.awx.api_url,
                        api_token=settings.awx.api_token,
                        job_template_id=opposite_template["id"],
                        ssl_verify=settings.awx.ssl_verify,
                    )
                    if opposite_active is not None:
                        _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="conflict-active-job")
                        return JSONResponse(
                            {"error": "conflicting lifecycle operation in progress", "request_id": request_id},
                            status_code=409,
                        )
            # #202 WP2 §4.5 P2-2: advisory facility check, symmetric with the
            # async branch above — console-local only, no network IO.
            # codex R2-5: the sync flow now ALSO creates its own Operation
            # at launch (below), so this has real teeth in the shipped
            # default (autoscale-disabled) mode on its own, not just for
            # mixed sync/async deployments. ops_store_for_check was already
            # retrieved above (needed there too, for the already-active
            # branch, codex R3-4) — current_operation_id stays None here
            # since no op exists yet at this point in the sync flow.
            blocking = (
                _facility_busy_check(ops_store_for_check, current_target=key, current_action="deploy")
                if ops_store_for_check else None
            )
            if blocking is not None:
                _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="facility-busy")
                return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)
            # #202 WP1 R2-7: preflight runs here — after both idempotency
            # guards (already-active reattach, cross-JT conflict), immediately
            # before the actual AWX side effect. Neither guard above re-runs
            # or re-audits a preflight; only a genuinely new launch does.
            l3_envelope, l3_err = await _l3_preflight(
                request, user, settings=settings, entry=entry, key=key,
                request_id=request_id, reason=reason,
            )
            if l3_err is not None:
                return l3_err
            # umbrella #201 WP3a: same posture as the L3 preflight above —
            # immediately before the AWX side effect, after both idempotency
            # guards, so a refusal never re-runs on a reattach/cross-JT-conflict path.
            topology_params, topology_err = await _resolve_topology_seam(
                request, user, settings=settings, entry=entry, key=key,
                request_id=request_id, reason=reason,
            )
            if topology_err is not None:
                return topology_err
            job_id = await run_in_threadpool(
                launch_job,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
                extra_vars=_build_launch_extra_vars(workload, l3_envelope, topology_params),
            )
            # codex R2-5: the sync flow now ALSO tracks this launch as an
            # Operation and attaches the job watcher — so the advisory
            # facility check, auto-rollback trigger, and outcome surfacing
            # all have teeth in the shipped default (autoscale-disabled)
            # mode, not just when autoscale is on. getattr-guarded (see the
            # facility-check comment above): only skips when the app's
            # lifespan never ran, which is test-only. codex R3-4: the
            # response gains an ADDITIVE "operation_id" key when tracked
            # (never present when the guard skips, so existing callers that
            # don't expect it are unaffected).
            response_body = {"job_id": job_id, "status": "launched", "request_id": request_id}
            if ops_store_for_check is not None:
                sync_op = ops_store_for_check.create(
                    action="deploy", target=key, request_id=request_id, initiator=user.subject,
                )
                # codex R3-3: fresh dispatch — run_id is this op's own request_id.
                ops_store_for_check.update(
                    sync_op.operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=request_id,
                )
                _spawn_job_watcher(request.app, sync_op.operation_id, job_id, "deploy", key)
                response_body["operation_id"] = sync_op.operation_id
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome="launched", workload=workload)
            return JSONResponse(response_body)
        except AWXAPIError as exc:
            _audit_awx_write(request, user, action="deploy", target=key, request_id=request_id, reason=reason, outcome=f"awx-error:{exc.status}")
            return _upstream_error_response(exc, source="AWX", request_id=request_id)

    @app.post("/api/catalog/{key}/teardown")
    async def api_catalog_teardown(request: Request, key: str):  # noqa: C901, PLR0912, PLR0915
        """Launch the finalise (teardown) AWX job template for this catalog entry.

        Operator+ gated with the C5 quartet (reason mandatory, request_id echoed
        + audited on every path once past the role and reason checks): a viewer
        can no longer teardown by curl. dmfdeploy/dmfdeploy#552: same overclaim
        as deploy's docstring — a role or missing-reason rejection returns
        before request_id is minted and writes no audit line.
        """
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        # C5: reason + request_id before any early return (config 503s included).
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex
        blocked = await _inventory_write_refusal(request, user, request_id)
        if blocked is not None:
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="inventory-unconfirmed")
            return blocked
        if not settings.awx.configured:
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="awx-not-configured")
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)
        index = _catalog_index()
        entry = index.get(key)
        if entry is None:
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="entry-not-found")
            return JSONResponse({"error": f"catalog entry '{key}' not found", "request_id": request_id}, status_code=404)
        jt_name = (entry.finalise or {}).get("awx_job_template")
        if not jt_name:
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="no-job-template")
            return JSONResponse({"error": f"entry '{key}' has no finalise.awx_job_template", "request_id": request_id}, status_code=500)
        # #24: the opposite lifecycle stage's job template (configure), for
        # the cross-JT running-job guard below.
        opposite_jt_name = (entry.configure or {}).get("awx_job_template")

        # Async operation flow (when autoscale enabled)
        if settings.awx_autoscale.enabled:
            if not settings.awx_autoscale.configured:
                _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="autoscale-misconfigured")
                return JSONResponse({"error": "AWX autoscale enabled but misconfigured", "request_id": request_id}, status_code=503)

            ops_store = request.app.state.operations

            # Atomic dedupe + cross-action exclusion (#24): a deploy already
            # in flight for this catalog entry blocks a new teardown.
            op, created, conflict = ops_store.get_or_create_exclusive(
                action="teardown", target=key, conflicts=("deploy",),
                request_id=request_id, initiator=user.subject,
            )

            if conflict is not None:
                _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="conflict-active-operation")
                return JSONResponse(
                    {
                        "error": "conflicting lifecycle operation in progress",
                        "conflicting_operation": conflict.to_dict(),
                        "request_id": request_id,
                    },
                    status_code=409,
                )

            if not created:
                # Existing operation found - return it without spawning new task
                # v1 behavior: browser refresh loses live spinner but re-clicking
                # safely reattaches via get_or_create (no double launch)
                # gate round 5 (lkirc): same fix, same reasoning as the
                # deploy reattach site above — op.request_id is the run's
                # own stable identity, not this request's fresh one.
                _audit_awx_write(
                    request, user, action="teardown", target=key, request_id=request_id, reason=reason,
                    outcome="reattached", linked_request_id=op.request_id,
                )
                return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=200)

            # codex R2-6: advisory facility check, now wired into teardown
            # too — a DIRTY run (FAILED_ROLLBACK_REQUIRED/ROLLBACK_INCOMPLETE/
            # RUN_STATUS_UNKNOWN) elsewhere on the facility must block a new
            # teardown just like it blocks a new deploy/rollback. codex
            # R3-5 removed the old teardown-vs-teardown cross-target
            # exemption — plan §4.5 is one run at a time, full stop.
            # current_operation_id self-skips the just-created op (create-
            # then-check order, same reasoning as the async deploy branch).
            blocking = _facility_busy_check(
                ops_store, current_target=key, current_action="teardown", current_operation_id=op.operation_id,
            )
            if blocking is not None:
                ops_store.update(op.operation_id, state=OperationState.ERROR, error="facility-busy")
                _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="facility-busy")
                return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)

            # Spawn background task with tracking
            task = asyncio.create_task(_run_teardown_operation(
                request.app, op.operation_id, key, jt_name, opposite_jt_name
            ))
            request.app.state.operation_tasks.add(task)
            task.add_done_callback(request.app.state.operation_tasks.discard)

            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="dispatched")
            return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=202)

        # Sync flow (autoscale disabled)
        try:
            template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=jt_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if template is None:
                _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="template-not-found")
                return JSONResponse({"error": f"AWX job template '{jt_name}' not found", "request_id": request_id}, status_code=404)
            # app.state.operations — see the matching comment in the sync
            # deploy branch (retrieved here, before the already-active
            # check, since codex R3-4 needs it there too).
            ops_store_for_check = getattr(request.app.state, "operations", None)
            # Idempotency guard (symmetric with deploy): return an in-flight
            # teardown job for this template instead of launching a duplicate.
            active = await run_in_threadpool(
                find_active_job_for_template,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
            )
            if active is not None:
                # codex R3-4: bridge this already-in-flight job into the ops
                # store — see _track_sync_reattach.
                op_id = (
                    await _track_sync_reattach(
                        request.app, ops_store_for_check, request_id, user.subject,
                        action="teardown", target=key, job_id=active,
                    )
                    if ops_store_for_check is not None else None
                )
                # gate round 6 (lkirc): same fix as the deploy already-active
                # site above — see its own comment.
                linked_op = ops_store_for_check.get(op_id) if op_id is not None else None
                _audit_awx_write(
                    request, user, action="teardown", target=key, request_id=request_id, reason=reason,
                    outcome="already-active",
                    linked_request_id=linked_op.request_id if linked_op is not None else None,
                )
                body = {"job_id": active, "status": "already-active", "request_id": request_id}
                if op_id is not None:
                    body["operation_id"] = op_id
                return JSONResponse(body)
            # Cross-JT guard (#24, symmetric with deploy): the sync flow has
            # no store to lock across actions, so check whether the OPPOSITE
            # stage's job template has an in-flight job before launching this
            # one. Residual check-to-launch TOCTOU window; the AWX-layer
            # concurrency cap (umbrella #254) is the backstop, not closed here.
            if opposite_jt_name:
                opposite_template = await run_in_threadpool(
                    lookup_job_template_by_name,
                    api_url=settings.awx.api_url,
                    api_token=settings.awx.api_token,
                    name=opposite_jt_name,
                    ssl_verify=settings.awx.ssl_verify,
                )
                if opposite_template is not None:
                    opposite_active = await run_in_threadpool(
                        find_active_job_for_template,
                        api_url=settings.awx.api_url,
                        api_token=settings.awx.api_token,
                        job_template_id=opposite_template["id"],
                        ssl_verify=settings.awx.ssl_verify,
                    )
                    if opposite_active is not None:
                        _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="conflict-active-job")
                        return JSONResponse(
                            {"error": "conflicting lifecycle operation in progress", "request_id": request_id},
                            status_code=409,
                        )
            # codex R2-6: advisory facility check, symmetric with the async
            # branch above and with the deploy/rollback sync branches —
            # ops_store_for_check was already retrieved above (needed there
            # too, for the already-active branch, codex R3-4).
            blocking = (
                _facility_busy_check(ops_store_for_check, current_target=key, current_action="teardown")
                if ops_store_for_check else None
            )
            if blocking is not None:
                _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="facility-busy")
                return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)
            job_id = await run_in_threadpool(
                launch_job,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
            )
            # codex R2-5: track this launch as an Operation + watcher too —
            # see the matching comment in the sync deploy branch. codex
            # R3-4: response gains an additive "operation_id" key.
            response_body = {"job_id": job_id, "status": "launched", "request_id": request_id}
            if ops_store_for_check is not None:
                sync_op = ops_store_for_check.create(
                    action="teardown", target=key, request_id=request_id, initiator=user.subject,
                )
                ops_store_for_check.update(
                    sync_op.operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=request_id,
                )
                _spawn_job_watcher(request.app, sync_op.operation_id, job_id, "teardown", key)
                response_body["operation_id"] = sync_op.operation_id
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome="launched")
            return JSONResponse(response_body)
        except AWXAPIError as exc:
            _audit_awx_write(request, user, action="teardown", target=key, request_id=request_id, reason=reason, outcome=f"awx-error:{exc.status}")
            return _upstream_error_response(exc, source="AWX", request_id=request_id)

    @app.post("/api/runs/{run_id}/rollback")
    async def api_run_rollback(request: Request, run_id: str):  # noqa: C901, PLR0912, PLR0915
        """Launch the rollback command for a run whose deploy failed after
        starting (umbrella #202 WP2, plan §4.5/§4.6 — FAILED_ROLLBACK_REQUIRED).

        Operator+ gated with the C5 quartet, same posture as deploy/teardown.
        ``run_id`` is the failed deploy's own request_id (uuid4 hex).
        """
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex

        if not _RUN_ID_RE.fullmatch(run_id):
            _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="invalid-run-id")
            return JSONResponse({"error": "invalid-run-id", "request_id": request_id}, status_code=400)

        if not settings.awx.configured:
            _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="awx-not-configured")
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)

        # Async operation flow (when autoscale enabled)
        if settings.awx_autoscale.enabled:
            if not settings.awx_autoscale.configured:
                _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="autoscale-misconfigured")
                return JSONResponse({"error": "AWX autoscale enabled but misconfigured", "request_id": request_id}, status_code=503)

            ops_store = request.app.state.operations

            # codex R3-1: rollback's dedupe is a plain (non-exclusive)
            # get_or_create, so — unlike deploy/teardown's
            # get_or_create_exclusive — we CAN peek whether this dispatch
            # would reattach without needing atomicity with the create.
            # Preferred ordering (avoids the self-skip/un-wedge dance
            # entirely): if it WOULD reattach, skip the facility check
            # (a reattach must never be facility-gated) and go straight to
            # get_or_create. If it would NOT, run the facility check FIRST
            # — nothing has been created yet, so current_operation_id stays
            # None and a refusal never needs to un-wedge anything.
            if ops_store.find_active("rollback", run_id) is None:
                blocking = _facility_busy_check(ops_store, current_target=run_id, current_action="rollback")
                if blocking is not None:
                    _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="facility-busy")
                    return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)

            # Dedupe only (not get_or_create_exclusive/conflicts): a run_id
            # is unique to one failed deploy, so there's no "opposite
            # action" to exclude the way deploy<->teardown exclude each
            # other on a shared catalog key. A second rollback POST for the
            # SAME run_id reattaches, it never conflicts.
            op, created = ops_store.get_or_create(
                action="rollback", target=run_id,
                request_id=request_id, initiator=user.subject,
            )

            if not created:
                _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="reattached")
                return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=200)

            _spawn_rollback_task(request.app, op.operation_id, run_id, reason)

            _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="dispatched")
            return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=202)

        # Sync flow (autoscale disabled) — mirrors the sync deploy/teardown
        # branches: dedupe is still only the AWX-side already-active check
        # (no ops-store dedupe/reattach here, unlike async), but codex R2-5
        # means this branch NOW ALSO creates a tracked Operation + watcher
        # at launch (getattr-guarded — see below), so the facility
        # check/auto-rollback/outcome-surfacing machinery has teeth here
        # in the shipped default (autoscale-disabled) mode too.
        try:
            template = await run_in_threadpool(
                lookup_job_template_by_name,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                name=settings.l3.rollback_jt_name,
                ssl_verify=settings.awx.ssl_verify,
            )
            if template is None:
                _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="jt-not-registered")
                return JSONResponse(
                    {
                        "error": f"rollback job template '{settings.l3.rollback_jt_name}' not found",
                        "request_id": request_id,
                    },
                    status_code=404,
                )
            # getattr-guard: see the matching comment in the sync deploy
            # branch. Retrieved here (before the already-active check)
            # since codex R3-4 needs it there too.
            ops_store_for_check = getattr(request.app.state, "operations", None)
            active = await run_in_threadpool(
                find_active_job_for_template,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
            )
            if active is not None:
                # codex R4-2b: the rollback JT is SHARED across ALL runs
                # (unlike deploy/teardown's per-entry JT) — "active" here
                # just means SOME rollback job is running, not necessarily
                # one for THIS run_id. Verify identity (the active job's
                # own extra_vars.l3_run_id) BEFORE ever creating or
                # reattaching an Operation — never attribute a DIFFERENT
                # run's rollback job to this run_id (that would let the
                # other run's outcome marker false-complete this one).
                op_id, identity_mismatch = (
                    await _track_sync_rollback_reattach(
                        request.app, ops_store_for_check, request_id, user.subject,
                        run_id=run_id, job_id=active,
                    )
                    if ops_store_for_check is not None else (None, False)
                )
                if identity_mismatch:
                    _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="already-active-other-run")
                    return JSONResponse(
                        {"error": "already-active-other-run", "request_id": request_id}, status_code=409,
                    )
                _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="already-active")
                body = {"job_id": active, "status": "already-active", "request_id": request_id}
                if op_id is not None:
                    body["operation_id"] = op_id
                return JSONResponse(body)
            blocking = (
                _facility_busy_check(ops_store_for_check, current_target=run_id, current_action="rollback")
                if ops_store_for_check else None
            )
            if blocking is not None:
                _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="facility-busy")
                return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)
            job_id = await run_in_threadpool(
                launch_job,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_template_id=template["id"],
                ssl_verify=settings.awx.ssl_verify,
                # R2-7: l3_request_id is this dispatch's OWN request_id
                # (already true here in the sync flow — see
                # _run_rollback_operation for the async-flow fix).
                extra_vars={"l3_run_id": run_id, "l3_rollback_reason": reason, "l3_request_id": request_id},
            )
            # codex R2-5: track this launch as an Operation + watcher too —
            # see the matching comment in the sync deploy branch. codex
            # R3-4: response gains an additive "operation_id" key.
            response_body = {"job_id": job_id, "status": "launched", "request_id": request_id}
            if ops_store_for_check is not None:
                sync_op = ops_store_for_check.create(
                    action="rollback", target=run_id, request_id=request_id, initiator=user.subject,
                )
                # codex R3-3: fresh dispatch — run_id (the OP's OWN identity)
                # is its own request_id, same value threaded as l3_request_id
                # above.
                ops_store_for_check.update(
                    sync_op.operation_id, state=OperationState.LAUNCHED, job_id=job_id, run_id=request_id,
                )
                _spawn_job_watcher(request.app, sync_op.operation_id, job_id, "rollback", run_id)
                response_body["operation_id"] = sync_op.operation_id
            _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome="launched")
            return JSONResponse(response_body)
        except AWXAPIError as exc:
            _audit_awx_write(request, user, action="rollback", target=run_id, request_id=request_id, reason=reason, outcome=f"awx-error:{exc.status}")
            return _upstream_error_response(exc, source="AWX", request_id=request_id)

    @app.post("/api/runs/{run_id}/verify-drain")
    async def api_run_verify_drain(request: Request, run_id: str):
        """Re-run ONE monitoring-drain verification cycle (no long poll,
        umbrella #202 WP4/D7) for a rollback op stuck at ROLLBACK_INCOMPLETE
        + monitoring-drain-pending — covers "drained after the [180s]
        window". Operator+ gated with the C5 quartet, mirroring
        api_run_rollback's own posture (role, reason, request_id, audit).
        """
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex

        if not _RUN_ID_RE.fullmatch(run_id):
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="invalid-run-id")
            return JSONResponse({"error": "invalid-run-id", "request_id": request_id}, status_code=400)

        ops_store = getattr(request.app.state, "operations", None)
        op = _find_rollback_op_for_run(ops_store, run_id) if ops_store is not None else None
        if op is None:
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="not-found")
            return JSONResponse({"error": "not-found", "request_id": request_id}, status_code=404)

        if op.state != OperationState.ROLLBACK_INCOMPLETE or not (op.error and drain.DRAIN_PENDING_DETAIL in op.error):
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="not-eligible")
            # op.to_dict() FIRST — it has its OWN "error"/"request_id" keys
            # (the operation's stored fields); this endpoint's own
            # error/request_id must win, not get silently clobbered by dict
            # unpacking order.
            return JSONResponse({**op.to_dict(), "error": "not-eligible", "request_id": request_id}, status_code=409)

        drain_targets = await _prepare_drain_verification(request.app, run_id)
        if drain_targets is None:
            _mark_drain_pending(ops_store, op.operation_id, "drain-identity-unrecoverable")
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="unrecoverable")
            return JSONResponse({**ops_store.get(op.operation_id).to_dict(), "error": "unrecoverable", "request_id": request_id}, status_code=409)

        # F8: same off-event-loop posture as the poll — two more 30s-
        # timeout urllib seam reads (promsd + prometheus).
        drained = await run_in_threadpool(
            drain.check_drained, drain_targets,
            promsd_url=settings.promsd.url, prometheus_url=settings.prometheus.url,
        )
        if not drained:
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="not-drained")
            return JSONResponse(
                {**ops_store.get(op.operation_id).to_dict(), "drained": False, "request_id": request_id},
                status_code=200,
            )

        # F1: branch on the finalize result — a refusal (correlation
        # changed mid-poll, between _prepare_drain_verification and this
        # check) must NEVER be reported as a success. Codex's own repro:
        # HTTP 200 drained:true with a body that still says
        # state=rollback_incomplete is exactly the contradiction this
        # branch exists to prevent.
        if not _mark_drain_verified(ops_store, op.operation_id, run_id):
            _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="correlation-changed")
            return JSONResponse(
                {**ops_store.get(op.operation_id).to_dict(), "error": "correlation-changed-mid-poll", "drained": False, "request_id": request_id},
                status_code=409,
            )

        _audit_awx_write(request, user, action="verify-drain", target=run_id, request_id=request_id, reason=reason, outcome="drained")
        return JSONResponse(
            {**ops_store.get(op.operation_id).to_dict(), "drained": True, "request_id": request_id},
            status_code=200,
        )

    @app.post("/api/operations/{operation_id}/acknowledge")
    async def api_operation_acknowledge(request: Request, operation_id: str):
        """Lift the facility block of one dirty operation (dmfdeploy/dmfdeploy#311).

        Admin only. The console first reads the operation's AWX job and
        acts only if it has finished; it does not check that the facility is
        clean. The audit line is best effort, like every other console write.
        """
        user, err = _require_min_role(request, "admin")
        if err is not None:
            return err
        assert user is not None
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex

        def refuse(status: int, error: str, outcome: str) -> JSONResponse:
            _audit_awx_write(request, user, action="acknowledge", target=operation_id, request_id=request_id, reason=reason, outcome=outcome)
            return JSONResponse({"error": error, "request_id": request_id}, status_code=status)

        ops_store = getattr(request.app.state, "operations", None)
        seen = ops_store.state_and_job(operation_id) if ops_store is not None else None
        if seen is None:
            return refuse(404, "not-found", "not-found")
        prior_state, prior_job_id = seen
        if prior_state not in DIRTY_STATES:
            return refuse(409, "not-dirty", f"not-dirty:{prior_state.value}")
        status = await _job_status_or_none(settings, prior_job_id)
        if status in _JOB_RUNNING:
            return refuse(409, "job-running", f"job-running:{prior_state.value}")
        if status not in _JOB_FINISHED:
            return refuse(409, "job-unreadable", f"job-unreadable:{prior_state.value}")

        result, state_now = ops_store.acknowledge_if_unchanged(operation_id, prior_state, prior_job_id)
        if result == "gone":
            return refuse(404, "not-found", "not-found")
        if result == "changed":
            return refuse(409, "state-changed", f"state-changed:{state_now}")
        _audit_awx_write(
            request, user, action="acknowledge", target=operation_id, request_id=request_id,
            reason=reason, outcome=f"acknowledged:{prior_state.value}",
        )
        return JSONResponse({**ops_store.get(operation_id).to_dict(), "request_id": request_id})

    @app.get("/api/catalog/{key}/status/{job_id}")
    async def api_catalog_job_status(request: Request, key: str, job_id: int):
        """Return AWX job status for a catalog-entry job."""
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not settings.awx.configured:
            return JSONResponse({"error": "AWX API not configured"}, status_code=503)
        index = _catalog_index()
        if key not in index:
            return JSONResponse({"error": f"catalog entry '{key}' not found"}, status_code=404)
        try:
            info = await run_in_threadpool(
                get_job_status,
                api_url=settings.awx.api_url,
                api_token=settings.awx.api_token,
                job_id=job_id,
                ssl_verify=settings.awx.ssl_verify,
            )
            return JSONResponse({
                "job_id": info.job_id,
                "status": info.status,
                "is_done": info.is_done,
                "is_running": info.is_running,
                "project_update_failed": info.project_update_failed,
            })
        except (OSError, AWXTransportError) as exc:
            # #652: same contract as the workflow job poller, including the
            # AWXTransportError wrap, which must never read as a finished job.
            reason = _awx_degraded_reason(exc, autoscale_enabled=settings.awx_autoscale.enabled)
            logger.warning("catalog job status: AWX did not answer (%s): %s", reason, _sanitize_audit_field(str(exc)))
            note = "AWX is not running" if reason == "awx-not-running" else "AWX is unreachable"
            return JSONResponse({"error": note, "reason": reason}, status_code=503)
        except AWXAPIError as exc:
            # Return status info even if AWX reports an error for the job.
            # #430: the upstream body goes to the log, not the client.
            logger.error(
                "AWX job status error for job %s (status %s): %s",
                job_id, exc.status, _sanitize_audit_field(exc.body),
            )
            return JSONResponse({
                "job_id": job_id,
                "status": "error",
                "is_done": True,
                "is_running": False,
                "awx_error": _UPSTREAM_ERROR_MESSAGE,
            })

    # ------------------------------------------------------------------
    # DEPRECATED: /api/catalog/entries — alias for /api/catalog (one release)
    # ------------------------------------------------------------------
    @app.get("/api/catalog/entries")
    async def api_catalog_entries_deprecated(request: Request):
        # DEPRECATED: use GET /api/catalog instead
        if not _require_user(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        # Delegate to the same logic as /api/catalog
        index = _catalog_index()
        out = []
        for entry in index.values():
            status = "unknown"
            if settings.netbox.configured and entry.provision:
                status = await run_in_threadpool(
                    get_lifecycle_status,
                    entry,
                    settings.netbox.api_url,
                    settings.netbox.api_token,
                    ssl_verify=settings.netbox.ssl_verify,
                )
            out.append(_entry_to_dict(entry, status))
        response = JSONResponse({"entries": out})
        response.headers["X-DMF-Deprecated"] = "use /api/catalog"
        return response

    # ------------------------------------------------------------------
    # MXL Flows — libfabric/tcp cross-host demo evaluation endpoints
    # ------------------------------------------------------------------
    @app.get("/api/mxl/status")
    async def api_mxl_status(request: Request):
        # Same surface boundary as the Media Workloads page that hosts the
        # live-view panel (ADR-0037 §5; GATE-20 P3 fold, #174).
        _, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        if not settings.mxl.configured:
            return JSONResponse(
                {"configured": False, "nodes": [], "flow": {}, "transport": {}, "reachable": False}
            )
        data = await run_in_threadpool(mxl.fetch_status, settings.mxl.endpoints)
        data["configured"] = True
        return JSONResponse(data)

    @app.get("/api/mxl/preview/{role}")
    async def api_mxl_preview(request: Request, role: str):
        _, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        if not settings.mxl.configured:
            return JSONResponse({"error": "MXL endpoints not configured"}, status_code=503)
        jpeg = await run_in_threadpool(mxl.fetch_preview, settings.mxl.endpoints, role)
        if jpeg is None:
            return JSONResponse({"error": "preview unavailable"}, status_code=404)
        return Response(content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    # ------------------------------------------------------------------
    # Media Workloads (ADR-0037): NetBox instance inventory, desired vs
    # observed, hard server-side role + tenancy boundary.
    # ------------------------------------------------------------------
    @app.get("/api/media-workloads")
    async def api_media_workloads(request: Request):
        user, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        # Fail-closed tenancy: dark until the env declares its posture
        # (single | scoped) — an implicit allow-all default is forbidden
        # (ADR-0037 hard boundary; GATE-7).
        if not settings.media_tenancy.configured:
            return JSONResponse(
                {
                    "configured": False,
                    "reason": "media-tenancy-not-configured",
                    "instances": [],
                    "functions": [],
                }
            )
        if not settings.netbox.configured:
            return JSONResponse(
                {
                    "configured": True,
                    "degraded": True,
                    "reason": "netbox-not-configured",
                    "instances": [],
                    "functions": [],
                }
            )
        assert user is not None
        tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
        payload = await run_in_threadpool(
            media_workloads.list_instances,
            settings.netbox.api_url,
            settings.netbox.api_token,
            settings.netbox.ssl_verify,
            tenant_slugs,
            settings.prometheus.url if settings.prometheus.configured else "",
            # Same allowlists as the live-view endpoints so list `live_view`
            # and status/preview never disagree under non-default config
            # (codex WP-D P3).
            settings.mxl.sidecar_namespaces,
            settings.mxl.sidecar_ports,
            catalog_dir=CATALOG_DIR,
        )
        payload["configured"] = True
        payload["scope"] = "all" if tenant_slugs is None else list(tenant_slugs)
        return JSONResponse(payload)

    @app.get("/api/media-workloads/grouped")
    async def api_media_workloads_grouped(request: Request):
        """Workload-first grouped inventory (ADR-0046 decisions 3 + 5).

        Additive endpoint: the flat /api/media-workloads stays untouched.
        Groups instances by workload:<slug> tag, derives per-workload
        lifecycle, and joins observed state by per-instance identity
        (not the collapsing app-label rollup).
        """
        user, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        if not settings.media_tenancy.configured:
            return JSONResponse(
                {
                    "configured": False,
                    "reason": "media-tenancy-not-configured",
                    "workloads": [],
                    "invalid_instances": [],
                }
            )
        if not settings.netbox.configured:
            return JSONResponse(
                {
                    "configured": True,
                    "degraded": True,
                    "reason": "netbox-not-configured",
                    "workloads": [],
                    "invalid_instances": [],
                }
            )
        assert user is not None
        tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
        payload = await run_in_threadpool(
            media_workloads.list_workloads_grouped,
            settings.netbox.api_url,
            settings.netbox.api_token,
            settings.netbox.ssl_verify,
            tenant_slugs,
            settings.prometheus.url if settings.prometheus.configured else "",
            settings.mxl.sidecar_namespaces,
            settings.mxl.sidecar_ports,
            catalog_dir=CATALOG_DIR,
        )
        payload["configured"] = True
        payload["scope"] = "all" if tenant_slugs is None else list(tenant_slugs)
        return JSONResponse(payload)

    # umbrella #321 fix: the catalog's own viewer.source_selection is a
    # DECLARED intent, never live truth — a real switch re-points the
    # cluster without ever rewriting the catalog file. The observed active
    # source is derived by matching the status-sidecar's own reported
    # flow.id (the SAME sidecar the live-view endpoints below already
    # poll) against the declared topology's sources[].flow_id. Fail-closed
    # by construction: any failure to reach the sidecar, or a reported
    # flow.id that names no declared source, returns (None, None, None) —
    # NEVER a fallback to the catalog's own source_selection, which is
    # exactly the bug this fixes.
    _OBSERVED_FLOW_PROVENANCE = "observed-flow"

    async def _resolve_observed_active_source(
        request: Request, instance: str, sources: list,
    ) -> tuple[Any, Any, Any]:
        """Returns ``(active_source, provenance, observed_at)``.

        ``provenance`` is ``"observed-flow"`` only when the sidecar was
        reachable AND its reported flow.id matched exactly one declared
        source; every other case (sidecar not configured/unreachable/no
        sidecar for this instance, or a reported flow.id that matches no
        declared source) returns ``(None, None, None)`` — the caller must
        never substitute the catalog's own source_selection here.
        """
        outcome, err = await _resolve_mxl_target(request, instance)
        if err is not None or not isinstance(outcome, dict) or outcome.get("status") != "ok":
            return None, None, None
        data = await run_in_threadpool(mxl.fetch_status_one, outcome["base_url"])
        if not isinstance(data, dict):
            return None, None, None
        flow = data.get("flow")
        flow_id = flow.get("id") if isinstance(flow, dict) else None
        if not isinstance(flow_id, str) or not flow_id:
            return None, None, None
        matched = next(
            (s.get("id") for s in sources if isinstance(s, dict) and s.get("flow_id") == flow_id),
            None,
        )
        if matched is None:
            return None, None, None
        return matched, _OBSERVED_FLOW_PROVENANCE, _utc_now().isoformat()

    @app.get("/api/media-workloads/{instance}/topology")
    async def api_media_workloads_topology(request: Request, instance: str):
        """Expose a viewer instance's topology (sources[] + current
        observed selection) so the console can present switch targets
        (umbrella #201 WP5, spec §7: "presents the selectable sources
        (sources[] from the topology set)").

        Not itself in the spec's own WP5 endpoint list — a necessary read
        seam the switch UI has no other way to get (no existing endpoint
        exposes a catalog entry's topology_ref/topology_params at all).
        Reuses ``resolve_topology_for_receiver`` verbatim (WP4) — the SAME
        resolution ``dispatch_switch_source`` itself uses for the write, so
        "what the UI shows" and "what the actuator receives" can never
        drift apart. Same access gate as every other Media Workloads read
        (``_require_media_workloads_access`` gates reads and the write
        uniformly on this surface, not just the one write).

        umbrella #321: ``active_source`` is the OBSERVED runtime source
        (see ``_resolve_observed_active_source``), never the catalog's own
        ``viewer.source_selection`` — a real switch re-points the cluster
        without ever touching the catalog file, so the declared selection
        can silently disagree with reality after any switch. ``provenance``
        and ``observed_at`` let the console tell "we know the live source
        and it's this" from "we don't currently know" — the switch UI must
        disable switching entirely in the latter case (never fall back to
        a possibly-stale/possibly-active default).
        """
        user, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        try:
            topology_params = resolve_topology_for_receiver(receiver_instance=instance)
        except SwitchSourceError as exc:
            return JSONResponse(
                {"error": exc.code, "detail": exc.detail},
                status_code=_switch_source_error_status_code(exc.code),
            )
        sources = topology_params.get("sources", [])
        active_source, provenance, observed_at = await _resolve_observed_active_source(request, instance, sources)
        return JSONResponse({
            "receiver_instance": instance,
            "sources": sources,
            "active_source": active_source,
            "provenance": provenance,
            "observed_at": observed_at,
        })

    @app.post("/api/media-workloads/{instance}/switch-source")
    async def api_media_workloads_switch_source(request: Request, instance: str):  # noqa: C901
        """Switch which topology source a viewer instance receives (umbrella
        #201 WP5, spec §7).

        The domain command, its status machine, and the coarse `reconnect`
        actuator all live in ``switch_source.py`` (WP4) — this endpoint is the
        thin console seam: gate, validate, dispatch, audit, respond. Reuses
        the SAME access gate + C5 pattern as ``clear`` above (spec §7's own
        explicit instruction: reuse the shipped pattern, do not invent a new
        one) — NOT ``clear``'s NetBox-tenant-scoped lookup, since
        ``dispatch_switch_source`` resolves ``instance`` from the git catalog
        (same data source as deploy/teardown/launch, which are role-gated
        only, no tenant scoping — the catalog has no tenant concept at all).

        umbrella #320/#321 fix-round: the runtime-truth contract the GET
        .../topology read enforces (never trust the catalog's own
        source_selection as live truth) must ALSO hold at this write seam —
        otherwise a client could arm a switch while the observed source
        looked fresh and still fire it after that observation had gone
        stale/unreachable/mismatched (a TOCTOU gap between the read that
        informed the operator's decision and this write). Before ANY
        command is dispatched, this endpoint re-resolves observed truth
        itself (the SAME ``_resolve_observed_active_source`` the read path
        uses — never trusting whatever the client last saw) and refuses
        with a sanitized, fixed 409 code (never free text) when:

          * the observed source is unknown/unreachable/mismatched ->
            ``source-state-unknown``
          * it resolved but ``observed_at`` has aged past
            ``OBSERVED_SOURCE_STALE_SECONDS`` -> ``source-state-stale``
          * the requested target already IS the observed active source ->
            ``target-already-active`` (nothing to switch)

        Only past this gate does ``dispatch_switch_source`` run, and it is
        given the OBSERVED source as ``observed_previous_source`` — the
        recorded ``previous_source`` on the resulting command must reflect
        what was actually running, never the catalog's own (possibly
        stale) ``viewer.source_selection``.
        """
        user, err = _require_media_workloads_access(request)
        if err is not None:
            return err
        assert user is not None
        # C5: reason before any actuator call (spec §7 step 2).
        reason, rerr = await _require_reason(request)
        if rerr is not None:
            return rerr
        assert reason is not None
        request_id = uuid.uuid4().hex
        source_instance, serr = await _require_source_instance(request)
        if serr is not None:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, outcome="invalid-source-instance",
            )
            return serr
        if not settings.awx.configured:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, workload=source_instance,
                outcome="awx-not-configured",
            )
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)

        blocked = await _inventory_write_refusal(request, user, request_id)
        if blocked is not None:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, workload=source_instance,
                outcome="inventory-unconfirmed",
            )
            return blocked

        try:
            topology_params = resolve_topology_for_receiver(receiver_instance=instance)
        except SwitchSourceError as exc:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, workload=source_instance,
                outcome=exc.code,
            )
            return JSONResponse(
                {"error": exc.code, "detail": exc.detail, "request_id": request_id},
                status_code=_switch_source_error_status_code(exc.code),
            )
        sources = topology_params.get("sources", [])
        observed_source, provenance, observed_at = await _resolve_observed_active_source(request, instance, sources)

        def _refuse_write_seam(code: str) -> JSONResponse:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, workload=source_instance,
                outcome=code,
            )
            return JSONResponse({"error": code, "request_id": request_id}, status_code=409)

        if provenance != _OBSERVED_FLOW_PROVENANCE or observed_source is None:
            return _refuse_write_seam("source-state-unknown")
        if not _observed_at_is_fresh(observed_at):
            return _refuse_write_seam("source-state-stale")
        if source_instance == observed_source:
            return _refuse_write_seam("target-already-active")

        store: SwitchCommandStore = request.app.state.switch_commands
        actuator = ReconnectViaAwxActuator(
            awx_api_url=settings.awx.api_url,
            awx_api_token=settings.awx.api_token,
            awx_ssl_verify=settings.awx.ssl_verify,
            # #306: the redesigned dmf-runbooks switch play's own worst case
            # (quiesce + upgrade/rollback verification + AWX latency) can
            # exceed the actuator's flat 120s class default — budget the
            # switch-source path from settings instead (see L3Settings'
            # own docstring for the formula).
            timeout_seconds=settings.l3.switch_source_timeout_seconds,
            # #295: the actuator performs the sanctioned wake itself before
            # its first authenticated read — no-op when autoscale is off.
            autoscale_helper_url=settings.awx_autoscale.helper_url,
            autoscale_bearer_token=settings.awx_autoscale.bearer_token,
            autoscale_max_startup_wait=settings.awx_autoscale.max_startup_wait,
        )
        try:
            command = await dispatch_switch_source(
                receiver_instance=instance,
                source_instance=source_instance,
                reason=reason,
                store=store,
                actuator=actuator,
                request_id=request_id,
                initiator=user.subject,
                # umbrella #320/#321: previous_source must reflect what was
                # actually running (this gate's own fresh observation),
                # never dispatch_switch_source's own catalog-selection
                # fallback — that fallback still exists for callers with no
                # observed truth available (e.g. a future non-HTTP caller),
                # but THIS caller always has one by the time it gets here.
                observed_previous_source=observed_source,
            )
        except SwitchSourceError as exc:
            _audit_awx_write(
                request, user, action="switch-source", target=instance,
                request_id=request_id, reason=reason, workload=source_instance,
                outcome=exc.code,
            )
            # receiver-not-found/receiver-not-topology: no such switchable
            # resource here (404, same "no leak" vocabulary as clear's own
            # not-found). topology-invalid/source-not-found: the resource
            # exists but the request can't be fulfilled against its actual
            # shape — 422, matching WP3a's own precedent for the identical
            # underlying checks at the deploy seam (test_topology_seam.py).
            return JSONResponse(
                {"error": exc.code, "detail": exc.detail, "request_id": request_id},
                status_code=_switch_source_error_status_code(exc.code),
            )

        # C5 quartet — audited on every outcome, including
        # failed_rollback_required: a switch that failed is still a switch
        # that was attempted (matches clear's own "log every outcome" shape).
        _audit_awx_write(
            request, user, action="switch-source", target=instance,
            request_id=request_id, reason=reason, workload=source_instance,
            outcome=command.status.value,
        )

        # Not an HTTP error for failed_rollback_required — dispatch_switch_source's
        # own contract: an actuator-level failure is a normal (if unhappy)
        # response, never raised (switch_source.py's own docstring).
        payload = command.to_dict()
        payload["request_id"] = request_id
        payload["actor"] = user.subject
        payload["role"] = user.role
        return JSONResponse(payload)

    @app.post("/api/media-workloads/{slug}/purge")
    async def api_media_workloads_purge(request: Request, slug: str):  # noqa: C901, PLR0912, PLR0915
        """Delete permanently — SoT removal of a finalised workload's
        residual dmf-catalog NetBox records (umbrella #347, operator ruling
        2026-08-02: "the entry stops existing because the source of truth no
        longer contains it; the UI never fakes absence").

        Gated on the operator role ladder alone (NOT
        ``_require_media_workloads_access``'s media-engineers-group OR-gate
        — this is the console's most consequential media-workloads write,
        so it takes the stricter, capability-only gate every other
        AWX-launching write uses). Every refusal branch is audited and
        echoes ``request_id`` (minted immediately after the role gate, ahead
        of reason/confirmation/preflight, so even the earliest refusals are
        attributable — a deliberate strengthening over the lighter existing
        writes above, which only start auditing once ``reason`` is valid).

        Typed confirmation is validated BACKEND-side (never trust a client's
        own enable/disable of its Confirm button): the body's ``confirm``
        field must equal ``slug`` exactly. Purgeability and the fresh
        zero-running preflight are ``media_workloads.resolve_purge_target``
        — a live NetBox+Prometheus read, never a cached snapshot, fail-closed
        throughout. Absence itself is established ONLY by the job watcher's
        post-job refreshed source read (Console Constitution Art. 1) — this
        endpoint's own 202 means "dispatched", nothing more.
        """
        user, err = _require_min_role(request, "operator")
        if err is not None:
            return err
        assert user is not None
        # umbrella #347: request_id minted FIRST (before reason/confirm),
        # so every refusal below — reason-required included — is audited
        # and echoes it (see the docstring above).
        request_id = uuid.uuid4().hex

        reason, rerr = await _require_reason(request)
        if rerr is not None:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason="", outcome="reason-required",
            )
            return JSONResponse({"error": "reason-required", "request_id": request_id}, status_code=400)
        assert reason is not None

        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            body = None
        confirm = (body or {}).get("confirm")
        if not isinstance(confirm, str) or not confirm:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="confirmation-required",
            )
            return JSONResponse({"error": "confirmation-required", "request_id": request_id}, status_code=400)
        if confirm != slug:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="confirmation-mismatch",
            )
            return JSONResponse({"error": "confirmation-mismatch", "request_id": request_id}, status_code=422)

        if not settings.awx.configured:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="awx-not-configured",
            )
            return JSONResponse({"error": "AWX API not configured", "request_id": request_id}, status_code=503)

        blocked = await _inventory_write_refusal(request, user, request_id)
        if blocked is not None:
            _audit_awx_write(request, user, action="finalise-purge", target=slug, request_id=request_id, reason=reason, outcome="inventory-unconfirmed")
            return blocked
        tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
        preflight = await run_in_threadpool(
            media_workloads.resolve_purge_target,
            settings.netbox.api_url, settings.netbox.api_token, settings.netbox.ssl_verify,
            tenant_slugs, settings.prometheus.url, slug,
        )
        preflight_error = preflight.get("error")
        if preflight_error in ("netbox-unreachable", "netbox-error", "observability-unavailable"):
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="observability-unavailable",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "observability-unavailable",
                    "request_id": request_id,
                },
                status_code=409,
            )
        # FIX-A2b.4 P1-2 (GATE-A2b.3): the completeness-verified member
        # fetch could not confirm it saw every page — never proceed on a
        # possibly-partial member list.
        if preflight_error == "source-read-incomplete":
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="source-read-incomplete",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "source-read-incomplete",
                    "request_id": request_id,
                },
                status_code=409,
            )
        # FIX-A2b.4 P2-2 (GATE-A2b.3): a member's own NetBox id violates the
        # launcher's frozen positive-int contract — refuse before an
        # operation is ever created, never dispatch a doomed launch.
        if preflight_error == "source-inconsistent":
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="source-inconsistent",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "source-inconsistent",
                    "request_id": request_id,
                },
                status_code=409,
            )
        if preflight_error == "not-purgeable":
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="not-purgeable",
            )
            return JSONResponse({"error": "not-purgeable", "request_id": request_id}, status_code=422)
        # FIX-A2b.8 (GATE-A2b.5 P1, umbrella #347): a scoped caller's
        # visible membership is a strict subset of the workload's true
        # membership — dispatching would launch a purge whose
        # extra_vars cover only part of the workload while the global
        # Tag deletion removes every tenant's grouping. No counts, ids,
        # or tenant detail here — the kind alone is the legible reason.
        if preflight_error == "workload-not-fully-visible":
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="workload-not-fully-visible",
            )
            return JSONResponse(
                {
                    "error": "not-purgeable", "kind": "workload-not-fully-visible",
                    "request_id": request_id,
                },
                status_code=422,
            )
        if preflight_error == "workload-not-found":
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="workload-not-found",
            )
            return JSONResponse({"error": "workload-not-found", "request_id": request_id}, status_code=404)

        members = preflight["members"]
        not_bootstrapped = [m["id"] for m in members if m["requested_state"] != "bootstrapped"]
        if not_bootstrapped:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="members-not-bootstrapped",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "members-not-bootstrapped",
                    "members": not_bootstrapped, "request_id": request_id,
                },
                status_code=409,
            )
        running = [m["id"] for m in members if m["observed_state"] == "running"]
        if running:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="members-running",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "members-running",
                    "members": running, "request_id": request_id,
                },
                status_code=409,
            )
        # FIX-A2b.4 P1-1 (GATE-A2b.3): a member that still claims a
        # monitoring identity but resolved to no conclusive sample — the
        # invisible-running gap. Never silently treated as "not running".
        unverifiable = [m["id"] for m in members if m["observed_state"] == "unverifiable"]
        if unverifiable:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="members-unverifiable",
            )
            return JSONResponse(
                {
                    "error": "purge-preflight-refused", "kind": "members-unverifiable",
                    "members": unverifiable, "request_id": request_id,
                },
                status_code=409,
            )

        expected_service_ids = [m["id"] for m in members]

        ops_store = request.app.state.operations
        op, created, conflict = ops_store.get_or_create_exclusive(
            action="finalise-purge", target=slug,
            conflicts=("deploy", "teardown", "rollback", "finalise-purge"),
            request_id=request_id, initiator=user.subject,
            purge_tenant_scope=tenant_slugs,
        )
        # FIX-A2b.8 (GATE-A2b.5 P2, umbrella #347): the EXCLUSIVITY itself
        # stays global — the Tag is a global object, so two tenants racing
        # the same slug is a genuine conflict and must still be refused —
        # but a scoped caller who cannot attribute the conflicting/existing
        # op to their OWN scope gets only the minimal body: no
        # operation_id, no initiator, no operation dict. A caller's own
        # in-scope op keeps the existing full reattach (200 + dict).
        if conflict is not None:
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="conflict-active-operation",
            )
            if not purge_op_visible_to_scope(conflict, tenant_slugs):
                return JSONResponse(
                    {"error": "conflicting lifecycle operation in progress", "request_id": request_id},
                    status_code=409,
                )
            return JSONResponse(
                {
                    "error": "conflicting lifecycle operation in progress",
                    "conflicting_operation": conflict.to_dict(),
                    "request_id": request_id,
                },
                status_code=409,
            )
        if not created:
            if not purge_op_visible_to_scope(op, tenant_slugs):
                _audit_awx_write(
                    request, user, action="finalise-purge", target=slug,
                    request_id=request_id, reason=reason, outcome="conflict-active-operation",
                )
                return JSONResponse(
                    {"error": "conflicting lifecycle operation in progress", "request_id": request_id},
                    status_code=409,
                )
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="reattached",
            )
            return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=200)

        blocking = _facility_busy_check(
            ops_store, current_target=slug, current_action="finalise-purge",
            current_operation_id=op.operation_id,
        )
        if blocking is not None:
            ops_store.update(op.operation_id, state=OperationState.ERROR, error="facility-busy")
            _audit_awx_write(
                request, user, action="finalise-purge", target=slug,
                request_id=request_id, reason=reason, outcome="facility-busy",
            )
            # FIX-A2b.8 (GATE-A2b.5 P2): same minimal-disclosure principle —
            # the blocking op's own detail is only ever attributable via
            # purge_tenant_scope, so this only actually engages when
            # ``blocking`` is itself another finalise-purge op outside the
            # caller's scope; deploy/teardown/rollback blockers (out of
            # scope, GATE-A2b.5 decision #6) are unaffected.
            if not purge_op_visible_to_scope(blocking, tenant_slugs):
                return JSONResponse(_facility_busy_body(blocking, request_id, visible=False), status_code=409)
            return JSONResponse(_facility_busy_body(blocking, request_id), status_code=409)

        task = asyncio.create_task(_run_finalise_purge_operation(
            request.app, op.operation_id, slug, expected_service_ids, user.subject, user.role, reason,
        ))
        request.app.state.operation_tasks.add(task)
        task.add_done_callback(request.app.state.operation_tasks.discard)

        _audit_awx_write(
            request, user, action="finalise-purge", target=slug,
            request_id=request_id, reason=reason, outcome="dispatched",
        )
        return JSONResponse({**op.to_dict(), "request_id": request_id}, status_code=202)

    # ------------------------------------------------------------------
    # Media Workloads live view (WP-D / G26): per-instance MXL status +
    # preview, sourced from NetBox-stamped sidecar coords. Same ADR-0037 §5
    # gate as the inventory; the SSRF allowlist + concrete-identity bind live
    # in media_workloads.sidecar_base_url. The public payload leaks NO coords/
    # URLs/IPs — only a boolean live-ness and shaped flow stats.
    # ------------------------------------------------------------------
    async def _resolve_mxl_target(request: Request, instance: str):
        """Shared gate + scoped resolve for the two live-view endpoints.

        Returns ``(outcome, None)`` on success or ``(None, error_response)``.
        ``outcome`` is the media_workloads.resolve_sidecar_target dict, or a
        synthetic ``{"status": "unreachable"}`` when the surface is dark (no
        scope to resolve — degrade, don't 500).
        """
        user, err = _require_media_workloads_access(request)
        if err is not None:
            return None, err
        assert user is not None
        if not settings.media_tenancy.configured or not settings.netbox.configured:
            return {"status": "unreachable"}, None
        tenant_slugs = settings.media_tenancy.tenants_for(user.groups)
        outcome = await run_in_threadpool(
            media_workloads.resolve_sidecar_target,
            settings.netbox.api_url,
            settings.netbox.api_token,
            settings.netbox.ssl_verify,
            tenant_slugs,
            instance,
            sidecar_namespaces=settings.mxl.sidecar_namespaces,
            sidecar_ports=settings.mxl.sidecar_ports,
            cache=scoped_service_cache,
        )
        return outcome, None

    @app.get("/api/media-workloads/{instance}/mxl/status")
    async def api_media_workloads_mxl_status(request: Request, instance: str):
        outcome, err = await _resolve_mxl_target(request, instance)
        if err is not None:
            return err
        status = outcome["status"]
        if status == "not-found":
            # Out-of-scope and nonexistent are indistinguishable: no leak.
            return JSONResponse(
                {"instance": instance, "available": False, "reason": "not-found"},
                status_code=404,
            )
        if status != "ok":
            # no-sidecar | unreachable -> degraded is 200 content, never a 500.
            reason = "no-sidecar" if status == "no-sidecar" else "unreachable"
            return JSONResponse(
                {"instance": instance, "available": False, "reason": reason}
            )
        data = await run_in_threadpool(mxl.fetch_status_one, outcome["base_url"])
        if data is None:
            return JSONResponse(
                {"instance": instance, "available": False, "reason": "unreachable"}
            )
        # shape_status returns a FIXED, bounded field set — never a raw
        # passthrough of sidecar strings (codex WP-D P2).
        return JSONResponse(mxl.shape_status(instance, data))

    @app.get("/api/media-workloads/{instance}/mxl/preview")
    async def api_media_workloads_mxl_preview(request: Request, instance: str):
        outcome, err = await _resolve_mxl_target(request, instance)
        if err is not None:
            return err
        # Image surface: out-of-scope, no sidecar, unreachable, or a rejected
        # (non-JPEG / over-cap) body all collapse to 404 so the <img> onError
        # placeholder handles it uniformly — no coords/reason ever leak here.
        if outcome["status"] != "ok":
            return JSONResponse({"error": "preview-unavailable"}, status_code=404)
        jpeg = await run_in_threadpool(mxl.fetch_preview_one, outcome["base_url"])
        if jpeg is None:
            return JSONResponse({"error": "preview-unavailable"}, status_code=404)
        return Response(
            content=jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"}
        )

    # ------------------------------------------------------------------
    # Catch-all: serve React SPA index.html (must be registered last)
    # ------------------------------------------------------------------
    @app.get("/{full_path:path}", response_class=HTMLResponse, include_in_schema=False)
    async def spa_fallback(full_path: str):
        """Serve index.html for all unmatched routes to enable React Router client-side navigation."""
        index_path = PACKAGE_ROOT / "static" / "app" / "index.html"
        if index_path.exists():
            return HTMLResponse(index_path.read_text())
        # Fallback if SPA not built yet (return a minimal HTML)
        return HTMLResponse("""<!DOCTYPE html>
<html>
<head><title>DMF Console</title></head>
<body><h1>DMF Console</h1><p>App Catalog</p><p>React app not built. Run: npm run build in frontend/</p></body>
</html>""")

    return app


app = create_app()
