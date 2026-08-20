"""Remote sandbox — the same Sandbox port, over HTTP instead of local Docker.

Why this exists: `DockerSandbox` requires a Docker daemon on whichever machine
runs AID. That is fine on a laptop and wrong for a deployment where the
scheduler is a small container with no socket to spare, or where execution must
happen inside a network the analyst host cannot reach.

**Nothing about the isolation contract moves.** The executor still runs the code
with no network, a read-only root, resource caps and a wall clock; it is simply
somewhere else. What this module is responsible for is the part that does not
change: the transport, and the host-side bookkeeping that makes a run auditable.

The audit trail is written HERE, on the AID host, not on the executor. Scripts,
stdout, stderr, exit codes, artifacts and `meta.json` all land in
`runs/<id>/scripts/` exactly as they do for the local sandbox. An executor that
vanishes tomorrow costs you the ability to re-execute; it does not cost you the
record of what already ran.

The wire protocol is four calls and is documented in `PROTOCOL` below, because
a customer running their own executor has to implement the other end of it.

Configuration:

    AID_SANDBOX_URL     https://sandbox.internal        enables this sandbox
    AID_SANDBOX_TOKEN   sent as `Authorization: Bearer` (optional but expected)
    AID_SANDBOX_CA      path to a CA bundle for a private certificate authority
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from aid.contracts import ScriptRecord
from aid.notebook import NOTEBOOK_FILENAME, slice_after_marker
from aid.sandbox.docker import SandboxLimits, _claim_artifacts, _truncate

PROTOCOL = """\
POST   {base}/v1/sessions              {"limits": {...}, "extract_sha256": "..."}
                                    -> {"session_id": "..."}
PUT    {base}/v1/sessions/{id}/extract  raw parquet bytes, application/octet-stream
                                    -> 204
POST   {base}/v1/sessions/{id}/exec    {"entry": "007.py", "files": {name: text},
                                        "timeout_s": 120, "env": {...}}
                                    -> {"exit_code": 0, "stdout": "", "stderr": "",
                                        "duration_s": 1.2,
                                        "artifacts": [{"name": "chart.png",
                                                       "content_b64": "..."}]}
DELETE {base}/v1/sessions/{id}      -> 204
GET    {base}/v1/health             -> {"ok": true, "image": "...", "limits": {...}}

Optional, and the only call that is not part of running an analysis:

POST   {base}/v1/build              -> 202 {"build_id": "...", "state": "running"}
GET    {base}/v1/build/{id}         -> {"state": "running|done|failed",
                                        "detail": null, "log_tail": "..."}

The executor must apply the same guarantees DockerSandbox does: no network, a
read-only root filesystem, a non-root user, memory/CPU/PID caps, and a wall
clock that kills the process. `exit_code` 124 means the wall clock fired.
"""

# The executor is trusted to enforce its own timeout. This is the backstop for
# the case where it does not answer at all — the same +15s slack DockerSandbox
# allows the host-side `docker exec`.
NETWORK_SLACK_S = 15

# An artifact is a chart or a small table, not a dataset. A malicious or broken
# executor must not be able to fill the host's disk through the response body.
MAX_ARTIFACT_BYTES = 32 * 1024 * 1024

# How long to wait on a sandbox image build before giving up on WATCHING it. The
# executor's own ceiling is what actually stops a wedged build; this only bounds
# the poll, so it is deliberately longer than a cold build of scipy and sklearn.
BUILD_WAIT_S = 1800.0


class SandboxUnreachable(RuntimeError):
    """The executor could not be reached or refused the request.

    Distinct from a script failing: a crashed script is data the agent can read
    and correct from, whereas this means nothing ran at all.
    """


def remote_url() -> str | None:
    """The configured executor, or None for local Docker."""
    return (os.environ.get("AID_SANDBOX_URL") or "").strip().rstrip("/") or None


def remote_health(base_url: str | None = None, token: str | None = None,
                  ca_bundle: str | None = None) -> dict[str, Any]:
    """Ask the executor whether it is ready, without opening a session.

    Free-standing rather than a method because every caller that needs it —
    `aid check`, the run preflight, the setup screen's Test button — is asking
    before any run exists, and so has no extract or run directory to name.
    """
    url = (base_url or remote_url() or "").rstrip("/")
    if not url:
        raise ValueError("no sandbox URL: set AID_SANDBOX_URL or pass base_url")
    probe = _Transport(url, token, ca_bundle)
    return probe.request("GET", "/v1/health", timeout=10.0) or {}


def remote_build(base_url: str | None = None, token: str | None = None,
                 ca_bundle: str | None = None, *, poll_s: float = 3.0,
                 timeout_s: float = BUILD_WAIT_S,
                 on_stage: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Build the sandbox image ON THE EXECUTOR, and wait for it to finish.

    The executor answers `202` and builds on its own thread, so this polls
    rather than holding one long request open — a cold build is minutes, and a
    connection dropped in the middle of one would lose sight of work that is
    still running.

    Raises `SandboxUnreachable` if the build fails or the executor never
    finishes it. A failed build is not a partial success: the image either
    exists afterwards or it does not.
    """
    url = (base_url or remote_url() or "").rstrip("/")
    if not url:
        raise ValueError("no sandbox URL: set AID_SANDBOX_URL or pass base_url")

    http = _Transport(url, token, ca_bundle)
    try:
        started = http.json("POST", "/v1/build", {}, timeout=30.0) or {}
    except SandboxUnreachable as exc:
        if "HTTP 404" in str(exc):
            # An executor from before this endpoint existed. The image it needs
            # can still be built by hand, so say which thing is out of date.
            raise SandboxUnreachable(
                f"the executor at {url} has no /v1/build — it is running an image from "
                f"before this endpoint existed. Rebuild it with `docker compose build "
                f"sandbox`, or run `aid build` on the executor's host."
            ) from exc
        raise

    build_id = started.get("build_id")
    if not build_id:
        raise SandboxUnreachable(f"the executor at {url} did not return a build id: {started}")

    deadline = time.monotonic() + timeout_s
    state = dict(started)
    while state.get("state") == "running":
        if time.monotonic() > deadline:
            raise SandboxUnreachable(
                f"the build on {url} was still running after {timeout_s:.0f}s; it may yet "
                f"finish — poll /v1/build/{build_id}")
        if on_stage:
            on_stage(f"building {state.get('image') or 'the sandbox image'} on {url}")
        time.sleep(poll_s)
        state = http.request("GET", f"/v1/build/{build_id}", timeout=15.0) or {}

    if state.get("state") != "done":
        tail = (state.get("log_tail") or "").strip().splitlines()[-3:]
        detail = state.get("detail") or "the executor did not say why"
        raise SandboxUnreachable(
            "the sandbox image build failed on the executor: " + detail
            + (f" — {' / '.join(tail)}" if tail else ""))

    return {"ok": True, "image": state.get("image"), "where": url,
            "log_tail": state.get("log_tail") or ""}


class _Transport:
    """HTTP to one executor. Split out so a health probe needs no run directory."""

    def __init__(self, base_url: str, token: str | None = None,
                 ca_bundle: str | None = None):
        url = base_url.rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"sandbox URL must be http(s): got {url!r}")
        self.base_url = url
        self.token = token if token is not None else os.environ.get("AID_SANDBOX_TOKEN") or ""
        self.ca_bundle = ca_bundle if ca_bundle is not None else os.environ.get("AID_SANDBOX_CA")

    def _ssl_context(self) -> ssl.SSLContext | None:
        if not self.base_url.startswith("https://"):
            return None
        if self.ca_bundle:
            return ssl.create_default_context(cafile=self.ca_bundle)
        return ssl.create_default_context()

    def request(self, method: str, path: str, *, body: bytes | None = None,
                content_type: str | None = None, timeout: float = 30.0) -> Any:
        """One HTTP call. Returns parsed JSON, or None for an empty body.

        Every failure that is not a script result becomes `SandboxUnreachable`
        with the server's own message attached. A run that dies here should say
        which executor refused it and why, not surface a bare urllib traceback
        four frames deep in the graph.
        """
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        request = urllib.request.Request(url, data=body, method=method)
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        if content_type:
            request.add_header("Content-Type", content_type)

        try:
            with urllib.request.urlopen(request, timeout=timeout,
                                        context=self._ssl_context()) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = _decode_error(exc)
            raise SandboxUnreachable(
                f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SandboxUnreachable(f"{method} {url} -> {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            raise SandboxUnreachable(f"{method} {url} -> {type(exc).__name__}: {exc}") from exc

        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SandboxUnreachable(
                f"{method} {url} -> response was not JSON: {raw[:200]!r}") from exc

    def json(self, method: str, path: str, payload: dict[str, Any],
             *, timeout: float = 30.0) -> Any:
        return self.request(method, path, body=json.dumps(payload).encode("utf-8"),
                            content_type="application/json", timeout=timeout)


class RemoteSandbox:
    """Implements the Sandbox port against an HTTP executor.

    Deliberately shaped like `DockerSandbox` rather than sharing a base class
    with it: the two have the same host-side bookkeeping but genuinely
    different failure modes, and `UnsafeLocalSandbox` already establishes that
    an implementation in this package owns its own `run()`.
    """

    def __init__(self, extract_path: Path, scripts_dir: Path, artifacts_dir: Path,
                 base_url: str | None = None, token: str | None = None,
                 ca_bundle: str | None = None,
                 limits: SandboxLimits | None = None):
        url = (base_url or remote_url() or "").rstrip("/")
        if not url:
            raise ValueError("no sandbox URL: set AID_SANDBOX_URL or pass base_url")

        self._http = _Transport(url, token, ca_bundle)
        self.base_url = self._http.base_url
        self.limits = limits or SandboxLimits()

        self.extract_path = Path(extract_path)
        self.scripts_dir = Path(scripts_dir)
        self.artifacts_dir = Path(artifacts_dir)
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

        self.session_id: str | None = None
        self._uploaded_sha: str | None = None

    # -- lifecycle ---------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """What the executor says about itself. Used by `aid check` and the UI."""
        return self._http.request("GET", "/v1/health", timeout=10.0) or {}

    def start(self) -> None:
        """Open a session and make sure the executor holds this run's extract.

        Idempotent, and re-uploads if the extract changed on disk — a run that
        re-materializes its extract must not be analysed against the previous
        bytes. The hash is what decides, not the file's timestamp.
        """
        digest = _sha256(self.extract_path)

        if self.session_id and self._uploaded_sha == digest:
            return

        if self.session_id is None:
            reply = self._http.json("POST", "/v1/sessions", {
                "limits": asdict(self.limits),
                "extract_sha256": digest,
            }) or {}
            session_id = str(reply.get("session_id") or "").strip()
            if not session_id:
                raise SandboxUnreachable(
                    "executor accepted POST /v1/sessions but returned no session_id")
            self.session_id = session_id

        if digest and self._uploaded_sha != digest:
            self._http.request(
                "PUT", f"/v1/sessions/{self.session_id}/extract",
                body=self.extract_path.read_bytes(),
                content_type="application/octet-stream",
                # Uploading a multi-GB extract over a slow link is not a hang.
                timeout=max(300.0, self.limits.timeout_s * 4),
            )
            self._uploaded_sha = digest

    def close(self) -> None:
        """Release the session. Idempotent, and never raises.

        Called from a `finally` in the runner, where an exception would replace
        whatever actually went wrong with a cleanup error.
        """
        if not self.session_id:
            return
        try:
            self._http.request("DELETE", f"/v1/sessions/{self.session_id}", timeout=15.0)
        except SandboxUnreachable:
            pass
        finally:
            self.session_id = None
            self._uploaded_sha = None

    def __enter__(self) -> "RemoteSandbox":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- execution ---------------------------------------------------------

    def run(self, code: str, purpose: str, script_id: str, *,
            program: str | None = None, tail_marker: str | None = None) -> ScriptRecord:
        stem = script_id.replace("script:", "") or "000"
        # Persisted under this id whether or not it is what executes: it is what
        # a finding citing script:NNN points at. Same rule as DockerSandbox.
        (self.scripts_dir / f"{stem}.py").write_text(code, encoding="utf-8")

        entry = f"{stem}.py"
        if program is not None:
            (self.scripts_dir / NOTEBOOK_FILENAME).write_text(program, encoding="utf-8")
            entry = NOTEBOOK_FILENAME

        out_dir = self.artifacts_dir / stem
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {p for p in self.artifacts_dir.iterdir() if p.is_file()}

        started = time.perf_counter()
        try:
            self.start()
            reply = self._http.json(
                "POST", f"/v1/sessions/{self.session_id}/exec",
                {
                    "entry": entry,
                    # The executor has no bind mount, so the files travel with
                    # the request. Sent whole rather than diffed: a notebook
                    # replay must not depend on the executor having kept state
                    # from an earlier call it may have been restarted since.
                    "files": self._payload_files(),
                    "timeout_s": self.limits.timeout_s,
                    "env": {"AID_ARTIFACTS": "/artifacts"},
                },
                timeout=self.limits.timeout_s + NETWORK_SLACK_S,
            ) or {}
        except SandboxUnreachable as exc:
            # 125 mirrors DockerSandbox's "the sandbox itself failed to start"
            # code, so downstream code that already distinguishes an
            # infrastructure failure from a script failure keeps working.
            return _record(script_id, purpose, code, "", str(exc), 125, [],
                           time.perf_counter() - started)

        stdout = str(reply.get("stdout") or "")
        stderr = str(reply.get("stderr") or "")
        exit_code = int(reply.get("exit_code") or 0)
        duration = float(reply.get("duration_s") or (time.perf_counter() - started))

        if exit_code == 124:
            stderr += (f"\nTIMEOUT: the executor killed this script at "
                       f"{self.limits.timeout_s}s. Reduce the work per script, or "
                       f"aggregate before materialising.")

        written = self._write_artifacts(reply.get("artifacts") or [], out_dir)
        if written:
            stderr += written

        artifacts = _claim_artifacts(self.artifacts_dir, out_dir, before)

        # Slice, then truncate — the truncator cuts from the middle and can eat
        # the boundary the slice depends on. Same order as DockerSandbox.
        replay = stdout
        if tail_marker:
            stdout = slice_after_marker(stdout, tail_marker)
        stdout = _truncate(stdout, self.limits.max_output_chars)
        stderr = _truncate(stderr, self.limits.max_output_chars)

        (self.scripts_dir / f"{stem}.stdout.txt").write_text(stdout, encoding="utf-8")
        (self.scripts_dir / f"{stem}.stderr.txt").write_text(stderr, encoding="utf-8")
        if program is not None:
            (self.scripts_dir / f"{stem}.replay.txt").write_text(
                _truncate(replay, self.limits.max_output_chars), encoding="utf-8")
        (self.scripts_dir / f"{stem}.meta.json").write_text(json.dumps({
            "script_id": script_id, "purpose": purpose, "exit_code": exit_code,
            "duration_s": round(duration, 3), "artifacts": artifacts,
            # The executor, not an image name: "which machine ran this" is the
            # question a replay months from now actually asks.
            "executor": self.base_url, "limits": asdict(self.limits),
            "entry": entry,
            "replay": f"{stem}.replay.txt" if program is not None else None,
        }, indent=2), encoding="utf-8")

        return _record(script_id, purpose, code, stdout, stderr, exit_code,
                       artifacts, duration)

    # -- internals ---------------------------------------------------------

    def _payload_files(self) -> dict[str, str]:
        """The Python the executor needs, by filename.

        Only `.py` — stdout, stderr and meta files live beside the scripts and
        are the host's record, not input. Sending them back would grow every
        request by the size of the whole run's output.
        """
        return {p.name: p.read_text(encoding="utf-8")
                for p in sorted(self.scripts_dir.glob("*.py"))}

    def _write_artifacts(self, artifacts: list[Any], out_dir: Path) -> str:
        """Land the executor's artifacts on disk. Returns a note, or "".

        A bad name or bad base64 is reported into stderr rather than raised:
        the script's own result is the thing being reported, and losing a chart
        must not turn a successful analysis into an infrastructure failure.
        """
        problems: list[str] = []
        budget = MAX_ARTIFACT_BYTES

        for item in artifacts:
            if not isinstance(item, dict):
                problems.append(f"ignored a non-object artifact entry: {item!r:.60}")
                continue
            name = str(item.get("name") or "").strip()
            # The executor is the least trusted component here. A name with a
            # separator or a `..` in it would write outside the run directory,
            # which is the whole attack.
            if not name or "/" in name or "\\" in name or Path(name).name != name:
                problems.append(f"ignored an artifact with an unusable name: {name!r}")
                continue
            try:
                blob = base64.b64decode(str(item.get("content_b64") or ""), validate=True)
            except (binascii.Error, ValueError):
                problems.append(f"ignored {name}: content_b64 was not valid base64")
                continue
            if len(blob) > budget:
                problems.append(f"ignored {name}: artifacts exceeded "
                                f"{MAX_ARTIFACT_BYTES // (1024 * 1024)}MB for this script")
                continue
            budget -= len(blob)
            (out_dir / name).write_bytes(blob)

        return "\n" + "\n".join(problems) if problems else ""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    """Content hash of the extract, or "" before it has been materialized.

    An absent extract is normal: `start()` is called on the first script, and
    the graph materializes before that. Hashing decides re-upload, so being
    wrong here means analysing stale bytes — it reads the file, never a mtime.
    """
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _decode_error(exc: urllib.error.HTTPError) -> str:
    """The server's explanation, if it gave one."""
    try:
        raw = exc.read()
    except Exception:                                    # noqa: BLE001
        return exc.reason or ""
    text = raw.decode("utf-8", "replace").strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:300] or (exc.reason or "")
    if isinstance(parsed, dict):
        for key in ("detail", "message", "error"):
            if parsed.get(key):
                return str(parsed[key])[:300]
    return text[:300]


def _record(script_id: str, purpose: str, code: str, stdout: str, stderr: str,
            exit_code: int, artifacts: list[str], duration: float) -> ScriptRecord:
    return ScriptRecord(script_id=script_id, purpose=purpose, code=code,
                        stdout=stdout, stderr=stderr, exit_code=exit_code,
                        artifacts=artifacts, duration_s=round(duration, 3))
