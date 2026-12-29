"""Durable Activity History lane — dmfdeploy/dmfdeploy#496.

Read path only. Parses the ``awx write:`` audit line already emitted by
``main.py``'s ``_audit_awx_write`` (and, on the same prefix and the same
``audit_logger``, the auto-rollback dispatch's direct emissions) out of
Loki, applies the per-class authorization gate the spec requires (plan
§4.3), and maps each record's outcome to an honest render state (plan
§4.4/§4.5).

Domain logic only — the Loki transport itself lives in ``loki.py``; this
module is what calls it and knows what the fields mean.

STATUS NOTE for whoever opens this file believing it is production-grade
(operator ruling, 2026-09-03): it is not, and the boundary is exact. The
CLASS MEMBERSHIP TABLE, the PER-CLASS AUTHORIZATION GATES, the OUTCOME
HONESTY RULES (the acceptance allowlist, the unknown-vs-failed-vs-
in-flight-vs-succeeded distinction, never claiming completion a watched
action hasn't reached), the DERIVED RETENTION WINDOW, and the OUTCOME
COMPLETENESS GUARD are the durable design and are meant to survive
whatever replaces the transport underneath them. The LINE PARSER below is
not that — it is a demo-scoped stopgap over a text log format.

THE WRITER FIX (dmfdeploy/dmf-cms#140, 2026-09-03): seven review rounds
finding a new forgery vector after every fix converged on a live, PROVEN
case — not merely unfound — where a forged line and a legitimate one were
byte-identical, so no reader-side check could ever have existed for it.
The operator's decision was to fix the WRITER instead of continuing to
harden the reader: ``main.py``'s ``_audit_awx_write`` (and the
auto-rollback dispatch's identical-prefix, identical-logger direct calls)
quote FIVE fields with ``%r`` — ``target``, ``actor``, ``reason``, ``workload``,
``capacity`` — the same repr treatment ``reason`` has always had.
``action``, ``role``, ``real_role``, ``request_id`` and ``outcome`` stay
plain: every one of them is code-generated with a constrained shape,
never externally sourced (``action`` a fixed literal per call site;
``role``/``real_role`` server-computed from group membership;
``request_id`` always ``uuid.uuid4().hex``; ``outcome`` always one of a
closed, short, server-chosen set of tokens). Every line also carries an
explicit ``fmt=2`` marker immediately after the "awx write: " prefix.

LEGACY LINES ARE NOT RENDERED, and this is an operator decision, not an
implementation shortcut. The rule: "The
writer fix protects future records but cannot make retained ones
trustworthy; fail closed/drop or otherwise authenticate legacy records
before rendering them" — correct, since a forged legacy line
and a legitimate one were PROVEN byte-identical, so no reader-side check
could ever authenticate one. ``parse_awx_write_line`` below drops any line
without a valid ``fmt=2`` marker at its first check — not parsed by a
weaker fallback grammar, not surfaced at all. This is a genuine product
cost, not a technicality: the lane shows nothing from before the writer
fix shipped, until new-format lines accumulate.

``test_writer_fix_round_trip_*`` in ``tests/test_audit_events_endpoint.py``
is the actual evidence, not the absence of a failing test: real payloads
through the REAL emitter, parsed by the REAL reader, confirmed to come
back as literal field content, never as forged structure.

TWO SEPARATE MECHANISMS close two SEPARATE claims this parser makes, and
they must be reasoned about independently, not as one "closed" property:

1. FIELD BOUNDARIES — "the fields I extracted from this record are the
   ones the writer put there, not ones a caller's own data forged partway
   through it." Proven by the fmt=2 grammar: target/actor/reason/
   workload/capacity are quote-scanned, never boundary-guessed, so no
   field's content can ever be mistaken for a later field's marker (see
   ``_parse_new_format_line`` below). This is the historical record of
   the SEVEN vectors below, and it is closed BY CONSTRUCTION for every
   line that reaches ``_parse_new_format_line`` — no residual gap in
   THIS mechanism, no second grammar with weaker protections, no
   migration window to bound.

2. PROVENANCE — "this record came from the writer at all, not from
   caller/upstream content that happened to be reflected, verbatim, into
   some UNRELATED log call on the same stdout stream." Mechanism 1 has nothing to say about this:
   quoting a forged line's fields perfectly does not prove the line was
   never forged in the first place, if an attacker can get their own
   well-formed ``awx write: fmt=2 ...`` text echoed inside e.g. an AWX
   error body that a DIFFERENT log call reports verbatim (main.py's
   ``*APIError`` handlers, `_sanitize_audit_field`-escaped for CR/LF
   only, never for this). Closed by REQUIRING the record's actual
   ``logging.Logger`` identity, not by any content check: ``audit_logger``
   (``logging.getLogger("dmf_cms.audit")``) is used for NOTHING else
   anywhere in this codebase, so ``parse_awx_write_line`` below parses
   the fixed asctime/levelname/name/message shape ``_configure_logging``'s
   own formatter always produces STRUCTURALLY — by position, never by
   searching the line for a substring — and requires the parsed name to
   equal ``dmf_cms.audit`` before it will even look at the message.
   Logger identity is a property of which CODE PATH emitted a record, not
   of any value that code path's message happens to contain, so no
   caller/upstream content can ever forge it. A content-shape rule (a
   longer marker string, or requiring the marker merely be the first
   thing in the MESSAGE) was considered and rejected: both are still
   substring searches an attacker who fully controls the reflected text
   can simply include, which is the same class of mistake mechanism 1
   already spent seven rounds learning not to make one level down.

Historical record of the seven FIELD-BOUNDARY vectors mechanism 1 closes
(each mutation-tested at the time): a caller-controlled field's raw text hijacking a later field's
boundary; detection and extraction disagreeing about what a marker even
is; over-correcting into rejecting legitimate rows whose own text
happened to contain marker-shaped substrings; a truncated genuine reason
marker losing to an injected complete one; a caller-controlled value
legitimately containing marker-shaped text being mistaken for structure
by a check that didn't know it was looking inside an already-safely-
bounded quoted span; and a forged line proven byte-identical to a
legitimate one, unclosable by any reader-side check — the finding that
ended the reader-hardening approach entirely and moved the fix upstream
to the writer, with an explicit format marker so the reader never again
has to guess which grammar a line was written in. The EIGHTH vector,
above, is not a member of this list — it is a different mechanism
closing a different claim, and any future, NINTH finding of the same
provenance shape belongs with it, not folded back into the field-
boundary list it has nothing to do with.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import time

import yaml

from . import loki
from .security import MEDIA_ENGINEERS_GROUP, role_at_least


# ----------------------------------------------------------------------
# The query — a coarse content match, never a Loki-level logger filter:
# logger name is not an indexed Loki label this query can select on (only
# namespace/job are — see _QUERY_LABELS), it is text this reader itself
# parses back out of each candidate line (see parse_awx_write_line's own
# provenance check, module STATUS NOTE mechanism 2). This `|= "awx
# write:"` filter exists purely to keep the fetched volume down; it is
# NOT the security boundary and deliberately admits lines that will later
# fail the real, structural check (e.g. a reflected body that merely
# CONTAINS the substring) — that is expected and safe, not a gap.
#
# vector-8 fix (2026-09-04): the auto-rollback dispatch used to emit on
# the plain module logger, not the audit child logger — main.py now
# routes it through `audit_logger` too, so `dmf_cms.audit` is EXCLUSIVE
# to genuine records and the provenance check below has something to
# check against for every covered class, not just _audit_awx_write's own.
# ----------------------------------------------------------------------

_NAMESPACE = "dmf-cms"
_JOB = "dmf-cms/dmf-cms"
_QUERY_LABELS = {"namespace": _NAMESPACE, "job": _JOB}
_SELECTOR = f'{{namespace="{_NAMESPACE}", job="{_JOB}"}} |= "awx write:"'

_DEFAULT_TIMEOUT_SECONDS = 10.0

# Technical circuit breakers, NOT retention claims. They exist only so a
# derivation failure never turns into an unbounded Loki query or an
# unbounded result set — the plan's condition 2 is explicit that no
# hardcoded day-count may stand in for a derived window. Neither value is
# ever surfaced as a retention figure: `window.known` reports the real
# derivation outcome regardless of which range/limit the query actually
# used. Chosen far larger than any real profile's period so a KNOWN
# retention window is always the binding constraint when one exists.
_QUERY_RANGE_CEILING_SECONDS = 90 * 24 * 3600
_MAX_RESULT_LINES = 5000


# ----------------------------------------------------------------------
# Line parsing — ONE grammar (dmfdeploy/dmf-cms#140's writer fix), on
# lines PROVEN to come from ``audit_logger`` (dmfdeploy/dmf-cms#140's
# eighth-round, provenance fix). A line failing either check is not
# rendered at all; see the module STATUS NOTE's two-mechanism split.
#
#   <asctime> <levelname> dmf_cms.audit: awx write: fmt=2 action=%s
#       actor=%r role=%s real_role=%s request_id=%s target=%r reason=%r
#       outcome=%s workload=%r capacity=%r [linked_request_id=%s]
#
# `request_id=<id>` is immune to the trailing `linked_request_id=<id>`
# substring that contains it (plan §4.2's named hazard): every plain
# field's search anchors on the NEXT field's own marker starting only
# from just past the current field's marker — sequential, never a
# whole-line search.
# ----------------------------------------------------------------------

# The fixed shape _configure_logging's own Formatter always produces
# (main.py: ``"%(asctime)s %(levelname)s %(name)s: %(message)s"``) —
# asctime/levelname/name are LogRecord attributes the formatter emits
# BEFORE the message, never derived from anything the message contains,
# so no caller/upstream value reflected INTO a message can ever alter
# what this pattern extracts for `name`. Matched by POSITION against the
# whole line, never by searching for a substring anywhere in it — that
# distinction is the entire fix (dmfdeploy/dmf-cms#140, eighth round):
# `line.find("awx write:")` would happily find the marker wherever a
# reflected upstream/caller value put it, on ANY logger's line; this
# requires it to be the first thing the ACTUAL emitting logger's message
# says, and requires that logger to genuinely be `_AUDIT_LOGGER_NAME`.
_LOG_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \S+ (?P<name>\S+): (?P<message>.*)\Z",
    re.DOTALL,
)

# `logging.getLogger("dmf_cms.audit")` in main.py — used at exactly ONE
# call site there (`_audit_awx_write`) plus, as of this fix, the
# auto-rollback dispatch's two direct emissions, and NOTHING else in this
# codebase. That exclusivity is what makes this name meaningful evidence
# of provenance rather than another string to match: it is a property of
# which CODE PATH emitted a record, never of any value that code path's
# own message happens to contain.
_AUDIT_LOGGER_NAME = "dmf_cms.audit"

_TRAILING_FIELD = "linked_request_id"

# Optional field written before the trailing link, only on the job-watch
# records main.py's _audit_job_attached emits. Lines without it parse as before.
_JOB_ID_FIELD = "job_id"

_ALL_MARKER_NAMES = (
    "action", "actor", "role", "real_role", "request_id",
    "target", "reason", "outcome", "workload", "capacity",
    _JOB_ID_FIELD, _TRAILING_FIELD,
)


def _marker_pattern(name: str) -> re.Pattern[str]:
    # Left word-boundary only: "request_id=" must never match inside
    # "linked_request_id=" (plan §4.2's own documented substring trap) —
    # a marker only counts if the character before it is not part of a
    # longer identifier. No right-boundary check needed: every name here
    # is immediately followed by "=", which is not an identifier
    # character, so "=" itself terminates the match unambiguously.
    #
    # \w, not [A-Za-z0-9_]: Python 3 str patterns are Unicode-aware by
    # default, so a marker glued directly after a non-ASCII identifier
    # character (e.g. a catalog key ending in an accented letter) stays
    # part of that field's own value, not a boundary.
    return re.compile(r"(?<!\w)" + re.escape(name) + "=")


_MARKER_PATTERNS = {name: _marker_pattern(name) for name in _ALL_MARKER_NAMES}

_JOB_ID_VALUE_RE = re.compile(r"(\d{1,18})(?=\s|$)")
_FMT_MARKER_RE = re.compile(r"^\s*fmt=(\d+)\s")
_NEW_FORMAT_VERSION = "2"


def _find_marker(tail: str, name: str, start: int) -> int | None:
    """Position of the first occurrence of ``<name>=`` at or after
    ``start``, using the single shared boundary-aware definition
    (``_MARKER_PATTERNS``). Every plain-field search in this module is
    built on it, and every quoted field's own marker is found this way
    too (only the VALUE that follows is parsed differently)."""
    match = _MARKER_PATTERNS[name].search(tail, start)
    return match.start() if match else None


def _scan_repr_string_end(text: str, start: int) -> int | None:
    """Return the index just past the closing quote of a Python repr'd str
    literal beginning at ``text[start]``, or None if malformed/unterminated."""
    if start >= len(text):
        return None
    quote = text[start]
    if quote not in ("'", '"'):
        return None
    i = start + 1
    n = len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == quote:
            return i + 1
        i += 1
    return None


def _require_quoted_field(tail: str, name: str, start: int) -> tuple[int, str, int] | None:
    """Locate ``<name>=`` at/after ``start`` and REQUIRE its value to be
    repr-quoted — the fmt=2 grammar's contract for target/actor/reason/
    workload/capacity (dmfdeploy/dmf-cms#140).

    Returns ``(marker_pos, value, value_end)`` on success. Returns
    ``None`` if the marker is missing, its value does not start with a
    quote at all, the quote opens but never validly closes, or it doesn't
    ``literal_eval`` to a str — EVERY one of those is a hard
    classification failure (AC 5b), never a partial admission.

    ``value_end`` is the index just past the closing quote — the caller's
    search for the NEXT field starts there, with no further ambiguity
    check needed for THIS field's own boundary: quote-scanning already
    proved it, unconditionally, regardless of what marker-shaped text the
    value contains.
    """
    marker = _find_marker(tail, name, start)
    if marker is None:
        return None
    value_start = marker + len(f"{name}=")
    if value_start >= len(tail) or tail[value_start] not in ("'", '"'):
        return None  # fmt=2 promises quoting; not quoted at all is a hard failure
    value_end = _scan_repr_string_end(tail, value_start)
    if value_end is None:
        return None  # opened a quote, never closed
    try:
        candidate = ast.literal_eval(tail[value_start:value_end])
    except (ValueError, SyntaxError):
        return None
    if not isinstance(candidate, str):
        return None
    return marker, candidate, value_end


def parse_awx_write_line(line: str) -> dict[str, str] | None:
    """Parse one raw Loki line into a record, or None if it fails either
    of the two independent checks this module's STATUS NOTE describes —
    provenance, then field boundaries (plan §7 AC 5b).

    PROVENANCE (dmfdeploy/dmf-cms#140, eighth round): ``line`` must
    structurally match `_configure_logging`'s own fixed formatter shape,
    matched by POSITION, never by searching for "awx write:" anywhere in
    the line — a caller/upstream value reflected verbatim into some OTHER
    log call's message can never satisfy this, because it never
    determines which ``logging.Logger`` actually emitted the surrounding
    record. The parsed logger name must equal ``_AUDIT_LOGGER_NAME``
    exactly, and the message it carries must begin with "awx write:" as
    its very first characters — not merely contain it — since a genuine
    emission's format string always starts there literally.

    FIELD BOUNDARIES: once provenance is proven, the message tail must
    carry a valid ``fmt=2`` marker (operator decision, 2026-09-03: any
    line without one — malformed marker, unsupported version, or none at
    all — is rejected identically; there is exactly one way to be
    accepted) and then parse under the fmt=2 grammar.
    """
    match = _LOG_LINE_RE.match(line)
    if match is None or match.group("name") != _AUDIT_LOGGER_NAME:
        return None
    message = match.group("message")
    if not message.startswith("awx write:"):
        return None
    tail = message[len("awx write:"):]

    fmt_match = _FMT_MARKER_RE.match(tail)
    if fmt_match is None or fmt_match.group(1) != _NEW_FORMAT_VERSION:
        return None
    return _parse_new_format_line(tail[fmt_match.end():])


def _parse_new_format_line(tail: str) -> dict[str, str] | None:  # noqa: C901, PLR0912
    """Parse the fmt=2 grammar (dmfdeploy/dmf-cms#140, the writer fix):
    target, actor, reason, workload and capacity are ALL required to be
    repr-quoted — every one of their boundaries is PROVEN by quote-
    scanning, never guessed, so this function needs no ambiguity checks
    anywhere. No field's content can ever be mistaken for another field's
    marker, because none of the quoted fields' boundaries depend on
    searching for the next one — each is independently closed by its own
    quote, and the search for the NEXT field's marker always starts
    exactly where the current one's quote-scan ended.

    ``action``, ``role``, ``real_role``, ``request_id`` and ``outcome``
    stay plain (``%s``) — every one of them is code-generated with a
    constrained shape, never externally sourced.

    Any violation of the fmt=2 contract — a quotable field missing, not
    quoted, or malformed — is a hard classification failure (AC 5b).
    """
    action_marker = _find_marker(tail, "action", 0)
    if action_marker is None:
        return None
    action_value_start = action_marker + len("action=")

    actor_result = _require_quoted_field(tail, "actor", action_value_start)
    if actor_result is None:
        return None
    actor_marker, actor_value, pos = actor_result

    role_marker = _find_marker(tail, "role", pos)
    if role_marker is None:
        return None
    role_value_start = role_marker + len("role=")

    real_role_marker = _find_marker(tail, "real_role", role_value_start)
    if real_role_marker is None:
        return None
    real_role_value_start = real_role_marker + len("real_role=")

    request_id_marker = _find_marker(tail, "request_id", real_role_value_start)
    if request_id_marker is None:
        return None
    request_id_value_start = request_id_marker + len("request_id=")

    target_result = _require_quoted_field(tail, "target", request_id_value_start)
    if target_result is None:
        return None
    target_marker, target_value, pos = target_result

    reason_result = _require_quoted_field(tail, "reason", pos)
    if reason_result is None:
        return None
    _reason_marker, reason_value, pos = reason_result

    outcome_marker = _find_marker(tail, "outcome", pos)
    if outcome_marker is None:
        return None
    outcome_value_start = outcome_marker + len("outcome=")

    workload_result = _require_quoted_field(tail, "workload", outcome_value_start)
    if workload_result is None:
        return None
    workload_marker, workload_value, pos = workload_result

    capacity_result = _require_quoted_field(tail, "capacity", pos)
    if capacity_result is None:
        return None
    _capacity_marker, capacity_value, pos = capacity_result

    values: dict[str, str] = {
        "action": tail[action_value_start:actor_marker].strip(),
        "actor": actor_value,
        "role": tail[role_value_start:real_role_marker].strip(),
        "real_role": tail[real_role_value_start:request_id_marker].strip(),
        "request_id": tail[request_id_value_start:target_marker].strip(),
        "target": target_value,
        "reason": reason_value,
        "outcome": tail[outcome_value_start:workload_marker].strip(),
        "workload": workload_value,
        "capacity": capacity_value,
    }

    # linked_request_id — plain, optional trailing field. No ambiguity
    # check needed: every quotable field between here and the start of
    # the line is independently quote-bound, so nothing upstream can
    # inject a fake marker for this one either.
    trailing_marker = _find_marker(tail, _TRAILING_FIELD, pos)
    values[_TRAILING_FIELD] = (
        tail[trailing_marker + len(f"{_TRAILING_FIELD}="):].strip() if trailing_marker is not None else ""
    )

    # job_id sits between capacity and the trailing link. Only digits count,
    # and only job-watch records may carry one: user-authored lines reach this
    # parser too, and a job id on them would let a user claim a job.
    job_marker = _find_marker(tail, _JOB_ID_FIELD, pos)
    job_id = ""
    if job_marker is not None and (trailing_marker is None or job_marker < trailing_marker):
        job_match = _JOB_ID_VALUE_RE.match(tail, job_marker + len(f"{_JOB_ID_FIELD}="))
        job_id = job_match.group(1) if job_match else ""
    if not (values["actor"] == _JOB_WATCH_ACTOR and values["role"] == "system"):
        job_id = ""
    values[_JOB_ID_FIELD] = job_id

    # `actor` alone is
    # NOT proof a line is console-authored — main.py's _audit_awx_write
    # writes actor=%r straight from user.subject, an unvalidated IdP
    # claim (see that function's own %r-quoting comment). A real user
    # whose subject happens to equal a reserved actor literal would
    # otherwise satisfy this check on their own genuine deploy/teardown/
    # rollback line. `role`, in contrast, genuinely cannot be forged this
    # way: main.py's security.current_role() maps IdP/dev-login group
    # membership to exactly one of "viewer"/"operator"/"engineer"/"admin"
    # (ROLE_ORDER) for EVERY UserIdentity a real request can carry —
    # "system" is not in that set, and every _audit_awx_write-routed line
    # carries user.role, never a caller-chosen string. Only the two
    # hand-assembled emitters (_maybe_auto_trigger_rollback,
    # _audit_watch_terminal) ever write role=system, both with the actor
    # literal fixed in the same source line — never user input. Requiring
    # BOTH fields together closes the specific gap an ordinary user's own
    # unvalidated IdP claim could otherwise reach — a stronger property
    # than actor alone, not a second forgeable heuristic layered over the
    # first. Not an unconditional guarantee, though: `role` reaches this reader only via the session cookie
    # Starlette signs — genuinely tamper-evident to an ordinary user, but
    # only for as long as session integrity actually holds end to end.
    # That is a platform-level property this module has no way to verify
    # from here, and it is not this fix's job to audit it.
    if values[_TRAILING_FIELD] and not (
        (values["action"] == "rollback" and values["actor"] == _AUTO_ROLLBACK_ACTOR and values["role"] == "system")
        # dmfdeploy/dmfdeploy#419: the job-watch terminal-outcome join
        # record extends this same trailing field to a second, narrowly-
        # scoped case — same mechanism, not a second grammar. See
        # main.py's _audit_watch_terminal and this module's own
        # _JOB_WATCH_ACTOR/classify_record.
        or (
            values["action"] in ("deploy", "teardown", "rollback")
            and values["actor"] == _JOB_WATCH_ACTOR
            and values["role"] == "system"
        )
        # A row correlating to its run's own
        # stable identity — main.py's _audit_awx_write, deploy/teardown
        # call sites only, whose outcome MEANS "an existing operation was
        # found" (REFERENCES_EXISTING_OPERATION_TOKENS below: reattached
        # and already-active). The permission check once covered only one of
        # the two, so it keys on what the token means, not on the call site.
        # Deliberately gated on `outcome`
        # rather than actor/role (both are genuinely user-initiated: a
        # real actor, a real role, never "system") — safe because every
        # token in that set is ALWAYS a fixed code literal at those call
        # sites, never derived from anything user-supplied, the same
        # property every other plain field in this grammar already relies
        # on. See list_audit_events' own run-id resolution for what this
        # correlation is actually FOR.
        or (
            values["action"] in ("deploy", "teardown")
            and values["outcome"] in REFERENCES_EXISTING_OPERATION_TOKENS
        )
    ):
        return None

    return values


# ----------------------------------------------------------------------
# Retention-window derivation (dmfdeploy/dmfdeploy#530's corrected Art. 1):
# the window applicable to the STREAM QUERIED, read from the running Loki
# instance, never rendered inventory. A per-stream `retention_stream`
# selector overrides the global `retention_period` for any stream it
# matches; the global is only the fallback for what nothing else matches.
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class RetentionWindow:
    known: bool
    seconds: int | None
    # "" when known; else "not-enforced" | "unavailable" | "unparseable" —
    # all three are first-class outcomes (plan's condition 2), never
    # collapsed into a guess.
    reason: str


_DURATION_RE = re.compile(r"(\d+)(ms|s|m|h|d|w|y)")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 365 * 86400}

_MATCHER_RE = re.compile(r'(\w+)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"')


def _parse_duration_seconds(text: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    matches = _DURATION_RE.findall(text)
    if not matches:
        return None
    if "".join(f"{n}{u}" for n, u in matches) != text:
        return None  # trailing junk after the last recognised unit
    total = sum(int(n) * _UNIT_SECONDS[u] for n, u in matches)
    return int(total)


def _is_truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _selector_matches(selector: str, labels: dict[str, str]) -> bool:
    inner = selector.strip()
    if inner.startswith("{") and inner.endswith("}"):
        inner = inner[1:-1]
    matchers = _MATCHER_RE.findall(inner)
    if not matchers:
        return False  # an empty/unparseable selector is never a silent wildcard
    for label, op, raw_value in matchers:
        value = raw_value.replace('\\"', '"').replace("\\\\", "\\")
        # Prometheus/Loki label-matcher semantics: a label absent from the
        # series is equivalent to that label being present with the value
        # "" — NOT "this matcher can't apply". A negative matcher like
        # {container!="foo"} legitimately matches a query that carries no
        # container label at all (an `actual is None -> no match` version
        # would miss this, silently falling through to a global that may be
        # longer — an over-claim).
        actual = labels.get(label, "")
        try:
            if op == "=" and actual != value:
                return False
            if op == "!=" and actual == value:
                return False
            if op == "=~" and re.fullmatch(value, actual) is None:
                return False
            if op == "!~" and re.fullmatch(value, actual) is not None:
                return False
        except re.error:
            return False  # a broken regex in the deployed config never matches
    return True


def resolve_retention_window(config_yaml: str, labels: dict[str, str]) -> RetentionWindow:  # noqa: C901, PLR0912
    """Derive the retention window applicable to ``labels`` from Loki's own
    runtime config text (plan condition 1: evaluate the match for real,
    never just read the global)."""
    try:
        config = yaml.safe_load(config_yaml)
    except yaml.YAMLError:
        return RetentionWindow(known=False, seconds=None, reason="unparseable")
    if not isinstance(config, dict):
        return RetentionWindow(known=False, seconds=None, reason="unparseable")

    compactor = config.get("compactor")
    enabled = compactor.get("retention_enabled") if isinstance(compactor, dict) else None
    if not _is_truthy(enabled):
        # Configured but not enforced is not a ceiling (condition 2a).
        return RetentionWindow(known=False, seconds=None, reason="not-enforced")

    limits = config.get("limits_config")
    if not isinstance(limits, dict):
        return RetentionWindow(known=False, seconds=None, reason="unparseable")

    # Collect every matching, parseable rule as (priority, seconds). Loki
    # resolves an equal-priority tie by taking the
    # SHORTER period, not "whichever rule was encountered first" (an
    # over-claim risk the same direction #530 exists to prevent). So this
    # can't be a running "best so far" comparison; it needs every matching
    # rule in the top priority tier before it can pick the shortest.
    matches: list[tuple[int, int]] = []
    for rule in limits.get("retention_stream") or []:
        if not isinstance(rule, dict):
            continue
        selector = rule.get("selector")
        period = rule.get("period")
        if not isinstance(selector, str) or not isinstance(period, str):
            continue
        if not _selector_matches(selector, labels):
            continue
        seconds = _parse_duration_seconds(period)
        if seconds is None or seconds <= 0:
            continue  # an unparseable per-stream period never silently wins
        try:
            priority = int(rule.get("priority", 1))
        except (TypeError, ValueError):
            priority = 1
        matches.append((priority, seconds))

    if matches:
        top_priority = max(priority for priority, _ in matches)
        seconds = min(secs for priority, secs in matches if priority == top_priority)
        return RetentionWindow(known=True, seconds=seconds, reason="")

    period_text = limits.get("retention_period")
    if not isinstance(period_text, str) or not period_text.strip():
        return RetentionWindow(known=False, seconds=None, reason="unparseable")

    seconds = _parse_duration_seconds(period_text)
    if seconds is None or seconds <= 0:
        return RetentionWindow(known=False, seconds=None, reason="unparseable")
    return RetentionWindow(known=True, seconds=seconds, reason="")


def _fetch_retention_window(*, loki_url: str, timeout: float) -> RetentionWindow:
    try:
        raw = loki.raw_runtime_config(url=loki_url, timeout=timeout)
    except loki.LokiAPIError:
        return RetentionWindow(known=False, seconds=None, reason="unavailable")
    except Exception:
        return RetentionWindow(known=False, seconds=None, reason="unavailable")
    return resolve_retention_window(raw, _QUERY_LABELS)


# ----------------------------------------------------------------------
# Class membership — the closed table from plan §7 AC 5a. A record class
# absent here fails closed: `classify_record` returns None and the row is
# dropped, never defaulted into covered.
# ----------------------------------------------------------------------

COVERED = "covered"
EXCLUDED_ACCESS = "excluded-access"
EXCLUDED_SCOPE = "excluded-scope"

_GATE_OPERATOR = "operator"
_GATE_MEDIA_WORKLOADS = "media-workloads"
_GATE_ADMIN = "admin"

_CLASS_INFO = {
    "deploy": {"status": COVERED, "gate": _GATE_OPERATOR},
    "teardown": {"status": COVERED, "gate": _GATE_OPERATOR},
    "switch-source": {"status": COVERED, "gate": _GATE_MEDIA_WORKLOADS},
    "auto-rollback": {"status": COVERED, "gate": _GATE_OPERATOR},
    "acknowledge": {"status": COVERED, "gate": _GATE_ADMIN},
    "finalise-purge": {"status": EXCLUDED_ACCESS, "gate": None},
    "launch": {"status": EXCLUDED_SCOPE, "gate": None},
    "verify-drain": {"status": EXCLUDED_SCOPE, "gate": None},
    # operator-initiated only — the auto-triggered kind is split out below.
    "rollback": {"status": EXCLUDED_SCOPE, "gate": None},
}

_AUTO_ROLLBACK_ACTOR = "system:auto-rollback"

# dmfdeploy/dmfdeploy#419: the actor literal main.py's own
# `_audit_watch_terminal` emits its terminal-outcome join records under —
# must exactly match that copy (this module is read-path only and
# deliberately not import-coupled to main.py, the same layering
# `_AUTO_ROLLBACK_ACTOR` above already has). classify_record() below never
# gives this actor its own row: these records exist purely to be joined
# onto the dispatch row they correlate to (see list_audit_events'
# `terminal_by_request_id`), never rendered standalone.
_JOB_WATCH_ACTOR = "system:job-watch"

# The outcome token of main.py's _audit_job_attached record: "this request's
# watcher attached to job N". Carries a job id, never a result, so it must not
# enter the terminal join.
_JOB_ATTACHED_OUTCOME = "job-attached"

# What the lane discloses as excluded (plan §7 AC 5), the two reasons kept
# distinct: `finalise-purge` is out because rendering it would WIDEN access
# (its live surface is tenant-scoped, this lane is not); the other three are
# out because this lane cannot render them meaningfully this round — a
# scope decision, reversible, nothing to do with access.
EXCLUDED_DISCLOSURE = (
    {"class": "finalise-purge", "reason": "access"},
    {"class": "launch", "reason": "scope"},
    {"class": "verify-drain", "reason": "scope"},
    {"class": "rollback", "reason": "scope"},
)


def classify_record(action: str, actor: str, role: str) -> str | None:
    """Map a parsed row's (action, actor, role) to a closed class key, or
    None if the action is unrecognised. `rollback` splits by actor+role
    BEFORE the table lookup — auto-rollback answers to its parent
    deploy's gate; an operator-initiated rollback is excluded regardless
    of who ran it.

    dmfdeploy/dmfdeploy#419: a job-watch terminal-outcome join record
    (actor == _JOB_WATCH_ACTOR AND role == "system") is checked first,
    before either the rollback split or the table lookup, and always
    returns None — it is never its own row (see this module's own
    comment on `_JOB_WATCH_ACTOR` and `list_audit_events`'
    `terminal_by_request_id` join).

    `actor` ALONE is not enough for both
    checks below — `actor` is main.py's `_audit_awx_write` writing
    `user.subject` (an unvalidated IdP claim) verbatim, so a real user
    whose subject happens to collide with a reserved literal would
    otherwise have their own genuine row silently reclassified (dropped
    outright, for job-watch; misclassified into `auto-rollback`'s wider
    audience, for rollback). `role` closes that: `user.role` can never be
    "system" for any request-driven line (security.current_role() only
    ever returns viewer/operator/engineer/admin — see that function's own
    ROLE_ORDER), so requiring role == "system" alongside the actor
    literal closes that specific gap rather than layering a second
    heuristic on top of the first.

    This still depends on the session cookie's
    own integrity — `role` reaches here only via whatever Starlette's
    signed session carried, so the property above holds only for as long
    as that signing actually resists tampering end to end. Not this
    function's concern to verify, and not this fix's to harden further.
    """
    if actor == _JOB_WATCH_ACTOR and role == "system":
        return None
    if action == "rollback":
        return "auto-rollback" if actor == _AUTO_ROLLBACK_ACTOR and role == "system" else "rollback"
    if action in _CLASS_INFO:
        return action
    return None


def user_passes_gate(cls: str, *, role: str, groups: tuple[str, ...]) -> bool:
    """Per-class authorization (plan §4.3) — the SAME predicate the class's
    own live endpoint uses, applied here after parse, never by widening the
    Loki selector."""
    gate = _CLASS_INFO[cls]["gate"]
    if gate == _GATE_OPERATOR:
        return role_at_least(role, "operator")
    if gate == _GATE_ADMIN:
        return role_at_least(role, "admin")
    if gate == _GATE_MEDIA_WORKLOADS:
        return role_at_least(role, "engineer") or MEDIA_ENGINEERS_GROUP in groups
    return False  # excluded classes have no gate; never rendered to anyone


# ----------------------------------------------------------------------
# Outcome — per-action semantics (plan §4.4), then the disclosure split
# (plan §4.5): raw system-error strings never render at default.
# ----------------------------------------------------------------------

_AWX_ERROR_PREFIX = "awx-error:"

# ALLOWLIST, not a denylist — an earlier version of this
# function named the refusal tokens it knew about and treated everything
# else as acceptance. main.py emits FAR more refusal tokens than that list
# named (already-active-other-run, ambiguous-lifecycle-jt, capacity-
# override, confirmation-mismatch, conflict-active-job, entry-not-found,
# invalid-run-id, jt-not-registered, no-job-template, not-purgeable, ... —
# the actual count keeps growing every time a new precondition is added),
# so a denylist silently rendered every one of those as "in flight": the
# lane claiming a thing was still running when it had already, terminally,
# refused. The acceptance vocabulary is the opposite shape — small, stable,
# and fully enumerable from main.py's own `_audit_awx_write(...,
# outcome=...)` call sites, because it names successful DISPATCH/REATTACH
# paths, not every way a precondition can fail. A refusal token added next
# month is terminal automatically; an acceptance token added next month
# needs a one-line addition here, which is the safer failure direction.
#
# "dispatched"/"launched" — the job started (async task-spawn / sync
# launch). "reattached" — get_or_create found an existing op and returned
# it without spawning a new task; the earlier request's dispatch is still
# genuinely running. "already-active" — the sync flow's own idempotency
# guard found an in-flight AWX job and reattached _track_sync_reattach to
# it (same in-flight reality, different code path). "auto-triggered"/
# "already-in-progress" — auto-rollback-specific acceptance shapes (the
# rollback either freshly dispatched or an existing one already covers it;
# either way something is genuinely in flight). "already-active-other-run"
# is DELIBERATELY excluded: it is rollback's identity-mismatch REFUSAL (a
# DIFFERENT run's job was found, so this run's rollback did not dispatch —
# main.py:5315, a 409) and must render failed, not in flight — this was
# the concrete case that proved the old denylist wrong.
#
# "capacity-skipped"/"capacity-override" (deploy only; an early version of the allowlist missed these two) — both are
# L3-preflight outcomes where the run PROCEEDS regardless: `l3.enabled is
# False` skips the tier and continues (main.py:485-490, docstring: "Skips
# with an audited capacity-skipped outcome"), and an operator override
# continues into dispatch by definition (main.py:553-588, docstring: "the
# run proceeds anyway"). Both are followed by a real dispatch further down
# the same request, so treating them as terminal was the exact inverse
# defect the allowlist inversion (F3) was fixing — a SUCCESSFUL deploy
# preflight rendering as a failed action. Verified against the two
# call sites directly, not assumed from the token names. See
# tests/test_audit_events_outcome_completeness.py for the mechanical
# guard that is meant to catch the NEXT one of these before it ships,
# instead of trusting this list to stay complete by inspection.
_ACCEPTANCE_OUTCOMES: dict[str, frozenset[str]] = {
    "deploy": frozenset({
        "dispatched", "launched", "reattached", "already-active",
        "capacity-skipped", "capacity-override",
    }),
    "teardown": frozenset({"dispatched", "launched", "reattached", "already-active"}),
    "rollback": frozenset({
        "dispatched", "launched", "reattached", "already-active",
        "auto-triggered", "already-in-progress",
    }),
    "finalise-purge": frozenset({"dispatched", "reattached"}),
}

# The subset of deploy/teardown's own acceptance
# vocabulary that means "a job was actually dispatched/launched/reattached
# to" — as opposed to "an L3 preflight decision was made and the run
# proceeds" (capacity-skipped/capacity-override, deploy-only). Both kinds
# resolve to the SAME 'in_flight' state via _ACCEPTANCE_OUTCOMES above
# (correct — both really are non-terminal acceptances), but only a row
# carrying one of THESE tokens is the actual dispatch record a watcher
# could ever be attached to; a preflight row shares its request_id with
# that later dispatch line (main.py's _l3_preflight, e.g. capacity-skipped
# at main.py:485-490) but is never itself watched. list_audit_events'
# terminal join is restricted to this set for exactly that reason — see
# its own comment for what happens without the restriction.
_DISPATCH_OUTCOME_TOKENS = frozenset({"dispatched", "launched", "reattached", "already-active"})

# The subset of _DISPATCH_OUTCOME_TOKENS
# that means "an EXISTING operation was found" (reattached, already-active)
# rather than "a new one was just created" (dispatched, launched) — a row
# carrying one of these can only ever join to its terminal outcome if it
# ALSO carries a linked_request_id pointing at that existing operation's
# own stable identity (see list_audit_events' own run_id resolution).
# main.py's _audit_awx_write needs this SAME vocabulary, write-side, to
# refuse writing such a row without the link — DERIVED as a subset here,
# never redefined independently in main.py, so the two can never drift
# apart the way the missing-link bug itself has now been found twice
# (reattached, already-active) by enumerating this
# wrong: by call site, not by what the OUTCOME TOKEN itself means.
REFERENCES_EXISTING_OPERATION_TOKENS = _DISPATCH_OUTCOME_TOKENS - frozenset({"dispatched", "launched"})


def resolve_outcome_state(action: str, outcome: str) -> str:
    """'in_flight' | 'succeeded' | 'failed' | 'unknown', per plan §4.4's table.

    'unknown' is a THIRD case, never a member of "an unenumerated token is
    terminal" — that rule stays exactly as it was (F3) for any REAL, non-blank token. A blank outcome is
    different in kind: it means the record's outcome field is blank on an
    otherwise complete, parseable line.
    dmfdeploy/dmfdeploy#553: NOT a truncated/corrupted line — that fails
    one of _parse_new_format_line's required-quoted-field checks and is
    dropped by the caller (`if fields is None: continue`) before this
    function ever runs; only a line that parses in full, with an
    explicitly empty outcome= value, reaches here. "Not proven in flight"
    is NOT "the action failed"; rendering a lost outcome as a definite
    failure would be this lane claiming knowledge it does not have, the
    same defect this whole round exists to remove, just with the
    opposite sign. So this check runs FIRST, before either the
    switch-source or the acceptance-allowlist branch, and neither of
    those ever sees a blank outcome.

    switch-source is the one class with a real verdict — "active" is its
    only success value (same allowlist principle: enumerate the known-good
    shape, not the unbounded space of failure codes). Every other watched
    action is acceptance-only, and ONLY a recognised acceptance token means
    "in flight" — everything else REAL, known refusal or not, is terminal.
    """
    if not outcome:
        return "unknown"
    if action == "switch-source":
        return "succeeded" if outcome == "active" else "failed"
    if action == "acknowledge":
        return "succeeded" if outcome.startswith("acknowledged:") else "failed"
    acceptance = _ACCEPTANCE_OUTCOMES.get(action)
    if acceptance is not None:
        return "in_flight" if outcome in acceptance else "failed"
    return "failed"  # not a recognised watched action; fail safe, not a crash


_OUTCOME_COPY = {
    "facility-busy": {
        "headline": "Another operation is already using this facility",
        "meaning": "The action could not proceed because a conflicting operation on the same facility is still running.",
        "next_step": "Wait for the in-progress operation to finish, then try again.",
    },
    "awx-not-configured": {
        "headline": "Automation is not connected",
        "meaning": "The console has no working connection to the automation engine, so nothing was dispatched.",
        "next_step": "Contact a system engineer to check the automation engine connection.",
    },
    "template-not-found": {
        "headline": "The automation template could not be found",
        "meaning": "The action refers to an automation template that does not exist or was removed.",
        "next_step": "Contact a system engineer to confirm the catalog and its automation templates are in sync.",
    },
    "capacity-denied": {
        "headline": "Not enough capacity for this action",
        "meaning": "The facility did not have the headroom this action required.",
        "next_step": "Free up capacity, or contact a system engineer, before retrying.",
    },
}

_AWX_ERROR_COPY = {
    "headline": "The automation engine reported an error",
    "meaning": "The action did not complete because the automation engine itself returned an error.",
    "next_step": "Contact a system engineer with the request id below.",
}

_UNRECOGNISED_FAILURE_COPY = {
    "headline": "The action did not complete",
    "meaning": "The action failed. This lane does not yet have specific guidance for the reason recorded.",
    "next_step": "Contact a system engineer with the request id below.",
}

# An honest THIRD answer, never collapsed into the
# failure copy above — "we could not read this record's outcome" is not
# "this record's action failed".
_UNKNOWN_OUTCOME_COPY = {
    "headline": "Outcome unknown",
    "meaning": "This action's outcome could not be read from the record — it may have succeeded, failed, or still be in progress.",
    "next_step": "If this persists, contact a system engineer with the request id below.",
}


def _describe_failure(outcome: str) -> dict[str, str]:
    if outcome in _OUTCOME_COPY:
        return _OUTCOME_COPY[outcome]
    if outcome.startswith(_AWX_ERROR_PREFIX):
        return _AWX_ERROR_COPY
    # Anything else — including switch-source's own spec-locked SwitchStatus
    # failure codes — falls here: honest and generic, never the raw string,
    # never invented detail this plan didn't specify (plan §4.5).
    return _UNRECOGNISED_FAILURE_COPY


def build_outcome(action: str, outcome: str) -> dict[str, object]:
    state = resolve_outcome_state(action, outcome)
    if state == "unknown":
        return {
            "state": "unknown",
            "headline": _UNKNOWN_OUTCOME_COPY["headline"],
            "meaning": _UNKNOWN_OUTCOME_COPY["meaning"],
            "next_step": _UNKNOWN_OUTCOME_COPY["next_step"],
            "detail": outcome,  # always "" for this state; carried for shape uniformity
        }
    if state != "failed":
        return {"state": state, "detail": outcome}
    copy = _describe_failure(outcome)
    return {
        "state": "failed",
        "headline": copy["headline"],
        "meaning": copy["meaning"],
        "next_step": copy["next_step"],
        # Raw token, carried on the SAME record (Art. 1: one truth, two
        # resolutions) — the frontend renders this only at expert level,
        # never at default (plan §4.5, AC 2a).
        "detail": outcome,
    }


# ----------------------------------------------------------------------
# Terminal-outcome join (dmfdeploy/dmfdeploy#419/#554) — a SECOND record,
# written from main.py's `_watch_job_operation` once a watched deploy/
# teardown op reaches its own terminal state, resolved onto the matching
# dispatch row (never rendered as a row of its own — see classify_record's
# `_JOB_WATCH_ACTOR` short-circuit and `list_audit_events`'
# `terminal_by_request_id`). This is what turns "Deploy dispatched for X"
# into "Deploy succeeded/failed for X", and — for the watcher's own give-up
# paths (TTL timeout, lost `get_job` calls, an unexpected crash) — into
# "outcome unknown" rather than leaving the row to silently keep reading
# its dispatch-time acceptance token forever.
#
# `outcome=` on this record carries the OperationState value the watcher
# actually reached, optionally suffixed `:<l3_outcome>` — see
# `_audit_watch_terminal`'s own docstring for why the compound token stays
# safe as a plain field. Every state the deploy/teardown/(auto-)rollback
# branches of `_watch_job_operation` can actually reach is mapped:
# RUN_COMPLETE, RUN_FAILED, FAILED_ROLLBACK_REQUIRED (deploy's own
# confirmed-mutation-failure state), ROLLBACK_INCOMPLETE (#560 —
# a ROLLBACK op's own fail-closed dirty terminal, operations.py's
# OperationState docstring puts it in the SAME "confirmed, not merely
# unobserved" category FAILED_ROLLBACK_REQUIRED is already in here — the
# AWX job terminalized and the console has a definite, if unwelcome,
# answer; WP4's drain-verification follow-up may later REPLACE this join
# with a newer run_complete one if it confirms the surfaces actually
# drained, but absent that promotion the original failed reading must
# stick, never soften to 'unknown'), and RUN_STATUS_UNKNOWN (a give-up
# path — genuinely never observed, the one case that IS honestly
# 'unknown'). Any OTHER token — a future state this mapping hasn't been
# extended for, or a malformed/empty one — resolves to 'unknown', the
# same fail-closed-to-honest-doubt posture as a blank dispatch outcome
# (never a guessed success or a guessed failure).
_TERMINAL_STATE_RESULT: dict[str, str] = {
    "run_complete": "succeeded",
    "run_failed": "failed",
    "failed_rollback_required": "failed",
    "rollback_incomplete": "failed",
    "run_status_unknown": "unknown",
}

_JOB_TERMINAL_FAILURE_COPY = {
    "headline": "The automation job did not finish successfully",
    "meaning": "The action was dispatched and the automation job ran to a terminal state, but it did not complete successfully.",
    "next_step": "Check Activity → Jobs or the automation engine for details, or contact a system engineer.",
}


def _unknown_outcome() -> dict[str, object]:
    """The shared 'unknown' outcome-dict shape — factored out so every
    caller that reaches this verdict (a blank dispatch outcome in
    `build_outcome`, an unresolved/unrecognised terminal join in
    `build_terminal_join_outcome`, and a stale never-joined dispatch row
    in `_age_stale_in_flight` below) renders byte-identical copy, never
    three independently-drifting near-duplicates of the same sentence."""
    return {
        "state": "unknown",
        "headline": _UNKNOWN_OUTCOME_COPY["headline"],
        "meaning": _UNKNOWN_OUTCOME_COPY["meaning"],
        "next_step": _UNKNOWN_OUTCOME_COPY["next_step"],
        "detail": "",  # shape uniformity, same convention as build_outcome's own unknown branch
    }


def _not_recorded_outcome(job_id: str) -> dict[str, object]:
    """What the log shows for a dispatch older than this process with no
    outcome: only that none was recorded. It does not say why (a restart, or
    another console still watching) or what the job is doing, so the copy
    claims neither."""
    if job_id:
        meaning = (
            f"The console has no record of automation job {job_id} finishing. "
            "The job may have succeeded, failed or still be running."
        )
    else:
        # The dispatch line is written before AWX wakes, so with no attach
        # record there is no evidence a job ever started.
        meaning = (
            "The console has no record of this request finishing. An "
            "automation job may not have started, or may have run without "
            "the console recording it."
        )
    return {
        "state": "unknown",
        "headline": "Outcome not recorded",
        "meaning": meaning,
        "next_step": "Check the workload's current state before you try again.",
        "detail": "",
    }


def build_terminal_join_outcome(raw_outcome: str) -> dict[str, object]:
    """Resolve a terminal-outcome join record's own `outcome=` field
    (`_audit_watch_terminal`'s compound `<state>[:<l3_outcome>]` token)
    into the SAME outcome-dict shape `build_outcome` produces — this is
    what `list_audit_events` substitutes onto a dispatch row once a join
    record exists for it, in place of that row's own dispatch-time
    `build_outcome` result.
    """
    state_token, _, l3_part = raw_outcome.partition(":")
    result = _TERMINAL_STATE_RESULT.get(state_token, "unknown")
    if result == "unknown":
        return _unknown_outcome()
    if result == "succeeded":
        return {"state": "succeeded", "detail": state_token}
    return {
        "state": "failed",
        "headline": _JOB_TERMINAL_FAILURE_COPY["headline"],
        "meaning": _JOB_TERMINAL_FAILURE_COPY["meaning"],
        "next_step": _JOB_TERMINAL_FAILURE_COPY["next_step"],
        # The launcher-side marker when one was fetched, else the bare
        # state token — expert-level detail only, same convention as
        # build_outcome's own failed branch.
        "detail": l3_part or state_token,
    }


# ----------------------------------------------------------------------
# Staleness bound (dmfdeploy/dmfdeploy#419): a
# dispatch row with NO terminal join at all is not always the console-
# restart-lost-the-watch gap the panel's explainer discloses — most of
# the time it just means the watcher hasn't finished yet. Left unbounded,
# though, `resolve_outcome_state` returns 'in_flight' FOREVER once no
# join ever arrives (a lost/crashed/cancelled watcher included — from
# this read path's point of view those are indistinguishable from a
# genuinely still-running job, and none of them ever writes a join
# record), which is exactly the "never silently keep reading dispatched
# as though that were an ending" failure it prevents.
#
# The bound reused here is `OperationStore.ttl_seconds` — main.py's own
# watcher gives up (TTL timeout) once an op has run this long, so NO
# watcher can still be genuinely attached to a row older than that,
# regardless of why its own terminal write never arrived. Passed in by
# the caller (main.py reads it off the live `app.state.operations`
# instance, never a second hardcoded copy of the same number) rather than
# hardcoded here, so this module never needs its own idea of what that
# bound is.
def _age_stale_in_flight(
    outcome: dict[str, object], ts_ns_str: str, now_ns: int, max_in_flight_age_seconds: int | None,
) -> dict[str, object]:
    """Downgrade an 'in_flight' outcome to the honest 'unknown' shape once
    its own row is older than `max_in_flight_age_seconds` — every other
    outcome (including a join-resolved one) passes through unchanged.
    `max_in_flight_age_seconds=None` (or an unparseable row timestamp,
    which should never happen for a row that already parsed successfully
    but is not trusted to age anything it cannot prove) disables aging
    entirely, never ages a row it cannot actually measure.
    """
    if outcome.get("state") != "in_flight" or max_in_flight_age_seconds is None:
        return outcome
    try:
        row_ns = int(ts_ns_str)
    except (TypeError, ValueError):
        return outcome
    age_seconds = (now_ns - row_ns) / 1_000_000_000
    if age_seconds <= max_in_flight_age_seconds:
        return outcome
    return _unknown_outcome()


def _older_than_this_process(
    outcome: dict[str, object], ts_ns_str: str, process_started_ns: int | None,
) -> bool:
    """True for an 'in_flight' row older than this process. Its watcher, if
    any, is not one this process started, so this reader cannot vouch for it. An
    unparseable timestamp proves nothing, so it is never treated as old."""
    if outcome.get("state") != "in_flight" or process_started_ns is None:
        return False
    try:
        return int(ts_ns_str) < process_started_ns
    except (TypeError, ValueError):
        return False


# ----------------------------------------------------------------------
# Orchestration.
# ----------------------------------------------------------------------

def _iso(ts_ns_str: str) -> str:
    try:
        return datetime.fromtimestamp(int(ts_ns_str) / 1_000_000_000, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def list_audit_events(  # noqa: C901, PLR0912, PLR0913, PLR0915
    *,
    loki_url: str,
    loki_configured: bool,
    role: str,
    groups: tuple[str, ...],
    now_ns: int | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    max_in_flight_age_seconds: int | None = None,
    process_started_ns: int | None = None,
) -> dict[str, object]:
    """The full read: retention window, bounded query, parse, gate, shape.

    Always returns a well-formed 200-shaped payload (never raises) — the
    caller (main.py's endpoint) wraps this directly. `reason` distinguishes
    a genuine empty history from "we could not ask" (plan AC 7); `window`
    is a separate, independently-failing axis (plan condition 2).

    `max_in_flight_age_seconds` (dmfdeploy/dmfdeploy#419):
    the caller's own watcher-give-up bound (main.py reads
    `app.state.operations.ttl_seconds`) — a deploy/teardown row with no
    terminal join, older than this, ages from 'in_flight' into the honest
    'unknown' rather than claiming to still be watched forever. See
    `_age_stale_in_flight`. `None` (the default) disables aging — every
    existing caller/test that doesn't pass it keeps today's behavior.

    `process_started_ns`: when this console process started. A deploy/
    teardown dispatch row with no outcome that was written before it may have
    lost its watcher with a previous process, so it reads "outcome not
    recorded" at once instead of waiting out the age bound. That wording is
    true whether the watcher died or another console is still running it: a
    terminal record written later replaces it. Derived on every read, never
    written. `None` (the default) disables the check.
    """
    if now_ns is None:
        now_ns = time.time_ns()

    if not loki_configured:
        return {
            "reason": "loki-unconfigured",
            "window": {"known": False, "seconds": None, "reason": "unavailable"},
            "capped": False,
            "excluded": list(EXCLUDED_DISCLOSURE),
            "events": [],
        }

    window = _fetch_retention_window(loki_url=loki_url, timeout=timeout)
    range_seconds = window.seconds if window.known else _QUERY_RANGE_CEILING_SECONDS
    start_ns = now_ns - range_seconds * 1_000_000_000
    window_payload = {"known": window.known, "seconds": window.seconds, "reason": window.reason}

    try:
        raw_results = loki.query_range(
            url=loki_url,
            selector=_SELECTOR,
            start_ns=start_ns,
            end_ns=now_ns,
            limit=_MAX_RESULT_LINES,
            timeout=timeout,
        )
    except Exception:
        return {
            "reason": "loki-unreachable",
            "window": window_payload,
            "capped": False,
            "excluded": list(EXCLUDED_DISCLOSURE),
            "events": [],
        }

    rows: list[tuple[str, dict[str, str]]] = []
    total_lines = 0
    for stream in raw_results:
        for entry in stream.get("values", []):
            total_lines += 1
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                continue
            ts_ns_str, line = entry
            fields = parse_awx_write_line(line)
            if fields is None:
                continue  # AC 5b: fails to parse -> excluded, not defaulted in
            rows.append((ts_ns_str, fields))

    rows.sort(key=lambda row: row[0], reverse=True)  # newest first, merged across streams

    # A bound that binds must be disclosed, not just
    # applied silently. Two ways this read can be less than exhaustive
    # without LOOKING like it: (1) the window derivation failed, so the
    # query actually ran against the technical ceiling
    # (_QUERY_RANGE_CEILING_SECONDS) instead of a real retention window —
    # there could be real history further back the ceiling never reached;
    # (2) the raw result count hit _MAX_RESULT_LINES, meaning Loki's own
    # limit may have truncated real rows before this function ever saw
    # them. Either way, a response that renders as an ordinary, complete
    # 200 would be exactly the untrue "coverage" claim #530 exists to
    # remove — so both fold into one explicit signal the caller must
    # disclose, distinct from a genuinely exhaustive empty/non-empty read.
    capped = (not window.known) or (total_lines >= _MAX_RESULT_LINES)

    # Structured join map (request_id -> workload), built from PARSED
    # fields only — never a raw-text search. This is what makes the join
    # immune to the `linked_request_id=<id>` / `request_id=<id>` substring
    # trap (plan §4.2): the lookup key below is a cleanly parsed field
    # value, matched by exact equality against other cleanly parsed values,
    # never a substring search over raw log text.
    workload_by_request_id: dict[str, str] = {
        fields["request_id"]: fields["workload"]
        for _ts, fields in rows
        if fields.get("workload") and fields.get("request_id")
    }

    # dmfdeploy/dmfdeploy#419/#554: the terminal-outcome join, same
    # structured-field-only discipline as workload_by_request_id above —
    # never a raw-text search. Keyed by `linked_request_id` (the ORIGINAL
    # dispatch's own request_id), sourced from `system:job-watch` records
    # only (classify_record already drops these from `events` itself; this
    # is the ONE place their content is actually used). `rows` is already
    # sorted newest-first, so "first seen for this key wins" keeps the
    # most recent terminal write should more than one ever exist for the
    # same dispatch (not expected in practice — a watcher runs once per
    # op — but cheap to make correct rather than assumed).
    #
    # Actor alone is a forgeable field (main.py's
    # _audit_awx_write writes it straight from user.subject) — a real
    # user's own genuine deploy/teardown row could otherwise get pulled
    # into this join source. role == "system" is what closes that gap
    # (see classify_record's own docstring for why, and its
    # caveat on what this still depends on); requiring both here is what
    # keeps a user-authored row out of this map, not just out of `events`
    # directly.
    terminal_by_request_id: dict[str, dict[str, str]] = {}
    job_by_request_id: dict[str, str] = {}
    for _ts, fields in rows:
        if fields.get("actor") != _JOB_WATCH_ACTOR or fields.get("role") != "system":
            continue
        linked = fields.get("linked_request_id", "")
        if not linked:
            continue
        if fields.get("outcome") == _JOB_ATTACHED_OUTCOME:
            # Names the job; says nothing about how it ended.
            if fields.get("job_id") and linked not in job_by_request_id:
                job_by_request_id[linked] = fields["job_id"]
            continue
        if linked in terminal_by_request_id:
            continue
        terminal_by_request_id[linked] = fields

    # A retry after a restart attaches a second request to the SAME AWX job
    # (the first request's watcher is gone). The job's result belongs to both,
    # so key each terminal record by (action, job): the first request, which
    # has no terminal record of its own, can then find it. The job id is
    # AWX's own identity for the job, so this link is exact, never a guess.
    terminal_by_job: dict[tuple[str, str], dict[str, str]] = {}
    for linked, terminal in terminal_by_request_id.items():
        job = job_by_request_id.get(linked)
        if job:
            terminal_by_job.setdefault((terminal.get("action", ""), job), terminal)

    events: list[dict[str, object]] = []
    for ts_ns_str, fields in rows:
        action = fields.get("action", "")
        actor = fields.get("actor", "")
        # `record_role` (this ROW's own parsed role= field) — deliberately
        # NOT named `role`, which already means this FUNCTION's own
        # requesting-user role parameter two lines below (user_passes_gate).
        # classify_record needs the record's role
        # too now, to distinguish a genuine system-authored line from a
        # user-authored one whose actor merely collides with a reserved
        # literal.
        record_role = fields.get("role", "")
        cls = classify_record(action, actor, record_role)
        if cls is None or _CLASS_INFO[cls]["status"] != COVERED:
            continue
        if not user_passes_gate(cls, role=role, groups=groups):
            continue

        workload = fields.get("workload") or ""
        if cls == "auto-rollback" and not workload:
            # Display-only join (plan §4.3): degrades the label, never the
            # row's presence. A missing/blank parent leaves this blank.
            workload = workload_by_request_id.get(fields.get("linked_request_id", ""), "")

        # dmfdeploy/dmfdeploy#419/#554: resolve a confirmed terminal
        # outcome onto the dispatch row it belongs to, in place of that
        # row's own dispatch-time acceptance token — the same record on
        # both Workspace and Activity → History (one derivation, not two;
        # see ActivityPanel.tsx). No (eligible) join found for this row's
        # request_id -> unchanged from before: its own dispatch-time
        # outcome, honest about not yet being confirmed.
        #
        # Keyed by request_id alone is NOT
        # enough on its own — a request_id can carry an L3 preflight's own
        # acceptance row (capacity-skipped/capacity-override, main.py's
        # _l3_preflight, e.g. main.py:485-490) sharing it with that SAME
        # request's later dispatch row. Applying the join to both (treating
        # every row as a facet of one operation) rendered one deployment as
        # DUPLICATE succeeded/failed rows and destroyed the preflight
        # row's own distinct result by overwriting it with a verdict it
        # never described. The join below additionally requires THIS
        # row's own outcome token to be a genuine dispatch-shaped
        # acceptance (_DISPATCH_OUTCOME_TOKENS) — a preflight row is never
        # eligible, no matter what its shared request_id resolves to
        # elsewhere. A refusal row is excluded the same way (its own
        # token, e.g. "facility-busy", is in neither set), on top of
        # already resolving to 'failed' in build_outcome and never having
        # a watcher attached to begin with — belt and suspenders, not a
        # behavior change.
        outcome = build_outcome(action, fields.get("outcome", ""))
        if cls in ("deploy", "teardown", "auto-rollback"):
            # request_id identifies the HTTP REQUEST
            # that wrote a given row, not the RUN the row concerns — a
            # reattach row is written by a fresh request (its own,
            # different request_id) but concerns the SAME run as the
            # original dispatch. `run_id` is that stable identity: the
            # ORIGINAL op's own request_id, which every row belonging to
            # that run can reach — the dispatch row IS it already (its own
            # request_id, no linked_request_id needed); a reattach row
            # carries it explicitly via linked_request_id (main.py's
            # reattach call sites); the terminal join's own
            # linked_request_id already points at it.
            # Resolving ALL THREE the same way is what makes
            # terminal_by_request_id (keyed by that same identity) find a
            # reattach row's terminal outcome at all — before this, a
            # reattach could never match, since its own request_id never
            # equalled anything the join map was ever keyed by.
            # An auto-rollback's link points to its failed deploy solely to
            # recover the display label. Its own watcher joins by the
            # rollback dispatch request id, unlike deploy/teardown reattach
            # rows whose link is the stable run identity.
            run_id = (
                fields.get("request_id", "")
                if cls == "auto-rollback"
                else fields.get("linked_request_id") or fields.get("request_id", "")
            )
            terminal_fields = terminal_by_request_id.get(run_id)
            # is_dispatch_row still gates on THIS
            # row's own outcome token, unchanged — resolving run_id above
            # never widens which ROWS are eligible, only which KEY a
            # genuinely-eligible row (dispatch OR reattach) looks up. A
            # preflight row's own token (capacity-skipped/-override) is
            # still never in _DISPATCH_OUTCOME_TOKENS, so it is still never
            # eligible regardless of what run_id it resolves to — the r4
            # fix stays intact.
            is_dispatch_row = (
                fields.get("outcome") in {"auto-triggered", "already-in-progress"}
                if cls == "auto-rollback"
                else fields.get("outcome") in _DISPATCH_OUTCOME_TOKENS
            )
            if terminal_fields is None and is_dispatch_row:
                run_job = job_by_request_id.get(run_id, "")
                if run_job:
                    terminal_fields = terminal_by_job.get((action, run_job))
            if terminal_fields is not None and is_dispatch_row:
                outcome = build_terminal_join_outcome(terminal_fields.get("outcome", ""))
            elif is_dispatch_row and _older_than_this_process(outcome, ts_ns_str, process_started_ns):
                outcome = _not_recorded_outcome(job_by_request_id.get(run_id, ""))
            else:
                # No ELIGIBLE join for this row —
                # age it into 'unknown' once it's provably outlived any
                # watcher that could still be attached to it. Reaches a
                # preflight row too (it can never receive the join's own
                # verdict, per the restriction above, but it can still
                # honestly age out of 'in_flight' rather than sit there
                # forever once its sibling dispatch row has long since
                # resolved — never a guessed verdict, just an honest "we
                # don't know" once nothing could still be watching it). A
                # no-op (returns `outcome` unchanged) whenever state isn't
                # 'in_flight', the bound wasn't passed, or the row hasn't
                # aged out yet.
                outcome = _age_stale_in_flight(outcome, ts_ns_str, now_ns, max_in_flight_age_seconds)

        events.append({
            "request_id": fields.get("request_id", ""),
            "class": cls,
            "action": action,
            "target": fields.get("target", ""),
            "workload": workload or None,
            "actor": actor,
            "role": fields.get("role", ""),
            "reason": fields.get("reason", ""),
            "at": _iso(ts_ns_str),
            # A single request_id can
            # legitimately carry MULTIPLE rows — e.g. an L3 preflight's
            # own capacity-skipped/capacity-override line (main.py:488,
            # :580) shares its request_id with that same request's later
            # dispatched line (main.py:4868). request_id alone is not a
            # per-ROW identity. `at_ns` is Loki's own raw nanosecond
            # timestamp string for THIS log line, unrounded — `_iso`
            # above is for display and loses precision below
            # microseconds (Python's own datetime ceiling); this is the
            # real, source-of-truth per-log identity the frontend keys
            # rows on, never used for display itself.
            "at_ns": ts_ns_str,
            "outcome": outcome,
        })

    return {
        "reason": "",
        "window": window_payload,
        "capped": capped,
        "excluded": list(EXCLUDED_DISCLOSURE),
        "events": events,
    }
