"""A teardown blocked by a failed project update is flagged (#424).

``get_job_status`` derives one fact from the job's recorded explanation: AWX
failed the job because a project update it depends on failed.
"""

from __future__ import annotations

import json

import pytest

from dmf_cms import awx

PREFIX = "Previous Task Failed: "


def _status(monkeypatch, **fields) -> awx.AWXJobInfo:
    monkeypatch.setattr(awx, "_request", lambda *a, **k: {"id": 1, **fields})
    return awx.get_job_status(api_url="http://awx.test", api_token="t", job_id=1)


def test_failed_project_update_is_flagged(monkeypatch):
    dependency = {"job_type": "project_update", "job_name": "dmf-runbooks", "job_id": 199}
    info = _status(monkeypatch, status="failed", job_explanation=PREFIX + json.dumps(dependency))
    assert info.project_update_failed is True


@pytest.mark.parametrize("fields", [
    {"status": "failed", "job_explanation": PREFIX + "{not json"},
    {"status": "failed", "job_explanation": {"job_type": "project_update"}},
    {"status": "failed", "job_explanation": PREFIX + "[1, 2]"},
    {"status": "failed", "job_explanation": PREFIX + "7"},
    {"status": "failed", "job_explanation": PREFIX + json.dumps({"job_type": "inventory_update"})},
    {"status": "failed", "job_explanation": PREFIX + "[" * 100000},
    {"status": "failed", "job_explanation": PREFIX + json.dumps({"job_type": "project_update", "x": "a" * 5000})},
    {"status": "failed", "job_explanation": ""},
    {"status": "failed"},
    {"status": "successful", "job_explanation": PREFIX + json.dumps({"job_type": "project_update"})},
])
def test_anything_else_is_not_flagged(monkeypatch, fields):
    assert _status(monkeypatch, **fields).project_update_failed is False


def test_a_parser_that_runs_out_of_depth_is_not_flagged(monkeypatch):
    # json.loads on a short explanation does not run out of depth on every
    # Python build, so make the parser raise what a deep one can raise.
    def too_deep(_text):
        raise RecursionError

    monkeypatch.setattr(awx.json, "loads", too_deep)
    dependency = json.dumps({"job_type": "project_update"})
    assert _status(monkeypatch, status="failed", job_explanation=PREFIX + dependency).project_update_failed is False
