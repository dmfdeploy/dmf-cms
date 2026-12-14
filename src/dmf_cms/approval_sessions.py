"""Session start for a later passkey enrollment and a removal (D9).

The console asks the approval service's internal listener for a session. It sends its
own service account token, projected for the audience `approval-service` and read from
the file on every call. The body is the entry name, and for an unseal also the signed-in
user's name. The answer's
`session`, `code` and `expires_at` are the only fields that leave this module.

A failure gives one fixed message and changes nothing. The console never retries, and no
log line holds a session ID or a code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .settings import ApprovalSettings

logger = logging.getLogger(__name__)

ENTRIES = frozenset({"enroll", "remove", "unseal"})
MAX_SUBJECT_BYTES = 255  # the service keeps a console user name up to this long
TIMEOUT_SECONDS = 10
MAX_BODY = 4096
MAX_ANSWER = 65536
UNREACHABLE = (
    "The approval service didn't answer. If a session started, it ends by itself "
    "within 10 minutes. Try again."
)
REFUSED = "The approval service refused the console. Nothing was started."
UNAVAILABLE = "The approval service can't start this now. Nothing was started."


class StartFailed(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _read_token(path: str) -> str:
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        raise StartFailed(503, UNAVAILABLE) from None
    if not token:
        raise StartFailed(503, UNAVAILABLE)
    return token


def _failure_for_status(status: int) -> StartFailed:
    if status in (404, 409):
        return StartFailed(409, UNAVAILABLE)
    if 400 <= status < 500:  # a refusal before any session exists
        return StartFailed(502, REFUSED)
    return StartFailed(503, UNREACHABLE)  # a 5xx or a redirect: the outcome is unknown


def _checked(raw: bytes) -> dict[str, Any]:
    try:
        answer = json.loads(raw)
    except ValueError:
        raise StartFailed(503, UNREACHABLE) from None
    if not isinstance(answer, dict):
        raise StartFailed(503, UNREACHABLE)
    session, code, expires = answer.get("session"), answer.get("code"), answer.get("expires_at")
    if not (isinstance(session, str) and session and isinstance(code, str) and code
            and type(expires) is int):
        raise StartFailed(503, UNREACHABLE)
    return {"session": session, "code": code, "expires_at": expires}


def _valid_subject(value: object) -> bool:
    """The service's rule for a console user name: 1 to 255 UTF-8 bytes, no control character."""
    if not isinstance(value, str) or any(unicodedata.category(c) == "Cc" for c in value):
        return False
    try:
        return 0 < len(value.encode("utf-8")) <= MAX_SUBJECT_BYTES
    except UnicodeEncodeError:  # a lone surrogate has no UTF-8 form
        return False


def start_session(approval: ApprovalSettings, entry: str, subject: str = "") -> dict[str, Any]:
    """Ask the service for one session. Blocks. Raises `StartFailed` with a fixed message.

    An unseal also names the signed-in user, which the service records as the requester.
    """
    body: dict[str, str] = {"entry": entry}
    if entry == "unseal":
        if not _valid_subject(subject):
            raise StartFailed(503, UNAVAILABLE)
        body["subject"] = subject
    token = _read_token(approval.token_path)
    request = urllib.request.Request(
        approval.service_url + "/v1/sessions",
        data=json.dumps(body, separators=(",", ":")).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT_SECONDS) as r:
            return _checked(r.read(MAX_ANSWER))
    except urllib.error.HTTPError as error:
        raise _failure_for_status(error.code) from None
    except (OSError, ValueError):  # refused, reset, timed out, or a URL that can't be used
        raise StartFailed(503, UNREACHABLE) from None


async def _entry_from(request: Request) -> str | None:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or set(body) != {"entry"}:
        return None
    entry = body["entry"]
    return entry if isinstance(entry, str) and entry in ENTRIES else None


def register_routes(
    app: FastAPI,
    require_admin: Callable[[Request], tuple[Any, JSONResponse | None]],
) -> None:
    """Add `POST /api/approval/sessions`. With the value off it refuses and calls nothing."""

    @app.post("/api/approval/sessions")
    async def start_approval_session(request: Request):
        user, denied = require_admin(request)
        if denied is not None:
            return denied
        approval = request.app.state.settings.approval
        if not approval.enabled:
            return JSONResponse({"error": "not found"}, status_code=404)
        if not approval.configured:
            return JSONResponse({"error": UNAVAILABLE}, status_code=503)
        entry = await _entry_from(request)
        if entry is None:
            return JSONResponse({"error": "request must be an entry name only"}, status_code=400)
        try:
            answer = await asyncio.to_thread(start_session, approval, entry, user.subject)
        except StartFailed as failed:
            logger.warning("approval session start failed: status %s", failed.status)
            return JSONResponse({"error": failed.message}, status_code=failed.status)
        return JSONResponse(answer)
