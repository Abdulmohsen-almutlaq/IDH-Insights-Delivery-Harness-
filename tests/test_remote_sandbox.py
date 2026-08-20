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
    remote_build,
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
        # Build support. `build_polls` is consumed one reply per GET, so a test
        # can make the build run for a turn before it settles.
        self.build_post: tuple[int, dict] = (202, {"build_id": "b1", "state": "running",
                                                   "image": "aid-sandbox:1"})
        self.build_polls: list[dict] = [
            {"build_id": "b1", "state": "done", "image": "aid-sandbox:1", "log_tail": ""}]
        self.build_gets = 0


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
            elif self.path.startswith("/v1/build"):
                index = min(state.build_gets, len(state.build_polls) - 1)
                state.build_gets += 1
                self._send(200, state.build_polls[index])
            else:
                self._send(404, {"detail": "no such path"})

        def do_POST(self):
            state.auth_headers.append(self.headers.get("Authorization"))
            payload = json.loads(self._body() or b"{}")
            if self.path == "/v1/build":
                code, body = state.build_post
                self._send(code, body)
                return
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


# --------------------------------------------------------------------------
# building the image on the executor
# --------------------------------------------------------------------------


def test_a_build_is_started_and_then_polled(executor):
    """202 and poll, not one held-open request.

    A cold build downloads the whole scientific stack. Holding a connection for
    it means a dropped socket loses sight of work that is still running, so the
    executor answers immediately and the client watches.
    """
    executor.build_polls = [
        {"build_id": "b1", "state": "running", "image": "aid-sandbox:1"},
        {"build_id": "b1", "state": "done", "image": "aid-sandbox:1", "log_tail": "ok"},
    ]
    result = remote_build(executor.url, token="t0ken", poll_s=0.01)

    assert result["ok"] is True
    assert result["image"] == "aid-sandbox:1"
    assert executor.build_gets >= 2
    assert all(h == "Bearer t0ken" for h in executor.auth_headers)


def test_a_failed_build_raises_and_carries_the_reason(executor):
    """A failed build is not a partial success — the image either exists
    afterwards or it does not, and the caller must not be told 'done'."""
    executor.build_polls = [{
        "build_id": "b1", "state": "failed", "image": "aid-sandbox:1",
        "detail": "docker build exited 1",
        "log_tail": "ERROR: failed to solve: no space left on device",
    }]
    with pytest.raises(SandboxUnreachable, match="exited 1"):
        remote_build(executor.url, token="t0ken", poll_s=0.01)


def test_a_failed_build_shows_the_end_of_the_log(executor):
    """The reason a build failed is in the last few lines, not in the status."""
    executor.build_polls = [{
        "build_id": "b1", "state": "failed", "detail": "docker build exited 1",
        "log_tail": "Step 3/5\nno space left on device",
    }]
    with pytest.raises(SandboxUnreachable, match="no space left"):
        remote_build(executor.url, token="t0ken", poll_s=0.01)


def test_a_build_that_never_finishes_gives_up_without_claiming_success(executor):
    executor.build_polls = [{"build_id": "b1", "state": "running"}]
    with pytest.raises(SandboxUnreachable, match="still running"):
        remote_build(executor.url, token="t0ken", poll_s=0.01, timeout_s=0.05)


def test_an_executor_without_the_endpoint_names_the_stale_image(executor):
    """An executor built before this endpoint existed 404s. That is a stale
    image, not an unreachable host, and the two need different fixes."""
    executor.build_post = (404, {"detail": "no such path"})
    with pytest.raises(SandboxUnreachable, match="docker compose build sandbox"):
        remote_build(executor.url, token="t0ken", poll_s=0.01)


def test_a_build_with_no_id_is_refused(executor):
    """Nothing to poll means nothing to report."""
    executor.build_post = (202, {"state": "running"})
    with pytest.raises(SandboxUnreachable, match="build id"):
        remote_build(executor.url, token="t0ken", poll_s=0.01)


# --------------------------------------------------------------------------
# the executor's own readiness
# --------------------------------------------------------------------------
#
# The other end of the protocol. These run without Docker because every probe
# the executor makes is monkeypatched — what is under test is the decision, not
# the daemon.


@pytest.fixture
def executor_module(monkeypatch):
    from aid.sandbox import server

    monkeypatch.setattr(server, "_image_seen", False)
    monkeypatch.setattr(server, "_image_seen_at", 0.0)
    monkeypatch.setattr(server, "_build", None)
    return server


def test_a_missing_image_is_not_reported_as_ready(executor_module, monkeypatch):
    """The bug this section exists for.

    The executor used to answer `ok` whenever it could reach its Docker socket,
    so a host that had never built the sandbox image showed a green setup
    screen and failed several calls into the first run.
    """
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists", lambda _image=None: False)

    ready = executor_module._readiness()
    assert ready["ok"] is False
    assert ready["docker"] is True
    assert ready["image_present"] is False
    assert "aid-sandbox:1" in ready["detail"]


def test_no_docker_and_no_image_are_different_answers(executor_module, monkeypatch):
    """One is a broken host, the other is one button away."""
    monkeypatch.setattr(executor_module, "docker_available", lambda: False)
    ready = executor_module._readiness()
    assert ready["ok"] is False
    assert ready["docker"] is False
    assert "socket" in ready["detail"]


def test_everything_present_is_ready(executor_module, monkeypatch):
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists", lambda _image=None: True)
    assert executor_module._readiness() == {
        "ok": True, "docker": True, "image_present": True, "detail": None}


def test_health_polls_do_not_fork_a_probe_every_time(executor_module, monkeypatch):
    """`docker image inspect` forks a process with a 15s timeout, and both the
    compose healthcheck and the setup page poll this. An uncached probe makes
    the health endpoint race its own healthcheck."""
    calls = []
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists",
                        lambda _image=None: (calls.append(1), True)[1])

    for _ in range(5):
        executor_module._readiness()
    assert len(calls) == 1


def test_the_cache_expires_so_a_deleted_image_is_noticed(executor_module, monkeypatch):
    """Caught by actually deleting the image on a running executor.

    An earlier version cached a positive answer forever, reasoning that an image
    does not stop existing. It does — `docker image rm` and `docker system
    prune` are ordinary — and after either one the executor reported ready until
    someone restarted it. A stale yes is the same lie as no check at all, only
    rarer and so harder to diagnose.
    """
    present = [True]
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists", lambda _image=None: present[0])

    assert executor_module._readiness()["ok"] is True
    present[0] = False
    assert executor_module._readiness()["ok"] is True          # inside the window

    monkeypatch.setattr(executor_module, "_image_seen_at",
                        -executor_module.IMAGE_CACHE_S * 2)
    assert executor_module._readiness()["ok"] is False


def test_opening_a_session_never_trusts_the_cache(executor_module, monkeypatch):
    """The poll may be up to `IMAGE_CACHE_S` stale. The call that gates real
    work is rare enough to pay for a fresh answer, and wrong is expensive here:
    an extract gets uploaded before anything would notice."""
    calls = []
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists",
                        lambda _image=None: (calls.append(1), True)[1])

    executor_module._readiness()
    executor_module._readiness(fresh=True)
    assert len(calls) == 2


def test_a_missing_image_keeps_being_probed(executor_module, monkeypatch):
    """A negative is cached for the same window, so a finished build is noticed
    within it rather than needing a restart."""
    calls = []
    monkeypatch.setattr(executor_module, "docker_available", lambda: True)
    monkeypatch.setattr(executor_module, "image_exists",
                        lambda _image=None: (calls.append(1), False)[1])

    executor_module._readiness()
    monkeypatch.setattr(executor_module, "_image_seen_at",
                        -executor_module.IMAGE_CACHE_S * 2)
    executor_module._readiness()
    assert len(calls) == 2


def test_a_build_with_no_context_names_the_stale_executor_image(executor_module, monkeypatch,
                                                                tmp_path):
    """`docker/sandbox` is COPYed into the executor image. Built before that
    line existed, the endpoint answers and has nothing to build — so it must
    say which image is out of date rather than surfacing a bare ENOENT."""
    monkeypatch.setattr(executor_module, "_build_context", lambda: tmp_path / "absent")

    record = {"state": "running", "image": "aid-sandbox:1", "detail": None, "log_tail": ""}
    executor_module._run_build(record)

    assert record["state"] == "failed"
    assert "docker compose build sandbox" in record["detail"]


def test_a_second_build_joins_the_first_instead_of_starting_another(executor_module,
                                                                    monkeypatch):
    """Two `docker build`s against one tag is the thing to prevent. Telling an
    operator who clicked twice that they did something wrong is not."""
    started = []
    monkeypatch.setattr(executor_module.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda _self: started.append(kw)})())

    first = executor_module._start_build()
    second = executor_module._start_build()

    assert first["build_id"] == second["build_id"]
    assert len(started) == 1


def test_a_session_is_refused_when_the_image_is_missing(executor_module, monkeypatch):
    """The check that actually stops a bad run.

    Honest health only fixes the display. A client holding a health reply from
    thirty seconds ago would still open a session, upload an extract, and meet
    the missing image as a raw `docker run` failure several calls later — so the
    door is where this is enforced.
    """
    from http.server import HTTPServer

    monkeypatch.setattr(executor_module, "_readiness",
                        lambda fresh=False: {"ok": False, "docker": True,
                                             "image_present": False,
                                             "detail": "the sandbox image aid-sandbox:1 "
                                                       "is missing"})

    server = HTTPServer(("127.0.0.1", 0), executor_module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        transport = __import__("aid.sandbox.remote", fromlist=["_Transport"])._Transport(
            f"http://127.0.0.1:{server.server_port}", token="")
        with pytest.raises(SandboxUnreachable) as caught:
            transport.json("POST", "/v1/sessions", {})
        assert "409" in str(caught.value)
        assert "missing" in str(caught.value)
    finally:
        server.shutdown()
        server.server_close()
