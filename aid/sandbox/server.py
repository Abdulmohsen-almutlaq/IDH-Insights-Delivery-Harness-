"""The executor — the server side of the remote sandbox protocol.

Runs as its own container (`docker/executor/Dockerfile`, `sandbox` in
docker-compose) and gives you a URL to paste into `AID_SANDBOX_URL`.

It does NOT execute anything itself. Every request is handed to the same
`DockerSandbox` the local path uses, so it spawns a real `aid-sandbox:1`
container with `--network=none`, a read-only root, a non-root user and the
usual caps. That is why this container mounts the Docker socket: it is a
scheduler, not a runtime.

    +-------------+  HTTP   +----------+  docker run  +--------------+
    |  aid (host) |-------->| executor |------------->| aid-sandbox  |
    +-------------+         +----------+              | no network   |
                                                      +--------------+

Stdlib only — no FastAPI — so the image stays small and the executor has no
dependency the sandbox image does not already carry.

    python -m aid.sandbox.server --port 8091

`AID_SANDBOX_TOKEN` set here is the token clients must present. Unset, the
executor accepts anything that can reach it, which is only acceptable on a
private network.

It also builds the sandbox image on request (`POST /v1/build`), because the host
that needs the image is this one and the operator asking for it is usually
looking at a browser somewhere else. Readiness reports the image separately from
the socket: "no Docker here" and "Docker is fine, nobody built the image" are one
button apart and must not arrive as the same green tick.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aid.sandbox.docker import (
    DEFAULT_IMAGE,
    DockerSandbox,
    SandboxLimits,
    docker_available,
    image_exists,
)

# One request body cannot exceed this. The extract upload is streamed past it;
# this caps the JSON, where a malicious `files` map is the only unbounded field.
MAX_JSON_BYTES = 64 * 1024 * 1024

# A cold build compiles nothing but downloads scipy, sklearn and matplotlib, so
# minutes is normal and the ceiling only exists to stop a wedged build holding
# the slot forever.
BUILD_TIMEOUT_S = 1800

# Enough of `docker build` to see which step failed, not the whole transcript.
BUILD_LOG_TAIL = 4000

_sessions: dict[str, dict] = {}
_lock = threading.Lock()


def _token() -> str:
    return (os.environ.get("AID_SANDBOX_TOKEN") or "").strip()


# --------------------------------------------------------------------------
# readiness
# --------------------------------------------------------------------------
#
# `image_exists` forks a `docker image inspect` process with a 15s timeout, and
# both the compose healthcheck (every 30s, 5s timeout) and the setup page's poll
# land on `/v1/health`. Probing on every one of those makes the health endpoint
# race its own healthcheck.
#
# So the answer is cached — but for a bounded time, never indefinitely. An
# earlier version here cached a positive answer forever on the reasoning that an
# image does not stop existing. It does: `docker image rm` and `docker system
# prune` are ordinary, and after either one this reported ready until it was
# restarted. A stale yes is the same lie as no check at all, just rarer and
# therefore harder to diagnose.
IMAGE_CACHE_S = 30.0

_image_seen_at = 0.0
_image_seen = False
_image_lock = threading.Lock()


def _image_present(fresh: bool = False) -> bool:
    """Is the sandbox image on this host?

    `fresh` skips the cache. Sessions pass it: opening one is rare and its
    answer gates real work, so it is worth a subprocess. Health polls do not.
    """
    global _image_seen, _image_seen_at

    now = time.monotonic()
    with _image_lock:
        if not fresh and now - _image_seen_at < IMAGE_CACHE_S:
            return _image_seen

    present = image_exists(DEFAULT_IMAGE)
    with _image_lock:
        _image_seen, _image_seen_at = present, time.monotonic()
    return present


def _readiness(fresh: bool = False) -> dict:
    """Why a session would fail before one is opened.

    One function, two callers: `/v1/health` renders it and `_open_session`
    enforces it. Split them and the executor reports ready while refusing work —
    which is the exact failure this whole change exists to remove.
    """
    if not docker_available():
        return {"ok": False, "docker": False, "image_present": False,
                "detail": "the executor cannot reach its Docker socket"}
    if not _image_present(fresh=fresh):
        return {"ok": False, "docker": True, "image_present": False,
                "detail": (f"the sandbox image {DEFAULT_IMAGE} is missing on the executor "
                           f"host — POST /v1/build, or run `aid build` there")}
    return {"ok": True, "docker": True, "image_present": True, "detail": None}


# --------------------------------------------------------------------------
# building the sandbox image
# --------------------------------------------------------------------------

_build: dict | None = None
_build_lock = threading.Lock()


def _build_context() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "docker" / "sandbox"


def _start_build() -> dict:
    """Begin a build, or hand back the one already running.

    Returns immediately: a cold build is minutes, and holding the connection
    open for it means a dropped socket loses all visibility into work that is
    still happening. The caller polls `/v1/build/<id>`.

    A second request joins the first rather than failing. Two builds against one
    tag is the thing to prevent; telling an operator who clicked twice that they
    did something wrong is not.
    """
    global _build

    with _build_lock:
        if _build is not None and _build["state"] == "running":
            return dict(_build)
        _build = {
            "build_id": uuid.uuid4().hex[:12],
            "state": "running",
            "image": DEFAULT_IMAGE,
            "detail": None,
            "log_tail": "",
        }
        record = _build

    threading.Thread(target=_run_build, args=(record,),
                     name=f"aid-build-{record['build_id']}", daemon=True).start()
    return dict(record)


def _run_build(record: dict) -> None:
    context = _build_context()
    try:
        if not context.is_dir():
            # The executor image is built from `docker/executor/Dockerfile`,
            # which has to COPY this context in. An image built before that line
            # existed serves this endpoint and has nothing to build from, so say
            # which image is stale rather than surfacing a bare ENOENT.
            record["state"] = "failed"
            record["detail"] = (
                f"no build context at {context}: this executor image predates the build "
                f"endpoint. Rebuild it with `docker compose build sandbox`.")
            return

        # check=False deliberately: a failed build is a state this reports, not
        # an exception. The log tail below is the only useful thing about it.
        proc = subprocess.run(["docker", "build", "-t", DEFAULT_IMAGE, str(context)],
                              capture_output=True, text=True, check=False,
                              timeout=BUILD_TIMEOUT_S)
        record["log_tail"] = ((proc.stdout or "") + (proc.stderr or ""))[-BUILD_LOG_TAIL:]

        if proc.returncode != 0:
            record["state"] = "failed"
            record["detail"] = f"docker build exited {proc.returncode}"
            return

        # Re-probe rather than believing the exit code. A zero exit and a
        # missing tag would leave the cache asserting an image nobody can run.
        if not _image_present(fresh=True):
            record["state"] = "failed"
            record["detail"] = (f"docker build succeeded but {DEFAULT_IMAGE} is still not "
                                f"present on this host")
            return

        record["state"] = "done"
        record["detail"] = None
    except subprocess.TimeoutExpired:
        record["state"] = "failed"
        record["detail"] = f"docker build did not finish within {BUILD_TIMEOUT_S}s"
    except (OSError, subprocess.SubprocessError) as exc:      # pragma: no cover - host failure
        record["state"] = "failed"
        record["detail"] = f"{type(exc).__name__}: {exc}"


def _build_status(build_id: str | None) -> dict | None:
    with _build_lock:
        if _build is None:
            return None
        if build_id and _build["build_id"] != build_id:
            return None
        return dict(_build)


class Handler(BaseHTTPRequestHandler):
    server_version = "aid-executor/1"

    # -- plumbing ----------------------------------------------------------

    def log_message(self, fmt, *args):
        # One line per request, without the client address: this sits behind a
        # network boundary and its log is an operations tool, not an audit log.
        print(f"executor {fmt % args}", flush=True)

    def _authorized(self) -> bool:
        expected = _token()
        if not expected:
            return True
        header = self.headers.get("Authorization") or ""
        # Constant time: the token is a shared secret and a length-leaking
        # compare is free to fix here.
        return hmac.compare_digest(header.strip(), f"Bearer {expected}")

    def _send(self, code: int, payload: dict | None = None) -> None:
        raw = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(code)
        if raw:
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _read(self, limit: int) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ValueError(f"body of {length} bytes exceeds the {limit} byte limit")
        return self.rfile.read(length)

    def _session(self) -> tuple[str, dict] | None:
        parts = [p for p in self.path.split("/") if p]
        if len(parts) < 3 or parts[0] != "v1" or parts[1] != "sessions":
            return None
        with _lock:
            found = _sessions.get(parts[2])
        return (parts[2], found) if found else None

    # -- routes ------------------------------------------------------------

    def do_GET(self):
        path = self.path.rstrip("/")

        if path.startswith("/v1/build"):
            if not self._authorized():
                return self._send(401, {"detail": "bad or missing bearer token"})
            parts = [p for p in path.split("/") if p]
            status = _build_status(parts[2] if len(parts) > 2 else None)
            if status is None:
                return self._send(404, {"detail": "no such build"})
            return self._send(200, status)

        if path != "/v1/health":
            return self._send(404, {"detail": "no such path"})

        ready = _readiness()
        building = (_build or {}).get("state") == "running"
        self._send(200, {
            "ok": ready["ok"],
            "image": DEFAULT_IMAGE,
            # Reported separately from `ok` so a client can tell "no Docker at
            # all" from "Docker is fine, the image was never built" — the second
            # is one button away and the first is not.
            "image_present": ready["image_present"],
            "buildable": ready["docker"],
            "building": building,
            "detail": ready["detail"],
            "sessions": len(_sessions),
        })

    def do_POST(self):
        if not self._authorized():
            return self._send(401, {"detail": "bad or missing bearer token"})

        try:
            body = json.loads(self._read(MAX_JSON_BYTES) or b"{}")
        except ValueError as exc:
            return self._send(413 if "exceeds" in str(exc) else 400, {"detail": str(exc)})

        if self.path.rstrip("/") == "/v1/build":
            return self._send(202, _start_build())
        if self.path.rstrip("/") == "/v1/sessions":
            return self._open_session(body)
        if self.path.endswith("/exec"):
            return self._exec(body)
        self._send(404, {"detail": "no such path"})

    def do_PUT(self):
        if not self._authorized():
            return self._send(401, {"detail": "bad or missing bearer token"})
        found = self._session()
        if not found or not self.path.endswith("/extract"):
            return self._send(404, {"detail": "no such session"})

        _, session = found
        length = int(self.headers.get("Content-Length") or 0)
        # Streamed to disk in blocks: an extract is routinely gigabytes and must
        # never be held whole in the executor's memory.
        with open(session["extract"], "wb") as handle:
            remaining = length
            while remaining > 0:
                block = self.rfile.read(min(1 << 20, remaining))
                if not block:
                    break
                handle.write(block)
                remaining -= len(block)
        self._send(204)

    def do_DELETE(self):
        if not self._authorized():
            return self._send(401, {"detail": "bad or missing bearer token"})
        found = self._session()
        if not found:
            return self._send(404, {"detail": "no such session"})

        session_id, session = found
        try:
            session["sandbox"].close()
        finally:
            shutil.rmtree(session["dir"], ignore_errors=True)
            with _lock:
                _sessions.pop(session_id, None)
        self._send(204)

    # -- work --------------------------------------------------------------

    def _open_session(self, body: dict) -> None:
        # Checked here and not only on `/v1/health`: a client holding a health
        # reply from thirty seconds ago would otherwise get a session, upload an
        # extract, and discover the missing image as a raw `docker run` failure
        # several calls later. Refusing at the door names the actual problem.
        ready = _readiness(fresh=True)
        if not ready["ok"]:
            return self._send(409, {"detail": ready["detail"]})

        session_id = uuid.uuid4().hex[:12]
        # Under the shared mount when there is one: the sandbox containers are
        # started by the HOST daemon, so a session directory the host cannot see
        # would come up as an empty mount and every script would fail to open.
        base = os.environ.get("AID_SANDBOX_CONTAINER_ROOT") or None
        if base:
            Path(base).mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix=f"aid-exec-{session_id}-", dir=base))

        # The client's limits are accepted as a REQUEST, not an instruction: a
        # caller may lower them, never raise them past what this executor was
        # deployed with. Otherwise the caps are decided by whoever calls.
        ceiling = SandboxLimits()
        asked = body.get("limits") or {}
        limits = SandboxLimits(
            memory=ceiling.memory,
            cpus=ceiling.cpus,
            pids=ceiling.pids,
            timeout_s=min(int(asked.get("timeout_s") or ceiling.timeout_s), ceiling.timeout_s),
            tmpfs_size=ceiling.tmpfs_size,
            max_output_chars=ceiling.max_output_chars,
        )

        sandbox = DockerSandbox(
            extract_path=root / "extract.parquet",
            scripts_dir=root / "scripts",
            artifacts_dir=root / "artifacts",
            limits=limits,
        )
        with _lock:
            _sessions[session_id] = {
                "dir": root, "sandbox": sandbox,
                "extract": root / "extract.parquet",
                "artifacts": root / "artifacts",
            }
        self._send(200, {"session_id": session_id, "limits": limits.__dict__})

    def _exec(self, body: dict) -> None:
        found = self._session()
        if not found:
            return self._send(404, {"detail": "no such session"})
        _, session = found

        entry = str(body.get("entry") or "").strip()
        # The client names a file it also sends. Anything with a separator in it
        # would write outside the session directory.
        if not entry or Path(entry).name != entry:
            return self._send(422, {"detail": f"unusable entry name: {entry!r}"})

        scripts = Path(session["sandbox"].scripts_dir)
        scripts.mkdir(parents=True, exist_ok=True)
        for name, text in (body.get("files") or {}).items():
            if Path(name).name != name:
                return self._send(422, {"detail": f"unusable file name: {name!r}"})
            (scripts / name).write_text(str(text), encoding="utf-8")

        script_id = Path(entry).stem
        before = _artifact_files(session["artifacts"])
        record = session["sandbox"].run(
            (scripts / entry).read_text(encoding="utf-8"),
            purpose="remote", script_id=script_id,
        )

        self._send(200, {
            "exit_code": record.exit_code,
            "stdout": record.stdout,
            "stderr": record.stderr,
            "duration_s": record.duration_s,
            "artifacts": _collect_artifacts(session["artifacts"], before),
        })


def _artifact_files(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()} if root.is_dir() else set()


def _collect_artifacts(root: Path, before: set[Path]) -> list[dict]:
    """Whatever this exec newly wrote, base64'd back to the caller.

    The AID host is where the audit trail lives, so an artifact that stays here
    is an artifact nobody will ever find.
    """
    out = []
    for path in sorted(_artifact_files(root) - before):
        out.append({"name": path.name,
                    "content_b64": base64.b64encode(path.read_bytes()).decode()})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("AID_EXECUTOR_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("AID_EXECUTOR_PORT", "8091")))
    args = parser.parse_args()

    inside = os.environ.get("AID_SANDBOX_CONTAINER_ROOT")
    outside = os.environ.get("AID_SANDBOX_HOST_ROOT")
    if bool(inside) != bool(outside):
        print("WARNING: AID_SANDBOX_CONTAINER_ROOT and AID_SANDBOX_HOST_ROOT name the two "
              "ends of one bind mount and only work as a pair; one is set without the "
              "other, so bind mounts will resolve to the wrong place.", flush=True)

    if not _token():
        print("WARNING: no AID_SANDBOX_TOKEN set — anything that can reach this port "
              "can run code here. Only acceptable on a private network.", flush=True)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"aid executor listening on http://{args.host}:{args.port}", flush=True)
    ready = _readiness()
    print(f"  sandbox image: {DEFAULT_IMAGE}  docker: "
          f"{'reachable' if ready['docker'] else 'UNREACHABLE'}  image: "
          f"{'present' if ready['image_present'] else 'MISSING'}", flush=True)
    if not ready["ok"]:
        print(f"  NOT READY: {ready['detail']}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
