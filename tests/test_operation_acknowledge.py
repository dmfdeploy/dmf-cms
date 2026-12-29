"""POST /api/operations/{operation_id}/acknowledge (dmfdeploy/dmfdeploy#311).

An administrator lifts the facility block of one dirty operation after the
console has read its AWX job and found it finished. Each test names the
case-table row it covers.

Every refusal test asserts the same things: the status, the body ``error``,
the ``request_id``, the one audit line (read back with the Activity lane's own
parser) and that the operation is unchanged.
"""

from __future__ import annotations

import functools
import logging
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import dmf_cms.main as main
from dmf_cms import audit_events, media_workloads
from dmf_cms.awx import AWXAPIError, AWXAutoscaleError, AWXJobInfo, AWXTransportError, call_with_readiness_retry
from dmf_cms.main import create_app
from dmf_cms.operations import OperationState
from dmf_cms.settings import AWXAutoscaleSettings, AWXSettings, L3Settings, MediaTenancySettings, NetboxSettings, PrometheusSettings, Settings

# Fixtures reused from the suites that already drive these routes.
from test_finalise_purge_endpoint import SLUG as PURGE_SLUG
from test_finalise_purge_endpoint import _TENANT_A
from test_finalise_purge_endpoint import awx_spy as purge_awx_spy  # noqa: F401
from test_rollback_command import RUN_ID, awx_spy  # noqa: F401

# The deploy route reads the inventory first; these tests are about what follows.
pytestmark = pytest.mark.usefixtures("inventory_already_read")

ADMIN = ("dmf-console-admin",)
ENGINEER = ("dmf-console-engineer",)
OPERATOR = ("dmf-console-operator",)
VIEWER = ("dmf-console-viewer",)

ACK_DETAIL = "detail=operator-acknowledged"

# The decided texts (R74 TEXTS T1, T1d, T2, T2b).
T1 = "An earlier operation that was not confirmed clean blocks this action."
T1D = (
    "An administrator can acknowledge it. The console also forgets the operation when it restarts, "
    "or at its first check more than an hour after the operation last changed."
)
T2 = "Another operation is still in progress on this facility, so this action did not start. Retry after it finishes."
T2B = "Another operation blocks this facility, so this action did not start."


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


def _settings(groups=ADMIN, *, autoscale=False, awx_configured=True, tenancy=None) -> Settings:
    return Settings(
        runtime_mode="local",
        dev_login_enabled=True,
        dev_groups=groups,
        awx=AWXSettings(api_url="http://awx.test", api_token="t") if awx_configured else AWXSettings(),
        awx_autoscale=(
            AWXAutoscaleSettings(enabled=True, helper_url="http://helper.test", bearer_token="b")
            if autoscale
            else AWXAutoscaleSettings(enabled=False)
        ),
        l3=L3Settings(enabled=False, rollback_jt_name="media-rollback-run"),
        netbox=NetboxSettings(api_url="http://netbox.test", api_token="tok"),
        prometheus=PrometheusSettings(url="http://prom.test"),
        media_tenancy=tenancy if tenancy is not None else MediaTenancySettings(mode="single"),
    )


@contextmanager
def _console(groups=ADMIN, *, signed_in=True, **kwargs):
    with TestClient(create_app(settings=_settings(groups, **kwargs))) as client:
        if signed_in:
            client.get("/auth/login", follow_redirects=False)
        yield client


def _info(status: str) -> AWXJobInfo:
    return AWXJobInfo(job_id=77, status=status)


class _Awx:
    """Stands in for the wake and the job read; records what the route did."""

    def __init__(self):
        self.wakes = 0
        self.reads = 0
        self.outcome = _info("failed")  # a value, an exception to raise, or a callable
        self.wake_error: Exception | None = None
        self.on_read = None

    def wake(self, **kwargs):
        self.wakes += 1
        if self.wake_error is not None:
            raise self.wake_error

    def read(self, **kwargs):
        self.reads += 1
        if self.on_read is not None:
            self.on_read()
        outcome = self.outcome() if callable(self.outcome) else self.outcome
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def awx(monkeypatch):
    stub = _Awx()
    monkeypatch.setattr(main, "ensure_awx_awake", stub.wake)
    monkeypatch.setattr(main, "get_job_status", stub.read)
    # Same retry policy, but no real sleeping and a short deadline.
    monkeypatch.setattr(
        main, "call_with_readiness_retry",
        functools.partial(call_with_readiness_retry, sleep=lambda s: None, deadline_seconds=0.05),
    )
    return stub


@pytest.fixture
def audit(caplog):
    caplog.set_level(logging.INFO)

    def lines(action="acknowledge"):
        parsed = []
        for record in caplog.records:
            if record.name != "dmf_cms.audit":
                continue
            line = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s").format(record)
            fields = audit_events.parse_awx_write_line(line)
            if fields is not None and fields["action"] == action:
                parsed.append(fields)
        return parsed

    return lines


def _dirty(client, state=OperationState.FAILED_ROLLBACK_REQUIRED, *, job_id=77, action="deploy", target="other-key"):
    ops = client.app.state.operations
    op = ops.create(action, target, request_id="e" * 32)
    ops.update(op.operation_id, state=state, job_id=job_id, error="job-failed")
    return op


def _ack(client, operation_id, reason="checked by hand"):
    return client.post(f"/api/operations/{operation_id}/acknowledge", json={"reason": reason})


def _now(client, op):
    return client.app.state.operations.get(op.operation_id)


def _assert_refused(client, audit, resp, *, status, error, op, outcome):
    """One refusal, checked end to end; ``outcome`` None means no audit line."""
    before = op.to_dict() if op is not None else None
    body = resp.json()
    assert resp.status_code == status, resp.text
    assert body["error"] == error
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    lines = audit()
    if outcome is None:
        assert lines == []
    else:
        assert len(lines) == 1
        assert lines[0]["outcome"] == outcome
        assert lines[0]["request_id"] == body["request_id"]
        assert lines[0]["target"] == (op.operation_id if op is not None else lines[0]["target"])
    return before


def _unchanged(client, op, before):
    after = _now(client, op)
    assert after is not None and after.to_dict() == before


# ---------------------------------------------------------------------------
# The success path: rows 1, 2, 3, 18, 25, 26
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "job_status"),
    [
        (OperationState.FAILED_ROLLBACK_REQUIRED, "failed"),
        (OperationState.ROLLBACK_INCOMPLETE, "failed"),
        (OperationState.RUN_STATUS_UNKNOWN, "successful"),
        (OperationState.RUN_STATUS_UNKNOWN, "canceled"),
        (OperationState.RUN_STATUS_UNKNOWN, "error"),
    ],
)
def test_rows_1_2_3_a_dirty_operation_with_a_finished_job_is_acknowledged(awx, audit, state, job_status):
    awx.outcome = _info(job_status)
    with _console() as client:
        op = _dirty(client, state)
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["operation_id"] == op.operation_id
        assert body["state"] == "run_failed"
        assert body["error"] == f"job-failed {ACK_DETAIL}"
        assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
        after = _now(client, op)
        assert after.state == OperationState.RUN_FAILED
        assert after.error == f"job-failed {ACK_DETAIL}"
        assert after.job_id == 77
    lines = audit()
    assert len(lines) == 1
    assert lines[0]["outcome"] == f"acknowledged:{state.value}"
    assert lines[0]["request_id"] == body["request_id"]


def test_row_1_a_dirty_operation_with_no_earlier_error_text_still_gets_the_detail(awx):
    with _console() as client:
        ops = client.app.state.operations
        op = ops.create("deploy", "other-key")
        ops.update(op.operation_id, state=OperationState.RUN_STATUS_UNKNOWN, job_id=77)
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 200, resp.text
        assert _now(client, op).error.strip() == ACK_DETAIL


def test_row_25_the_audit_line_field_by_field(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.ROLLBACK_INCOMPLETE)
        body = _ack(client, op.operation_id, "facility checked by hand").json()
    (line,) = audit()
    assert line["action"] == "acknowledge"
    assert line["actor"]  # the signed-in subject
    assert line["role"] == "admin"
    assert line["real_role"] == ""
    assert line["request_id"] == body["request_id"]
    assert line["reason"] == "facility checked by hand"
    assert line["target"] == op.operation_id
    assert line["outcome"] == f"acknowledged:{OperationState.ROLLBACK_INCOMPLETE.value}"


def test_rows_18_26_a_real_admin_without_view_as_succeeds_with_a_blank_real_role(awx, audit):
    with _console() as client:
        op = _dirty(client)
        assert _ack(client, op.operation_id).status_code == 200
    (line,) = audit()
    assert line["role"] == "admin"
    assert line["real_role"] == ""


# ---------------------------------------------------------------------------
# Refusals after the lookup: rows 4, 5, 6, 7, 8d
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [OperationState.RUN_COMPLETE, OperationState.RUN_FAILED, OperationState.ERROR, OperationState.RUNNING],
)
def test_row_4_an_operation_that_is_not_dirty_is_refused(awx, audit, state):
    with _console() as client:
        op = _dirty(client, state)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(client, audit, resp, status=409, error="not-dirty", op=op, outcome=f"not-dirty:{state.value}")
        _unchanged(client, op, before)
    assert awx.reads == 0


def test_row_5_an_unknown_id_is_a_404_with_a_request_id(awx, audit):
    unknown = str(uuid.uuid4())
    with _console() as client:
        resp = _ack(client, unknown)
    body = resp.json()
    assert resp.status_code == 404
    assert body["error"] == "not-found"
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    (line,) = audit()
    assert (line["outcome"], line["target"], line["request_id"]) == ("not-found", unknown, body["request_id"])


@pytest.mark.parametrize("job_status", ["running", "pending", "waiting", "new"])
def test_row_6_a_job_that_still_runs_blocks_the_acknowledge(awx, audit, job_status):
    awx.outcome = _info(job_status)
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(client, audit, resp, status=409, error="job-running", op=op, outcome="job-running:run_status_unknown")
        _unchanged(client, op, before)


@pytest.mark.parametrize(
    "failure",
    [ConnectionRefusedError("refused"), AWXAPIError(500, "boom"), TimeoutError("slow"), AWXAPIError(403, "no")],
)
def test_row_7_a_job_read_that_fails_is_unreadable(awx, audit, failure):
    awx.outcome = failure
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:run_status_unknown")
        _unchanged(client, op, before)


def test_row_7_awx_not_configured_is_unreadable(awx, audit):
    with _console(awx_configured=False) as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:run_status_unknown")
        _unchanged(client, op, before)
    assert awx.reads == 0


def test_row_7_an_operation_with_no_job_id_is_unreadable(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.FAILED_ROLLBACK_REQUIRED, job_id=None)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(
            client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:failed_rollback_required"
        )
        _unchanged(client, op, before)
    assert awx.reads == 0


@pytest.mark.parametrize("status", ["unknown", "weird", "", "SUCCESSFUL"])
def test_row_8d_a_status_outside_the_known_set_is_unreadable(awx, audit, status):
    awx.outcome = _info(status)
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:run_status_unknown")
        _unchanged(client, op, before)


# ---------------------------------------------------------------------------
# Changes while the job read waits: rows 8, 8b, 8c, 9, 9b
# ---------------------------------------------------------------------------


def test_row_8_two_acknowledges_at_once_change_the_operation_once(awx, audit):
    # Both requests must have read the operation before either compares, so
    # the job read waits on a barrier that two reads must reach.
    barrier = threading.Barrier(2, timeout=10)
    awx.on_read = barrier.wait
    results: list = []
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)

        def call():
            results.append(_ack(client, op.operation_id))

        threads = [threading.Thread(target=call) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert len(results) == 2
        by_status = {r.status_code: r for r in results}
        assert set(by_status) == {200, 409}, [r.text for r in results]
        refused = by_status[409].json()
        assert refused["error"] == "state-changed"
        assert re.fullmatch(r"[0-9a-f]{32}", refused["request_id"])
        after = _now(client, op)
        assert after.state == OperationState.RUN_FAILED
        assert after.error.count(ACK_DETAIL) == 1
    lines = {line["outcome"]: line for line in audit()}
    assert set(lines) == {"acknowledged:run_status_unknown", "state-changed:run_failed"}
    assert lines["acknowledged:run_status_unknown"]["request_id"] == by_status[200].json()["request_id"]
    assert lines["state-changed:run_failed"]["request_id"] == refused["request_id"]


def test_row_8b_a_change_from_dirty_to_dirty_during_the_read_is_state_changed(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        ops = client.app.state.operations
        awx.on_read = lambda: ops.update(op.operation_id, state=OperationState.ROLLBACK_INCOMPLETE)
        resp = _ack(client, op.operation_id)
        before = _now(client, op).to_dict()
        _assert_refused(
            client, audit, resp, status=409, error="state-changed", op=op, outcome="state-changed:rollback_incomplete"
        )
        assert before["state"] == "rollback_incomplete"
        assert ACK_DETAIL not in (before["error"] or "")


def test_row_8c_a_new_job_id_during_the_read_is_state_changed(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        ops = client.app.state.operations
        awx.on_read = lambda: ops.update(op.operation_id, job_id=88)
        resp = _ack(client, op.operation_id)
        _assert_refused(
            client, audit, resp, status=409, error="state-changed", op=op, outcome="state-changed:run_status_unknown"
        )
        after = _now(client, op)
        assert (after.state, after.job_id) == (OperationState.RUN_STATUS_UNKNOWN, 88)
        assert ACK_DETAIL not in (after.error or "")


def test_row_9_an_operation_the_one_hour_delete_already_removed_is_not_found(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        op.updated_at = datetime.now(timezone.utc) - timedelta(seconds=client.app.state.operations.ttl_seconds + 60)
        resp = _ack(client, op.operation_id)
        assert client.app.state.operations.get(op.operation_id) is None
    body = resp.json()
    assert resp.status_code == 404
    assert body["error"] == "not-found"
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    (line,) = audit()
    assert (line["outcome"], line["target"]) == ("not-found", op.operation_id)
    assert awx.reads == 0


def test_row_9b_a_delete_during_the_read_is_not_found(awx, audit):
    with _console() as client:
        op = _dirty(client, OperationState.RUN_STATUS_UNKNOWN)
        ops = client.app.state.operations

        def delete():
            with ops._lock:
                ops._operations.pop(op.operation_id)

        awx.on_read = delete
        resp = _ack(client, op.operation_id)
    body = resp.json()
    assert resp.status_code == 404
    assert body["error"] == "not-found"
    assert re.fullmatch(r"[0-9a-f]{32}", body["request_id"])
    (line,) = audit()
    assert (line["outcome"], line["target"]) == ("not-found", op.operation_id)


# ---------------------------------------------------------------------------
# Who may call: rows 14, 15, 16, 17
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("groups", [VIEWER, OPERATOR, ENGINEER])
def test_row_14_only_an_admin_may_acknowledge(awx, audit, groups):
    with _console(groups) as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 403
        assert resp.json() == {"error": "forbidden"}
        assert audit() == []
        _unchanged(client, op, before)
    # The same setup, called by an admin, goes through.
    with _console(ADMIN) as client:
        op = _dirty(client)
        assert _ack(client, op.operation_id).status_code == 200


def test_row_15_an_admin_viewing_as_engineer_is_refused_and_not_audited(awx, audit):
    with _console(ADMIN) as client:
        op = _dirty(client)
        before = op.to_dict()
        assert client.post("/api/me/view-as", json={"role": "engineer"}).status_code == 200
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 403
        assert resp.json() == {"error": "forbidden"}
        assert audit() == []
        _unchanged(client, op, before)
        # Clearing the view-as on the same session lets the same call through.
        client.delete("/api/me/view-as")
        assert _ack(client, op.operation_id).status_code == 200


def test_row_16_a_signed_out_caller_gets_401(awx, audit):
    with _console(ADMIN, signed_in=False) as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 401
        assert resp.json() == {"error": "unauthorized"}
        assert audit() == []
        _unchanged(client, op, before)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"json": {}},
        {"json": {"reason": ""}},
        {"json": {"reason": "   "}},
        {"json": {"reason": 5}},
        {"json": ["reason"]},
        {"json": "reason"},
        {"content": b"not json", "headers": {"content-type": "application/json"}},
        {},
    ],
)
def test_row_17_a_missing_or_blank_reason_is_a_400_and_not_audited(awx, audit, kwargs):
    with _console() as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = client.post(f"/api/operations/{op.operation_id}/acknowledge", **kwargs)
        assert resp.status_code == 400
        assert resp.json()["error"] == "reason-required"
        assert audit() == []
        _unchanged(client, op, before)
    assert awx.reads == 0


# ---------------------------------------------------------------------------
# The wake: W1 to W6
# ---------------------------------------------------------------------------


def test_w1_a_wake_then_a_finished_job_is_acknowledged(awx, audit):
    with _console(autoscale=True) as client:
        op = _dirty(client)
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 200, resp.text
        assert _now(client, op).state == OperationState.RUN_FAILED
    assert (awx.wakes, awx.reads) == (1, 1)
    (line,) = audit()
    assert line["outcome"] == "acknowledged:failed_rollback_required"


def test_w2_a_failed_wake_is_unreadable_and_the_job_is_never_read(awx, audit):
    awx.wake_error = AWXAutoscaleError(503, "no")
    with _console(autoscale=True) as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(
            client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:failed_rollback_required"
        )
        _unchanged(client, op, before)
    assert (awx.wakes, awx.reads) == (1, 0)


def test_w3a_the_first_read_after_the_wake_is_retried(awx, audit):
    answers = iter([AWXTransportError("reset", phase="read"), _info("failed")])
    awx.outcome = lambda: next(answers)
    with _console(autoscale=True) as client:
        op = _dirty(client)
        resp = _ack(client, op.operation_id)
        assert resp.status_code == 200, resp.text
    assert (awx.wakes, awx.reads) == (1, 2)


def test_w3b_reads_that_keep_failing_after_the_wake_are_unreadable(awx, audit):
    awx.outcome = AWXTransportError("reset", phase="read")
    with _console(autoscale=True) as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(
            client, audit, resp, status=409, error="job-unreadable", op=op, outcome="job-unreadable:failed_rollback_required"
        )
        _unchanged(client, op, before)
    assert awx.wakes == 1
    assert awx.reads >= 2


def test_w4_a_job_that_still_runs_after_the_wake_blocks_the_acknowledge(awx, audit):
    awx.outcome = _info("running")
    with _console(autoscale=True) as client:
        op = _dirty(client)
        before = op.to_dict()
        resp = _ack(client, op.operation_id)
        _assert_refused(
            client, audit, resp, status=409, error="job-running", op=op, outcome="job-running:failed_rollback_required"
        )
        _unchanged(client, op, before)
    assert awx.wakes == 1


def _plain(client, op):
    return _ack(client, op.operation_id)


def _no_reason(client, op):
    return client.post(f"/api/operations/{op.operation_id}/acknowledge", json={})


def _unknown_id(client, op):
    return _ack(client, str(uuid.uuid4()))


def _not_dirty(client, op):
    client.app.state.operations.update(op.operation_id, state=OperationState.RUN_COMPLETE)
    return _ack(client, op.operation_id)


def _no_job(client, op):
    client.app.state.operations._operations[op.operation_id].job_id = None
    return _ack(client, op.operation_id)


@pytest.mark.parametrize(
    ("call", "groups", "view_as", "status"),
    [
        (_plain, VIEWER, None, 403),
        (_plain, ENGINEER, None, 403),
        (_plain, ADMIN, "engineer", 403),
        (_no_reason, ADMIN, None, 400),
        (_unknown_id, ADMIN, None, 404),
        (_not_dirty, ADMIN, None, 409),
        (_no_job, ADMIN, None, 409),
    ],
)
def test_w5_no_wake_before_the_cheap_checks(awx, call, groups, view_as, status):
    with _console(groups, autoscale=True) as client:
        op = _dirty(client)
        if view_as:
            client.post("/api/me/view-as", json={"role": view_as})
        assert call(client, op).status_code == status
    assert awx.wakes == 0
    assert awx.reads == 0


def test_w5_positive_control_the_same_setup_as_an_admin_with_a_reason_wakes_once(awx):
    with _console(ADMIN, autoscale=True) as client:
        op = _dirty(client)
        assert _ack(client, op.operation_id).status_code == 200
    assert (awx.wakes, awx.reads) == (1, 1)


def test_w5_signed_out_does_not_wake(awx):
    with _console(ADMIN, autoscale=True, signed_in=False) as client:
        op = _dirty(client)
        assert _ack(client, op.operation_id).status_code == 401
    assert awx.wakes == 0


@pytest.mark.parametrize("job_status", ["failed", "running"])
def test_w6_with_autoscale_off_the_job_is_read_with_no_wake(awx, job_status):
    awx.outcome = _info(job_status)
    with _console(autoscale=False) as client:
        op = _dirty(client)
        resp = _ack(client, op.operation_id)
    assert resp.status_code == (200 if job_status == "failed" else 409)
    assert (awx.wakes, awx.reads) == (0, 1)


# ---------------------------------------------------------------------------
# What the acknowledge does for the block: rows 10, 11, 12, 13, 19
# ---------------------------------------------------------------------------


def _teardown(client):
    return client.post("/api/catalog/mxl-videotestsrc/teardown", json={"reason": "x"})


def _deploy(client):
    return client.post("/api/catalog/mxl-videotestsrc/deploy", json={"reason": "x"})


@pytest.mark.parametrize(("autoscale", "dispatched"), [(True, 202), (False, 200)])
@pytest.mark.parametrize("route", [_teardown, _deploy], ids=["row-10-teardown", "row-11-deploy"])
def test_rows_10_11_an_acknowledged_operation_no_longer_blocks_teardown_or_deploy(
    awx_spy, awx, audit, route, autoscale, dispatched  # noqa: F811
):
    with _console(autoscale=autoscale) as client:
        op = _dirty(client)
        first = route(client)
        assert first.status_code == 409
        assert first.json()["error"] == "facility-busy"
        assert first.json()["blocking_operation"]["operation_id"] == op.operation_id
        assert _ack(client, op.operation_id).status_code == 200
        second = route(client)
        assert second.status_code == dispatched, second.text
        assert second.json().get("error") != "facility-busy"
    assert [line["outcome"] for line in audit()] == [f"acknowledged:{OperationState.FAILED_ROLLBACK_REQUIRED.value}"]


def test_row_12_an_acknowledged_operation_no_longer_blocks_the_purge(monkeypatch, purge_awx_spy, awx):  # noqa: F811
    monkeypatch.setattr(
        media_workloads, "resolve_purge_target", lambda *a, **k: {"members": [], "tag_present": True},
    )
    purge = lambda client: client.post(f"/api/media-workloads/{PURGE_SLUG}/purge", json={"reason": "x", "confirm": PURGE_SLUG})  # noqa: E731
    with _console(ADMIN, autoscale=True) as client:
        op = _dirty(client)
        first = purge(client)
        assert first.status_code == 409
        assert first.json()["error"] == "facility-busy"
        assert _ack(client, op.operation_id).status_code == 200
        assert purge(client).status_code == 202


def test_row_13_two_dirty_operations_each_need_their_own_acknowledge(awx_spy, awx):  # noqa: F811
    with _console(autoscale=True) as client:
        a = _dirty(client, OperationState.FAILED_ROLLBACK_REQUIRED, target="key-a")
        b = _dirty(client, OperationState.RUN_STATUS_UNKNOWN, target="key-b")
        first = _teardown(client)
        assert first.status_code == 409
        blocker = first.json()["blocking_operation"]["operation_id"]
        assert blocker in (a.operation_id, b.operation_id)
        other = b if blocker == a.operation_id else a
        assert _ack(client, blocker).status_code == 200
        second = _teardown(client)
        assert second.status_code == 409
        assert second.json()["blocking_operation"]["operation_id"] == other.operation_id
        assert _ack(client, other.operation_id).status_code == 200
        assert _now(client, a).state == _now(client, b).state == OperationState.RUN_FAILED
        assert _teardown(client).status_code == 202


def test_row_19_a_rollback_is_not_blocked_by_an_acknowledged_deploy_of_its_run(awx_spy, awx):  # noqa: F811
    with _console(autoscale=True) as client:
        ops = client.app.state.operations
        op = ops.create("deploy", "mxl-videotestsrc", request_id=RUN_ID)
        ops.update(op.operation_id, state=OperationState.FAILED_ROLLBACK_REQUIRED, job_id=77, run_id=RUN_ID)
        assert _ack(client, op.operation_id).status_code == 200
        assert _now(client, op).state == OperationState.RUN_FAILED
        resp = client.post(f"/api/runs/{RUN_ID}/rollback", json={"reason": "x"})
        assert resp.status_code == 202, resp.text


# ---------------------------------------------------------------------------
# The 409 sentences: rows 20, 21, 22
# ---------------------------------------------------------------------------


def _rollback(client):
    return client.post(f"/api/runs/{RUN_ID}/rollback", json={"reason": "x"})


@pytest.mark.parametrize("autoscale", [True, False], ids=["async", "sync"])
@pytest.mark.parametrize("route", [_teardown, _deploy, _rollback], ids=["teardown", "deploy", "rollback"])
@pytest.mark.parametrize(
    ("state", "message", "detail"),
    [
        (OperationState.FAILED_ROLLBACK_REQUIRED, T1, T1D),
        (OperationState.ROLLBACK_INCOMPLETE, T1, T1D),
        (OperationState.RUN_STATUS_UNKNOWN, T1, T1D),
        (OperationState.RUNNING, T2, None),
    ],
)
def test_rows_20_21_the_facility_busy_body_carries_the_sentence(awx_spy, route, autoscale, state, message, detail):  # noqa: F811
    with _console(OPERATOR, autoscale=autoscale) as client:
        op = _dirty(client, state, target="some-other-key")
        resp = route(client)
    body = resp.json()
    assert resp.status_code == 409, resp.text
    assert body["error"] == "facility-busy"
    assert body["blocking_operation"]["operation_id"] == op.operation_id
    assert body["message"] == message
    if detail is None:
        assert "message_detail" not in body
    else:
        assert body["message_detail"] == detail


@pytest.mark.parametrize(
    ("state", "message", "detail"),
    [(OperationState.RUN_STATUS_UNKNOWN, T1, T1D), (OperationState.RUNNING, T2, None)],
)
def test_row_22_a_purge_that_may_see_the_blocker_gets_the_blocker_sentence(
    monkeypatch, purge_awx_spy, state, message, detail  # noqa: F811
):
    monkeypatch.setattr(
        media_workloads, "resolve_purge_target", lambda *a, **k: {"members": [], "tag_present": True},
    )
    with _console(OPERATOR, autoscale=True) as client:
        op = _dirty(client, state)
        resp = client.post(f"/api/media-workloads/{PURGE_SLUG}/purge", json={"reason": "x", "confirm": PURGE_SLUG})
    body = resp.json()
    assert resp.status_code == 409, resp.text
    assert body["error"] == "facility-busy"
    assert body["blocking_operation"]["operation_id"] == op.operation_id
    assert body["message"] == message
    if detail is None:
        assert "message_detail" not in body
    else:
        assert body["message_detail"] == detail


@pytest.mark.parametrize("state", [OperationState.RUN_STATUS_UNKNOWN, OperationState.RUNNING])
def test_row_22_a_purge_that_may_not_see_the_blocker_gets_the_neutral_sentence(monkeypatch, purge_awx_spy, state):  # noqa: F811
    monkeypatch.setattr(
        media_workloads, "resolve_purge_target", lambda *a, **k: {"members": [], "tag_present": True},
    )
    with _console(OPERATOR, autoscale=True, tenancy=_TENANT_A) as client:
        ops = client.app.state.operations
        blocker, _created, _conflict = ops.get_or_create_exclusive(
            action="finalise-purge", target="another-slug",
            conflicts=("deploy", "teardown", "rollback", "finalise-purge"),
            request_id="tenant-b-request", initiator="tenant-b-user", purge_tenant_scope=("tenant-b",),
        )
        ops.update(blocker.operation_id, state=state, job_id=5)
        resp = client.post(f"/api/media-workloads/{PURGE_SLUG}/purge", json={"reason": "x", "confirm": PURGE_SLUG})
    body = resp.json()
    assert resp.status_code == 409, resp.text
    assert body["error"] == "facility-busy"
    assert "blocking_operation" not in body
    assert body["message"] == T2B
    assert "message_detail" not in body
