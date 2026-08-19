"""The Sandbox port over HTTP.

Exercised against a real `http.server` on a loopback port rather than a mocked
transport. The thing most likely to be wrong in an HTTP client is the HTTP —
a mock that answers whatever the client asks proves the bookkeeping and nothing
about the wire.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from aid.sandbox.remote import (
    RemoteSandbox,
    SandboxUnreachable,
    remote_health,
    remote_url,
)


class FakeExecutor:
    """Records what it was sent, answers what the test told it to."""

    def __init__(self) -> None:
        self.exec_calls: list[dict] = []
        self.uploads: list[bytes] = []
        self.sessions: list[dict] = []
        self.deleted: list[str] = []
        self.auth_headers: list[str | None] = []
        self.reply: dict = {"exit_code": 0, "stdout": "ok", "stderr": "", "duration_s": 0.4}
        self.health_reply: dict = {"ok": True, "image": "aid-sandbox:1"}
        self.status_override: tuple[int, str] | None = None


@pytest.fixture
def executor():
    state = FakeExecutor()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):        # keep pytest output clean
            pass

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def _send(self, code: int, payload: dict | None = None) -> None:
            raw = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(code)
            if raw:
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self):
            state.auth_headers.append(self.headers.get("Authorization"))
            if self.path == "/v1/health":
                self._send(200, state.health_reply)
            else:
                self._send(404, {"detail": "no such path"})

        def do_POST(self):
            state.auth_headers.append(self.headers.get("Authorization"))
            payload = json.loads(self._body() or b"{}")
            if state.status_override:
                code, message = state.status_override
                self._send(code, {"detail": message})
            elif self.path == "/v1/sessions":
                state.sessions.append(payload)
                self._send(200, {"session_id": "sess-1"})
            elif self.path.endswith("/exec"):
                state.exec_calls.append(payload)
                self._send(200, state.reply)
            else:
                self._send(404, {"detail": "no such path"})

        def do_PUT(self):
            state.uploads.append(self._body())
            self._send(204)

        def do_DELETE(self):
            state.deleted.append(self.path)
            self._send(204)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def sandbox(executor, tmp_path):
    extract = tmp_path / "extract.parquet"
    extract.write_bytes(b"PAR1-not-really-parquet")
    return RemoteSandbox(
        extract_path=extract,
        scripts_dir=tmp_path / "scripts",
        artifacts_dir=tmp_path / "artifacts",
        base_url=executor.url,
        token="t0ken",
    )


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def test_no_url_configured_means_local_docker(monkeypatch):
    monkeypatch.delenv("AID_SANDBOX_URL", raising=False)
    assert remote_url() is None


def test_a_trailing_slash_does_not_double_up(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_SANDBOX_URL", "https://sandbox.example.com/")
    assert remote_url() == "https://sandbox.example.com"


def test_a_non_http_url_is_refused(tmp_path):
    """Better a config error than a urllib traceback on the first script."""
    with pytest.raises(ValueError, match="http"):
        RemoteSandbox(extract_path=tmp_path / "e.parquet",
                      scripts_dir=tmp_path / "s", artifacts_dir=tmp_path / "a",
                      base_url="ftp://sandbox.example.com")


def test_the_factory_picks_remote_when_a_url_is_set(monkeypatch, tmp_path):
    from aid.sandbox import RemoteSandbox as R
    from aid.sandbox import make_sandbox

    monkeypatch.setenv("AID_SANDBOX_URL", "http://127.0.0.1:9")
    made = make_sandbox(tmp_path / "e.parquet", tmp_path / "s", tmp_path / "a")
    assert isinstance(made, R)


def test_the_factory_never_falls_back_to_docker(monkeypatch, tmp_path):
    """An unreachable executor must fail, not quietly run company data on the
    machine the operator chose to keep it off."""
    from aid.sandbox import RemoteSandbox as R
    from aid.sandbox import make_sandbox

    monkeypatch.setenv("AID_SANDBOX_URL", "http://127.0.0.1:9")   # nothing listens
    assert isinstance(make_sandbox(tmp_path / "e.parquet", tmp_path / "s",
                                   tmp_path / "a"), R)


# --------------------------------------------------------------------------
# the wire
# --------------------------------------------------------------------------


def test_a_script_runs_and_comes_back_as_a_record(sandbox, executor):
    record = sandbox.run("print(1)", "smoke", "script:001")

    assert record.exit_code == 0
    assert record.stdout == "ok"
    assert executor.exec_calls[0]["entry"] == "001.py"
    assert executor.exec_calls[0]["files"]["001.py"] == "print(1)"


def test_the_token_is_sent_as_a_bearer_header(sandbox, executor):
    sandbox.run("print(1)", "smoke", "script:001")
    assert "Bearer t0ken" in executor.auth_headers


def test_the_extract_is_uploaded_once_not_per_script(sandbox, executor):
    sandbox.run("print(1)", "a", "script:001")
    sandbox.run("print(2)", "b", "script:002")

    assert len(executor.uploads) == 1
    assert executor.uploads[0] == b"PAR1-not-really-parquet"
    assert len(executor.sessions) == 1


def test_a_changed_extract_is_re_uploaded(sandbox, executor):
    """Re-materializing must not be analysed against the previous bytes. The
    content hash decides, never the timestamp."""
    sandbox.run("print(1)", "a", "script:001")
    sandbox.extract_path.write_bytes(b"PAR1-different-bytes")
    sandbox.run("print(2)", "b", "script:002")

    assert len(executor.uploads) == 2
    assert executor.uploads[1] == b"PAR1-different-bytes"


def test_the_session_is_released_on_close(sandbox, executor):
    sandbox.run("print(1)", "a", "script:001")
    sandbox.close()
    assert executor.deleted == ["/v1/sessions/sess-1"]


def test_closing_twice_is_harmless(sandbox):
    sandbox.run("print(1)", "a", "script:001")
    sandbox.close()
    sandbox.close()


# --------------------------------------------------------------------------
# the audit trail, which is written here and not on the executor
# --------------------------------------------------------------------------


def test_the_script_and_its_output_land_on_the_host(sandbox, tmp_path):
    sandbox.run("print(1)", "smoke", "script:007")
    scripts = tmp_path / "scripts"

    assert (scripts / "007.py").read_text(encoding="utf-8") == "print(1)"
    assert (scripts / "007.stdout.txt").read_text(encoding="utf-8") == "ok"
    meta = json.loads((scripts / "007.meta.json").read_text(encoding="utf-8"))
    assert meta["exit_code"] == 0
    assert meta["executor"] == sandbox.base_url


def test_artifacts_come_back_and_are_written_under_the_script(sandbox, executor, tmp_path):
    executor.reply = {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.1,
                      "artifacts": [{"name": "chart.png",
                                     "content_b64": base64.b64encode(b"PNG").decode()}]}
    record = sandbox.run("plot()", "chart", "script:003")

    # `_claim_artifacts` reports host-native separators, shared with DockerSandbox.
    assert record.artifacts == [str(Path("003") / "chart.png")]
    assert (tmp_path / "artifacts" / "003" / "chart.png").read_bytes() == b"PNG"


def test_an_artifact_cannot_escape_the_run_directory(sandbox, executor, tmp_path):
    """The executor is the least trusted component in the loop. A name with a
    separator in it would write outside the run — that is the whole attack."""
    executor.reply = {"exit_code": 0, "stdout": "", "stderr": "", "duration_s": 0.1,
                      "artifacts": [{"name": "../../pwned.txt",
                                     "content_b64": base64.b64encode(b"x").decode()}]}
    record = sandbox.run("evil()", "chart", "script:004")

    assert record.artifacts == []
    assert not (tmp_path.parent / "pwned.txt").exists()
    assert "unusable name" in record.stderr


def test_a_corrupt_artifact_does_not_fail_the_script(sandbox, executor):
    """Losing a chart must not turn a successful analysis into an
    infrastructure failure."""
    executor.reply = {"exit_code": 0, "stdout": "fine", "stderr": "", "duration_s": 0.1,
                      "artifacts": [{"name": "chart.png", "content_b64": "not base64!!"}]}
    record = sandbox.run("plot()", "chart", "script:005")

    assert record.exit_code == 0
    assert record.stdout == "fine"
    assert "not valid base64" in record.stderr


# --------------------------------------------------------------------------
# failure — an unreachable executor is not a failed script
# --------------------------------------------------------------------------


def test_an_unreachable_executor_becomes_a_record_not_an_exception(tmp_path):
    """The graph reads exit codes. Raising here would abort a run that should
    instead report which executor refused it."""
    extract = tmp_path / "extract.parquet"
    extract.write_bytes(b"x")
    sandbox = RemoteSandbox(extract_path=extract, scripts_dir=tmp_path / "s",
                            artifacts_dir=tmp_path / "a",
                            base_url="http://127.0.0.1:9")

    record = sandbox.run("print(1)", "smoke", "script:001")

    assert record.exit_code == 125            # same code DockerSandbox uses
    assert "127.0.0.1:9" in record.stderr


def test_the_servers_own_error_message_survives(sandbox, executor):
    executor.status_override = (403, "token rejected")
    record = sandbox.run("print(1)", "smoke", "script:001")

    assert record.exit_code == 125
    assert "token rejected" in record.stderr


def test_a_timeout_exit_code_is_explained(sandbox, executor):
    executor.reply = {"exit_code": 124, "stdout": "", "stderr": "", "duration_s": 120.0}
    record = sandbox.run("while True: pass", "hang", "script:006")

    assert record.exit_code == 124
    assert "TIMEOUT" in record.stderr


# --------------------------------------------------------------------------
# health, which is what the setup screen's Test button calls
# --------------------------------------------------------------------------


def test_health_reports_what_the_executor_says(executor):
    assert remote_health(executor.url)["image"] == "aid-sandbox:1"


def test_health_on_a_dead_host_raises_rather_than_returning_false():
    with pytest.raises(SandboxUnreachable):
        remote_health("http://127.0.0.1:9")


def test_preflight_reports_an_unreachable_executor(monkeypatch):
    from aid.sandbox import sandbox_preflight

    monkeypatch.setenv("AID_SANDBOX_URL", "http://127.0.0.1:9")
    problems = sandbox_preflight()
    assert problems and "did not answer" in problems[0]


def test_preflight_is_clean_against_a_healthy_executor(monkeypatch, executor):
    from aid.sandbox import sandbox_preflight

    monkeypatch.setenv("AID_SANDBOX_URL", executor.url)
    assert sandbox_preflight() == []


def test_preflight_surfaces_an_executor_that_says_it_is_not_ready(monkeypatch, executor):
    from aid.sandbox import sandbox_preflight

    executor.health_reply = {"ok": False, "detail": "image is still building"}
    monkeypatch.setenv("AID_SANDBOX_URL", executor.url)
    problems = sandbox_preflight()
    assert problems and "still building" in problems[0]


# --------------------------------------------------------------------------
# the notebook model, which must behave identically to the local sandbox
# --------------------------------------------------------------------------


def test_a_notebook_run_sends_the_notebook_and_attributes_the_cell(sandbox, executor, tmp_path):
    from aid.notebook import NOTEBOOK_FILENAME

    sandbox.run("df.head()", "peek", "script:002",
                program="print('cell 1')\nprint('cell 2')")

    assert executor.exec_calls[0]["entry"] == NOTEBOOK_FILENAME
    # `code` is what script:002 is answerable for, even though the notebook ran.
    assert (tmp_path / "scripts" / "002.py").read_text(encoding="utf-8") == "df.head()"


def test_the_tail_marker_cuts_stdout_down_to_this_cell(sandbox, executor, tmp_path):
    executor.reply = {"exit_code": 0, "duration_s": 0.1,
                      "stdout": "old output\n--MARK--\nthis cell\n", "stderr": ""}
    record = sandbox.run("df.head()", "peek", "script:002",
                         program="whatever", tail_marker="--MARK--")

    assert "old output" not in record.stdout
    assert "this cell" in record.stdout
    # The full replay is still kept — the only record of what the notebook did
    # on this turn would otherwise be the part that was cut away.
    assert "old output" in (tmp_path / "scripts" / "002.replay.txt").read_text(encoding="utf-8")
