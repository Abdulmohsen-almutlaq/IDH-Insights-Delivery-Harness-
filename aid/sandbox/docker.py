"""Docker sandbox — the only place model-written code executes.

**One container per RUN, one fresh Python process per SCRIPT.**

That split is the whole design. A container per script cost ~320ms of startup
every time; `docker exec` into a running one costs ~100ms, so a long EDA
session stops paying a container tax it gets nothing for.

What is deliberately NOT shared is the Python process. Each script runs as its
own `python script.py`, so it cannot inherit a DataFrame from an earlier
script. That statelessness is not an oversight — it is what keeps every file
in `runs/<id>/scripts/` independently re-runnable. A script that silently
depended on `df` defined three scripts ago would reproduce nothing, and
"every figure traces to a script that ran" would stop being true.

Continuity, where the agent needs it, comes from replay rather than from a
held-open interpreter. `run(..., program=..., tail_marker=...)` executes a
whole notebook while attributing one cell: `program` is what runs, `code` is
what `script:NNN` is answerable for, and `tail_marker` cuts the returned
stdout down to the attributed cell's own slice. Per-process isolation is
untouched — the notebook is stateful because the file replays, not because
anything survives between execs.

Two jobs, deliberately separated (idea.md §3):

**Security.** `--network=none`, read-only rootfs, the extract bind-mounted
read-only, tmpfs for scratch, memory/CPU/PID caps, non-root, no credentials in
the environment, wall-clock timeout. Every flag is set at container creation,
so `docker exec` cannot weaken them. The database connector never runs in here
— by this point the run is airgapped and the extract is a local file.

**Reproducibility.** A pinned image, every script saved to
`runs/<run_id>/scripts/NNN.py` next to its stdout, stderr and exit code, and
the extract identified by content hash. A run can be re-executed later.

Failure is data, not an exception: a crashed script comes back as a
ScriptRecord with a non-zero exit code so the agent can read the traceback and
correct itself.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from aid.contracts import ScriptRecord
from aid.notebook import NOTEBOOK_FILENAME, boundaries, slice_after_marker

DEFAULT_IMAGE = "aid-sandbox:1"

# Where things land inside the container. The agent's code refers to these
# paths, so they are part of the prompt contract — see prompts.json.
CONTAINER_EXTRACT = "/data/extract.parquet"
CONTAINER_SCRIPTS = "/work/scripts"
CONTAINER_ARTIFACTS = "/artifacts"

_NAME_SAFE = re.compile(r"[^a-zA-Z0-9_.-]")


@dataclass
class SandboxLimits:
    """Resource caps. Every one of these has bitten someone in production."""

    memory: str = "2g"
    cpus: str = "2.0"
    pids: int = 256          # fork bombs
    timeout_s: int = 120     # wall clock, enforced by the host not the container
    tmpfs_size: str = "256m"
    max_output_chars: int = 200_000  # a print() loop must not fill host memory


@dataclass
class DockerSandbox:
    """Implements the Sandbox port."""

    extract_path: Path
    scripts_dir: Path
    artifacts_dir: Path
    image: str = DEFAULT_IMAGE
    limits: SandboxLimits = field(default_factory=SandboxLimits)

    container: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.extract_path = Path(self.extract_path)
        self.scripts_dir = Path(self.scripts_dir)
        self.artifacts_dir = Path(self.artifacts_dir)
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._name = self._container_name()
        atexit.register(self.close)   # backstop; callers should close explicitly

    def _container_name(self) -> str:
        """Unique per sandbox, so concurrent runs never share a container."""
        stem = _NAME_SAFE.sub("-", self.scripts_dir.parent.name)[:48].strip("-.")
        return f"aid-sbx-{stem or 'run'}-{uuid.uuid4().hex[:6]}"

    # -- lifecycle ---------------------------------------------------------

    def _is_running(self) -> bool:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container or self._name],
            capture_output=True, text=True, timeout=15)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def start(self) -> None:
        """Bring up the run's container. Idempotent, and self-healing.

        The liveness check matters because a shared container can die mid-run —
        the OOM killer can take PID 1 if a script exhausts the cgroup. Trusting
        the handle alone would then fail every remaining script in the run.
        """
        if self.container and self._is_running():
            return
        self.container = None
        subprocess.run(["docker", "rm", "-f", self._name], capture_output=True, timeout=30)
        result = subprocess.run(self._create_command(), capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"could not start sandbox container: {result.stderr.strip()}")
        self.container = self._name

    def close(self) -> None:
        """Stop the container. Started with --rm, so stopping removes it."""
        if not self.container:
            return
        subprocess.run(["docker", "rm", "-f", self.container],
                       capture_output=True, timeout=30)
        self.container = None

    def __enter__(self) -> "DockerSandbox":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- the port ----------------------------------------------------------

    def run(self, code: str, purpose: str, script_id: str, *,
            program: str | None = None, tail_marker: str | None = None) -> ScriptRecord:
        stem = script_id.replace("script:", "") or "000"
        submitted = int(stem) if stem.isdigit() else None
        # `code` is persisted under this script id whether or not it is what
        # executes: it is what a finding citing script:NNN points at.
        (self.scripts_dir / f"{stem}.py").write_text(code, encoding="utf-8")

        # Without `program` this executes the single script, even if a notebook
        # from an earlier call is still sitting in the directory. That file is
        # the run's artifact and the handoff between the two EDA agents, so it
        # is never cleaned up here — but it is also never executed by accident.
        entry = f"{stem}.py"
        if program is not None:
            # The scripts directory is bind-mounted live, so writing the
            # notebook here is enough — no new mount, no copy into the
            # container.
            (self.scripts_dir / NOTEBOOK_FILENAME).write_text(program, encoding="utf-8")
            entry = NOTEBOOK_FILENAME

        # Per-script artifact directory, so one script cannot overwrite
        # another's output and the audit trail stays attributable. Created on
        # the host; the parent is bind-mounted, so it appears in the container.
        out_dir = self.artifacts_dir / stem
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {p for p in self.artifacts_dir.iterdir() if p.is_file()}

        started = time.perf_counter()
        try:
            self.start()
        except RuntimeError as exc:
            return self._record(script_id, purpose, code, "", str(exc), 125, [], 0.0)
        except FileNotFoundError:
            return self._record(script_id, purpose, code, "",
                                "docker executable not found on PATH", 127, [], 0.0)

        try:
            completed = subprocess.run(
                self._exec_command(entry),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                # Backstop only. The real kill happens inside the container via
                # `timeout`, because killing the host-side `docker exec` would
                # otherwise leave the script running in the container.
                timeout=self.limits.timeout_s + 15,
            )
            stdout, stderr, exit_code = completed.stdout, completed.stderr, completed.returncode
            elapsed = time.perf_counter() - started
            # 124 = coreutils timeout. 137 = SIGKILL, which is ambiguous: it is
            # either the --kill-after backstop or the OOM killer. Elapsed time
            # disambiguates, and mislabelling an OOM as a timeout would send
            # the agent off shrinking a time window when the real fix is to
            # process the data in chunks.
            if exit_code == 124 or (exit_code == 137 and elapsed >= self.limits.timeout_s):
                exit_code = 124
                stderr += self._timeout_note(stdout, tail_marker, submitted)
            elif exit_code == 137:
                stderr += (f"\nOUT OF MEMORY: killed after {elapsed:.1f}s against a "
                           f"{self.limits.memory} limit. Process the data in chunks, select "
                           f"fewer columns, or aggregate before materialising.")
        except subprocess.TimeoutExpired as exc:
            # The in-container timeout failed to fire; the container itself is
            # suspect, so replace it rather than exec into it again.
            stdout = _decode(exc.stdout)
            stderr = (_decode(exc.stderr) +
                      self._timeout_note(stdout, tail_marker, submitted) +
                      "\nThe sandbox was restarted.")
            exit_code = 124
            self.close()
        duration = time.perf_counter() - started

        artifacts = _claim_artifacts(self.artifacts_dir, out_dir, before)

        # Slice, then truncate. The truncator cuts from the middle, so doing it
        # the other way round can eat the boundary the slice depends on and
        # hand this cell the whole replay log — see slice_after_marker.
        replay = stdout
        if tail_marker:
            stdout = slice_after_marker(stdout, tail_marker)

        stdout = _truncate(stdout, self.limits.max_output_chars)
        stderr = _truncate(stderr, self.limits.max_output_chars)

        # idea.md §3: the script, its output and its exit code all persist
        # together. A replay months later needs all three, and a run whose
        # output lives only in memory is not auditable.
        (self.scripts_dir / f"{stem}.stdout.txt").write_text(stdout, encoding="utf-8")
        (self.scripts_dir / f"{stem}.stderr.txt").write_text(stderr, encoding="utf-8")
        if program is not None:
            # stdout.txt holds this cell's slice, so the full replay needs its
            # own file — otherwise the only record of what the notebook did on
            # this turn is the part that was cut away.
            (self.scripts_dir / f"{stem}.replay.txt").write_text(
                _truncate(replay, self.limits.max_output_chars), encoding="utf-8")
        (self.scripts_dir / f"{stem}.meta.json").write_text(json.dumps({
            "script_id": script_id, "purpose": purpose, "exit_code": exit_code,
            "duration_s": round(duration, 3), "artifacts": artifacts,
            "image": self.image, "limits": asdict(self.limits),
            "entry": entry,
            "replay": f"{stem}.replay.txt" if program is not None else None,
        }, indent=2), encoding="utf-8")

        return self._record(script_id, purpose, code, stdout, stderr,
                            exit_code, artifacts, duration)

    # -- internals ---------------------------------------------------------


    def _host_path(self, path: Path) -> str:
        """The path the HOST daemon will see for a directory this process sees.

        Normally the same string. It differs in exactly one deployment: the
        executor (`aid.sandbox.server`) runs inside a container and asks the
        host's daemon to start sandbox containers. `-v` is resolved by that
        daemon, on the host — so a path that is real inside the executor is
        meaningless to it, and the mount silently comes up empty. That is the
        failure this translates away.

        Both variables must be set, and they name the two ends of one bind
        mount the executor itself was started with.
        """
        resolved = path.resolve()
        inside = os.environ.get("AID_SANDBOX_CONTAINER_ROOT")
        outside = os.environ.get("AID_SANDBOX_HOST_ROOT")
        if not (inside and outside):
            return str(resolved)
        try:
            relative = resolved.relative_to(inside)
        except ValueError:
            # Outside the shared mount: untranslatable, and guessing would
            # produce a path that exists on neither side.
            return str(resolved)
        return outside.rstrip("/\\") + "/" + relative.as_posix()

    def _create_command(self) -> list[str]:
        """Start the run's container.

        Every isolation flag is set HERE, once. `docker exec` inherits the
        container's network, user, capabilities and cgroup limits and cannot
        loosen any of them, so a persistent container is exactly as constrained
        as a per-script one.
        """
        lim = self.limits
        return [
            "docker", "run", "-d", "--rm", "--name", self._name,
            # --- isolation -------------------------------------------------
            "--network=none",              # no egress, at all
            "--read-only",                 # rootfs immutable
            "--cap-drop=ALL",              # no capabilities
            "--security-opt=no-new-privileges",
            "--user=10001:10001",          # non-root, matches the image
            # --- resources -------------------------------------------------
            # Shared by every script in the run. A process that exits releases
            # its memory, so one heavy script does not starve the next; a
            # process that leaks is killed by the cgroup, not the host.
            f"--memory={lim.memory}",
            f"--memory-swap={lim.memory}",  # equal to memory => swap disabled
            f"--cpus={lim.cpus}",
            f"--pids-limit={lim.pids}",
            # --- filesystem ------------------------------------------------
            # The extract is read-only. A script that tries to mutate its own
            # input fails loudly rather than corrupting the audit trail.
            "-v", f"{self._host_path(self.extract_path)}:{CONTAINER_EXTRACT}:ro",
            # The whole scripts directory, read-only. Bind mounts are live, so
            # a script written on the host after the container started is
            # visible immediately — no per-script mount needed.
            "-v", f"{self._host_path(self.scripts_dir)}:{CONTAINER_SCRIPTS}:ro",
            "-v", f"{self._host_path(self.artifacts_dir)}:{CONTAINER_ARTIFACTS}",
            # /tmp must be writable for matplotlib config and any scratch file.
            "--tmpfs", f"/tmp:rw,noexec,nosuid,size={lim.tmpfs_size}",
            # --- no credentials reach the container ------------------------
            "--env", "MPLBACKEND=Agg",
            "--env", "MPLCONFIGDIR=/tmp/mpl",
            "--env", "PYTHONUNBUFFERED=1",
            "--env", "HOME=/tmp",
            # PID 1 does nothing but keep the container alive between execs.
            "--entrypoint", "sleep",
            self.image,
            "infinity",
        ]

    def _exec_command(self, entry: str) -> list[str]:
        """Run one file as its own process inside the running container.

        `timeout` runs INSIDE the container so a runaway script is killed where
        it lives. Killing the host-side `docker exec` would orphan it.

        AID_ARTIFACTS is the artifacts ROOT, not the per-script directory: the
        notebook preamble's `artifact_path()` appends the running cell's own
        NNN, so pointing this at a per-script directory would nest a second
        one. A bare /artifacts write is claimed into the script's folder after
        the fact instead.
        """
        return [
            "docker", "exec",
            "--workdir", "/tmp",
            "--env", f"AID_ARTIFACTS={CONTAINER_ARTIFACTS}",
            self.container or self._name,
            # TERM first so Python can unwind and flush what it printed, then
            # KILL 5s later as the backstop. `--signal=KILL` alone would report
            # 137 instead of coreutils' documented 124 for a timeout.
            "timeout", "--kill-after=5", str(self.limits.timeout_s),
            "python", f"{CONTAINER_SCRIPTS}/{entry}",
        ]

    def _timeout_note(self, replay: str, tail_marker: str | None,
                      submitted: int | None) -> str:
        """Say where the budget went, not just that it ran out.

        Under replay a run that is comfortable at cell 3 can time out at cell
        12 without cell 12 being expensive, and the old message — "reduce the
        work per script" — would then send the agent to shrink the one cell
        that was not the problem. Worse, the kill can land in a cell the agent
        did not just write, so an accurate "this cell is slow" is still
        misleading. Comparing the cell that was running against the one being
        submitted settles that without a heuristic. The numbers are stated
        unconditionally; only the closing advice branches.
        """
        limit = self.limits.timeout_s
        reached = boundaries(replay, tail_marker) if tail_marker else []
        if not reached:
            return (f"\nTIMEOUT: killed after {limit}s. "
                    f"Reduce the work per script — sample, aggregate, or narrow the window.")

        index, started_at = reached[-1]
        left = max(limit - started_at, 0.0)
        note = (f"\nTIMEOUT: killed after {limit}s, inside cell {index:03d}. "
                f"Replaying the {len(reached) - 1} cell(s) before it took {started_at:.1f}s "
                f"of the {limit}s budget, leaving cell {index:03d} about {left:.1f}s.")
        if submitted is not None and index != submitted:
            note += (f" That is not the cell you just submitted (script:{submitted:03d}) — "
                     f"the run died replaying earlier work, which happens every turn. "
                     f"Cell {index:03d} is what needs to get cheaper.")
        elif started_at >= limit / 2:
            note += (" Most of the budget went on replaying the cells before this one, so "
                     "consolidating or cheapening them buys more than shrinking this cell.")
        else:
            note += (" This cell is the cost. Reduce its work — sample, aggregate, or "
                     "narrow the window.")
        return note

    @staticmethod
    def _record(script_id: str, purpose: str, code: str, stdout: str, stderr: str,
                exit_code: int, artifacts: list[str], duration: float) -> ScriptRecord:
        return ScriptRecord(script_id=script_id, purpose=purpose, code=code,
                            stdout=stdout, stderr=stderr, exit_code=exit_code,
                            artifacts=artifacts, duration_s=round(duration, 3))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _claim_artifacts(artifacts_dir: Path, out_dir: Path, before: set[Path]) -> list[str]:
    """Move whatever this script wrote at the artifacts root into its folder.

    The prompt promises scripts a writable `/artifacts`, and that has to keep
    meaning the same thing whether or not the container is shared. Since a
    persistent container cannot re-mount a per-script directory, the run's
    artifacts directory is mounted instead and new files are claimed here by
    set difference — not by timestamp, which would be guesswork.

    The root is empty again afterwards, so two scripts writing `chart.png` can
    never collide.

    Under the notebook model this is the FALLBACK, not the main path. A cell
    that calls `artifact_path()` writes straight into its own directory and is
    never seen here — which is the point: a bare root write in cell 3 re-fires
    on every later turn and gets re-claimed into whichever cell is running now,
    so the same figure accumulates one copy per turn. Shared by both sandboxes
    so that behaviour cannot drift between them.
    """
    for path in sorted(artifacts_dir.iterdir()):
        if path.is_file() and path not in before:
            target = out_dir / path.name
            if target.exists():
                target.unlink()
            path.replace(target)
    return sorted(str(p.relative_to(artifacts_dir))
                  for p in out_dir.rglob("*") if p.is_file())


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return (text[:half] + f"\n\n... [{len(text) - limit:,} chars elided] ...\n\n" + text[-half:])


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True,
                              timeout=15).returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def image_exists(image: str = DEFAULT_IMAGE) -> bool:
    try:
        result = subprocess.run(["docker", "image", "inspect", image],
                                capture_output=True, timeout=15)
        return result.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


def build_image(image: str = DEFAULT_IMAGE, context: Path | None = None) -> None:
    """Build the pinned sandbox image. Run once; rebuild only on a pin change."""
    context = context or Path(__file__).resolve().parent.parent.parent / "docker" / "sandbox"
    subprocess.run(["docker", "build", "-t", image, str(context)], check=True)


# --------------------------------------------------------------------------
# local escape hatch
# --------------------------------------------------------------------------


class UnsafeLocalSandbox:
    """No isolation whatsoever. Development only.

    Gated on the DATA, not on the output destination: the danger is unsandboxed
    model-written code running against real company data, regardless of where
    the resulting brief goes. This refuses unless the extract lives under a
    directory explicitly marked as fixtures.
    """

    def __init__(self, extract_path: Path, scripts_dir: Path, artifacts_dir: Path,
                 fixtures_root: Path, timeout_s: int = 120):
        self.extract_path = Path(extract_path).resolve()
        self.scripts_dir = Path(scripts_dir)
        self.artifacts_dir = Path(artifacts_dir)
        self.timeout_s = timeout_s
        fixtures_root = Path(fixtures_root).resolve()

        if not self.extract_path.is_relative_to(fixtures_root):
            raise PermissionError(
                f"UnsafeLocalSandbox refused: extract {self.extract_path} is not under "
                f"{fixtures_root}. Unsandboxed execution is only permitted against "
                f"fixture data. Use DockerSandbox for anything else."
            )
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def close(self) -> None:
        """Nothing is held open — each script is a plain subprocess."""

    def run(self, code: str, purpose: str, script_id: str, *,
            program: str | None = None, tail_marker: str | None = None) -> ScriptRecord:
        import os
        import sys

        stem = script_id.replace("script:", "") or "000"
        (self.scripts_dir / f"{stem}.py").write_text(code, encoding="utf-8")
        entry = self.scripts_dir / f"{stem}.py"
        if program is not None:
            entry = self.scripts_dir / NOTEBOOK_FILENAME
            entry.write_text(program, encoding="utf-8")

        out_dir = self.artifacts_dir / stem
        out_dir.mkdir(parents=True, exist_ok=True)
        before = {p for p in self.artifacts_dir.iterdir() if p.is_file()}

        # AID_ARTIFACTS is the ROOT, matching DockerSandbox: artifact_path()
        # appends the running cell's own NNN. Pointing it at out_dir would
        # nest a second one, and would also make dev runs and container runs
        # lay artifacts out differently — the one place they must not.
        env = {**os.environ, "AID_EXTRACT": str(self.extract_path),
               "AID_ARTIFACTS": str(self.artifacts_dir), "MPLBACKEND": "Agg"}
        started = time.perf_counter()
        with tempfile.TemporaryDirectory() as cwd:
            try:
                completed = subprocess.run(
                    [sys.executable, str(entry)], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=self.timeout_s,
                    cwd=cwd, env=env,
                )
                stdout, stderr, code_ = completed.stdout, completed.stderr, completed.returncode
            except subprocess.TimeoutExpired as exc:
                stdout, stderr, code_ = _decode(exc.stdout), _decode(exc.stderr), 124

        artifacts = _claim_artifacts(self.artifacts_dir, out_dir, before)

        if program is not None:
            (self.scripts_dir / f"{stem}.replay.txt").write_text(
                _truncate(stdout, 200_000), encoding="utf-8")
        if tail_marker:
            stdout = slice_after_marker(stdout, tail_marker)

        return ScriptRecord(script_id=script_id, purpose=purpose, code=code,
                            stdout=_truncate(stdout, 200_000),
                            stderr=_truncate(stderr, 200_000),
                            exit_code=code_, artifacts=artifacts,
                            duration_s=round(time.perf_counter() - started, 3))
