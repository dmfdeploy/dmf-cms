"""D9: the console starts an approval session for an enrollment or a removal."""

from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from dmf_cms import approval_sessions
from dmf_cms.main import create_app
from dmf_cms.settings import ApprovalSettings, Settings, load_settings

ENDPOINT = "/api/approval/sessions"
ANSWER = {"session": "SESSIONID123", "code": "ABCDEFGH", "expires_at": 1790000600}
UNREACHABLE = approval_sessions.UNREACHABLE
REFUSED = approval_sessions.REFUSED
UNAVAILABLE = approval_sessions.UNAVAILABLE


class Stub:
    """A stand-in for the service's internal listener that records every call."""

    def __init__(self, status: int = 200, body=ANSWER, delay: float = 0.0) -> None:
        self.calls: list[dict] = []
        self.status, self.body, self.delay = status, body, delay
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                stub.calls.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                   "body": self.rfile.read(length)})
                time.sleep(stub.delay)
                data = json.dumps(stub.body).encode() if not isinstance(stub.body, bytes) else stub.body
                self.send_response(stub.status)
                self.send_header("Content-Length", str(len(data)))
                if stub.status == 302:
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    made: list[Stub] = []

    def make(**kwargs) -> Stub:
        made.append(Stub(**kwargs))
        return made[-1]

    yield make
    for item in made:
        item.close()


def _client(tmp_path, *, enabled=True, url="", groups=("dmf-console-admin",), token="tok-1"):
    token_file = tmp_path / "token"
    if token is not None:
        token_file.write_text(token + "\n")
    settings = Settings(
        runtime_mode="local", dev_login_enabled=True, dev_groups=tuple(groups),
        approval=ApprovalSettings(enabled=enabled, service_url=url, token_path=str(token_file)),
    )
    client = TestClient(create_app(settings=settings), base_url="https://console.example.invalid",
                        headers={"origin": "https://console.example.invalid"})
    client.get("/auth/login", follow_redirects=False)
    return client, token_file


def test_the_value_defaults_to_off(monkeypatch):
    assert Settings().approval.enabled is False
    for name in ("ENABLED", "SERVICE_URL", "TOKEN_PATH"):
        monkeypatch.delenv(f"DMF_CONSOLE_APPROVAL_{name}", raising=False)
    assert load_settings().approval.enabled is False
    monkeypatch.setenv("DMF_CONSOLE_APPROVAL_ENABLED", "tru")
    assert load_settings().approval.enabled is False
    monkeypatch.setenv("DMF_CONSOLE_APPROVAL_ENABLED", "true")
    assert load_settings().approval.enabled is True


def test_value_off_refuses_and_sends_nothing(tmp_path, stub):
    service = stub()
    client, _ = _client(tmp_path, enabled=False, url=service.url)
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert response.status_code == 404
    assert service.calls == []
    assert client.get("/api/me").json()["approval_enabled"] is False


def test_value_on_is_reported_to_the_page(tmp_path, stub):
    client, _ = _client(tmp_path, url=stub().url)
    assert client.get("/api/me").json()["approval_enabled"] is True


@pytest.mark.parametrize("entry", ["enroll", "remove"])
def test_start_sends_the_entry_name_only(tmp_path, stub, entry):
    service = stub()
    client, _ = _client(tmp_path, url=service.url)
    response = client.post(ENDPOINT, json={"entry": entry})
    assert response.status_code == 200
    assert response.json() == ANSWER
    [call] = service.calls
    assert call["path"] == "/v1/sessions"
    assert json.loads(call["body"]) == {"entry": entry}
    assert call["auth"] == "Bearer tok-1"


def test_the_token_file_is_read_on_every_call(tmp_path, stub):
    service = stub()
    client, token_file = _client(tmp_path, url=service.url)
    client.post(ENDPOINT, json={"entry": "enroll"})
    token_file.write_text("tok-2")
    client.post(ENDPOINT, json={"entry": "enroll"})
    assert [c["auth"] for c in service.calls] == ["Bearer tok-1", "Bearer tok-2"]


@pytest.mark.parametrize("body", [
    {"entry": "enroll", "params": {}},
    {"entry": "enroll", "code": "ABCDEFGH"},
    {"entry": "enroll", "copy": "x", "prf": "y"},
    {"entry": "approve"},
    {"entry": "Enroll"},
    {"entry": "unseal", "subject": "someone-else"},
    {"entry": ["enroll"]},
    {"code": "ABCDEFGH"},
    {},
])
def test_any_other_body_is_refused_before_a_call(tmp_path, stub, body):
    service = stub()
    client, _ = _client(tmp_path, url=service.url)
    assert client.post(ENDPOINT, json=body).status_code == 400
    assert service.calls == []


@pytest.mark.parametrize(("status", "expected", "message"), [
    (401, 502, REFUSED), (403, 502, REFUSED), (400, 502, REFUSED), (500, 503, UNREACHABLE),
    (302, 503, UNREACHABLE), (409, 409, UNAVAILABLE), (404, 409, UNAVAILABLE),
    (503, 503, UNREACHABLE),
])
def test_a_refusal_shows_one_message_and_is_not_retried(tmp_path, stub, status, expected, message):
    service = stub(status=status, body={"error": "SERVICE-OWN-WORDS"})
    client, _ = _client(tmp_path, url=service.url)
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert (response.status_code, response.json()) == (expected, {"error": message})
    assert len(service.calls) == 1


def test_an_unreachable_service_shows_one_message(tmp_path):
    client, _ = _client(tmp_path, url="http://127.0.0.1:1")
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert (response.status_code, response.json()) == (503, {"error": UNREACHABLE})


def test_a_slow_service_shows_the_unreachable_message(tmp_path, stub, monkeypatch):
    monkeypatch.setattr(approval_sessions, "TIMEOUT_SECONDS", 0.2)
    service = stub(delay=1.0)
    client, _ = _client(tmp_path, url=service.url)
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert (response.status_code, response.json()) == (503, {"error": UNREACHABLE})
    assert len(service.calls) == 1


def test_a_missing_or_empty_token_calls_nothing(tmp_path, stub):
    service = stub()
    client, token_file = _client(tmp_path, url=service.url, token="  ")
    assert client.post(ENDPOINT, json={"entry": "enroll"}).status_code == 503
    token_file.unlink()
    assert client.post(ENDPOINT, json={"entry": "enroll"}).status_code == 503
    assert service.calls == []


def test_on_without_an_address_calls_nothing(tmp_path):
    client, _ = _client(tmp_path, url="")
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert (response.status_code, response.json()) == (503, {"error": UNAVAILABLE})
    assert client.get("/api/me").json()["approval_enabled"] is False


def test_no_code_copy_or_prf_field_passes_through(tmp_path, stub):
    extra = {**ANSWER, "bootstrap_code": "B", "copy": "C", "prf": "P", "registry": [1]}
    client, _ = _client(tmp_path, url=stub(body=extra).url)
    assert client.post(ENDPOINT, json={"entry": "enroll"}).json() == ANSWER


@pytest.mark.parametrize("body", [
    [], "text", {"session": "s", "code": "c"}, {**ANSWER, "expires_at": "soon"},
    {**ANSWER, "expires_at": True}, {**ANSWER, "session": ""}, b"not json",
])
def test_a_malformed_answer_shows_the_no_answer_message(tmp_path, stub, body):
    client, _ = _client(tmp_path, url=stub(body=body).url)
    response = client.post(ENDPOINT, json={"entry": "enroll"})
    assert (response.status_code, response.json()) == (503, {"error": UNREACHABLE})


def test_only_an_administrator_may_start(tmp_path, stub):
    service = stub()
    for groups in (("dmf-console-viewer",), ("dmf-console-operator",)):
        client, _ = _client(tmp_path, url=service.url, groups=groups)
        assert client.post(ENDPOINT, json={"entry": "enroll"}).status_code == 403
    signed_out = TestClient(create_app(settings=Settings(
        approval=ApprovalSettings(enabled=True, service_url=service.url))),
        headers={"origin": "http://testserver"})
    assert signed_out.post(ENDPOINT, json={"entry": "enroll"}).status_code == 401
    assert service.calls == []


def test_no_log_line_holds_a_session_or_a_code(tmp_path, stub, caplog):
    caplog.set_level(logging.DEBUG)
    ok, _ = _client(tmp_path, url=stub().url)
    ok.post(ENDPOINT, json={"entry": "enroll"})
    failed, _ = _client(tmp_path, url=stub(status=500, body=ANSWER).url)
    failed.post(ENDPOINT, json={"entry": "enroll"})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert ANSWER["session"] not in text and ANSWER["code"] not in text


def test_unseal_sends_the_signed_in_user_as_the_subject(tmp_path, stub):
    service = stub()
    client, _ = _client(tmp_path, url=service.url)
    subject = client.get("/api/me").json()["subject"]
    assert client.post(ENDPOINT, json={"entry": "unseal"}).json() == ANSWER
    [call] = service.calls
    assert json.loads(call["body"]) == {"entry": "unseal", "subject": subject}


def test_unseal_needs_the_admin_role_and_sends_nothing_otherwise(tmp_path, stub):
    service = stub()
    client, _ = _client(tmp_path, url=service.url, groups=("dmf-console-operator",))
    assert client.post(ENDPOINT, json={"entry": "unseal"}).status_code == 403
    assert service.calls == []


@pytest.mark.parametrize("subject", ["", "a\nb", "x" * 256, "\ud800", "\u00e9" * 128, None, 7])
def test_unseal_refuses_a_subject_the_service_would_refuse(tmp_path, stub, subject):
    service = stub()
    settings = ApprovalSettings(enabled=True, service_url=service.url, token_path=str(tmp_path / "t"))
    (tmp_path / "t").write_text("tok")
    with pytest.raises(approval_sessions.StartFailed) as failed:
        approval_sessions.start_session(settings, "unseal", subject)
    assert failed.value.message == UNAVAILABLE
    assert service.calls == []


def test_unseal_accepts_the_longest_name(tmp_path, stub):
    service = stub()
    settings = ApprovalSettings(enabled=True, service_url=service.url, token_path=str(tmp_path / "t"))
    (tmp_path / "t").write_text("tok")
    approval_sessions.start_session(settings, "unseal", "x" * 255)
    assert len(json.loads(service.calls[0]["body"])["subject"]) == 255
