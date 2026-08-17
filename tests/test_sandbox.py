"""Sandbox isolation tests.

These are the negative tests from idea.md: each must fail LOUDLY, not silently.
A sandbox that lets network egress through, or lets a script mutate its own
input, makes every downstream guarantee void — so these are the highest-value
tests in the repo.

Skipped when Docker or the image is unavailable.
"""

from __future__ import annotations

import subprocess

import polars as pl
import pytest

from aid.notebook import Notebook, marker_prefix, new_nonce
from aid.sandbox import DEFAULT_IMAGE, DockerSandbox, SandboxLimits, docker_available, image_exists

pytestmark = pytest.mark.skipif(
    not (docker_available() and image_exists(DEFAULT_IMAGE)),
    reason=f"needs docker + `docker build -t {DEFAULT_IMAGE} docker/sandbox`",
)


@pytest.fixture
def make_sandbox(tmp_path):
    """Builds sandboxes and guarantees their containers are torn down.

    One container now serves a whole run, so a test that forgets to close
    leaks a running container rather than nothing.
    """
    built: list[DockerSandbox] = []

    def _make(limits: SandboxLimits | None = None, **frame) -> DockerSandbox:
        extract = tmp_path / f"extract{len(built)}.parquet"
        pl.DataFrame(frame or {"x": [1]}).write_parquet(extract)
        sb = DockerSandbox(
            extract_path=extract,
            scripts_dir=tmp_path / f"scripts{len(built)}",
            artifacts_dir=tmp_path / f"artifacts{len(built)}",
            limits=limits or SandboxLimits(timeout_s=60, memory="1g"),
        )
        built.append(sb)
        return sb

    yield _make
    for sb in built:
        sb.close()


@pytest.fixture
def sandbox(make_sandbox):
    return make_sandbox(
        state=["SP", "RJ", "MG", "SP"],
        revenue=[1000.0, 500.0, 250.0, 200.0],
    )


# --------------------------------------------------------------------------
# it works at all
# --------------------------------------------------------------------------


def test_runs_a_script_and_captures_stdout(sandbox):
    rec = sandbox.run("print('hello from the sandbox')", "smoke", "script:001")
    assert rec.ok, rec.stderr
    assert "hello from the sandbox" in rec.stdout


def test_reads_the_mounted_extract(sandbox):
    rec = sandbox.run(
        "import polars as pl\n"
        "df = pl.read_parquet('/data/extract.parquet')\n"
        "print('ROWS', df.height)\n"
        "print('TOTAL', df['revenue'].sum())\n",
        "read extract", "script:002")
    assert rec.ok, rec.stderr
    assert "ROWS 4" in rec.stdout
    assert "TOTAL 1950.0" in rec.stdout


def test_the_analysis_stack_is_present(sandbox):
    rec = sandbox.run(
        "import polars, pandas, numpy, scipy, statsmodels, sklearn, pyarrow, duckdb, matplotlib\n"
        "print('IMPORTS OK')\n",
        "library check", "script:003")
    assert rec.ok, rec.stderr
    assert "IMPORTS OK" in rec.stdout


def test_duckdb_can_query_the_parquet_in_place(sandbox):
    """SQL is often the natural language for EDA, and it costs nothing in
    safety here — the database is long gone by this point."""
    rec = sandbox.run(
        "import duckdb\n"
        "r = duckdb.sql(\"SELECT state, SUM(revenue) t FROM '/data/extract.parquet' "
        "GROUP BY 1 ORDER BY 2 DESC\").fetchall()\n"
        "print('TOP', r[0])\n",
        "duckdb", "script:004")
    assert rec.ok, rec.stderr
    assert "('SP', 1200.0)" in rec.stdout


# --------------------------------------------------------------------------
# isolation — the tests that actually matter
# --------------------------------------------------------------------------


def test_network_egress_is_impossible(sandbox):
    """--network=none. If this ever passes, the sandbox is not a sandbox."""
    rec = sandbox.run(
        "import urllib.request\n"
        "urllib.request.urlopen('https://example.com', timeout=10)\n"
        "print('LEAKED')\n",
        "network probe", "script:005")
    assert not rec.ok
    assert "LEAKED" not in rec.stdout


def test_dns_resolution_also_fails(sandbox):
    rec = sandbox.run(
        "import socket\n"
        "socket.gethostbyname('example.com')\n"
        "print('RESOLVED')\n",
        "dns probe", "script:006")
    assert not rec.ok
    assert "RESOLVED" not in rec.stdout


def test_the_extract_cannot_be_modified(sandbox):
    """Mounted :ro. A script that mutates its own input would silently destroy
    the audit trail — the hash in the manifest would no longer describe the
    bytes the analysis ran against."""
    rec = sandbox.run(
        "open('/data/extract.parquet', 'wb').write(b'destroyed')\n"
        "print('OVERWROTE')\n",
        "write probe", "script:007")
    assert not rec.ok
    assert "OVERWROTE" not in rec.stdout


def test_the_root_filesystem_is_read_only(sandbox):
    rec = sandbox.run(
        "open('/usr/local/lib/backdoor.py', 'w').write('x')\n"
        "print('WROTE TO ROOTFS')\n",
        "rootfs probe", "script:008")
    assert not rec.ok
    assert "WROTE TO ROOTFS" not in rec.stdout


def test_runs_as_a_non_root_user(sandbox):
    rec = sandbox.run("import os; print('UID', os.getuid())", "uid", "script:009")
    assert rec.ok, rec.stderr
    assert "UID 10001" in rec.stdout
    assert "UID 0" not in rec.stdout


# --------------------------------------------------------------------------
# resource limits
# --------------------------------------------------------------------------


def test_a_runaway_script_is_killed_by_the_timeout(make_sandbox):
    """The kill happens INSIDE the container via `timeout`. Killing the
    host-side `docker exec` would leave the script running in a container that
    the next script then execs into."""
    sb = make_sandbox(SandboxLimits(timeout_s=5))

    rec = sb.run("import time\nwhile True: time.sleep(1)\n", "infinite loop", "script:010")
    assert rec.exit_code == 124
    assert "TIMEOUT" in rec.stderr
    assert rec.duration_s < 30


def test_the_sandbox_survives_a_timeout_and_keeps_working(make_sandbox):
    """A shared container must not be poisoned by one runaway script."""
    sb = make_sandbox(SandboxLimits(timeout_s=5))

    assert sb.run("import time\nwhile True: time.sleep(1)\n", "hang", "script:001").exit_code == 124
    after = sb.run("print('STILL ALIVE')", "recover", "script:002")
    assert after.ok, after.stderr
    assert "STILL ALIVE" in after.stdout


def test_a_memory_bomb_is_killed_not_swapped(make_sandbox):
    """memory-swap == memory disables swap, so the OOM killer fires instead of
    the host thrashing."""
    sb = make_sandbox(SandboxLimits(memory="256m", timeout_s=60))

    rec = sb.run(
        "blob = bytearray()\n"
        "while True: blob.extend(bytearray(50_000_000))\n",
        "memory bomb", "script:011")
    assert not rec.ok
    # An OOM must not be reported as a timeout: the fix is chunking, not a
    # narrower window, and the agent acts on this message.
    assert rec.exit_code != 124
    assert "OUT OF MEMORY" in rec.stderr


def test_the_sandbox_recovers_if_the_container_dies(sandbox):
    """A shared container can be killed out from under the run. The next
    script must transparently get a new one rather than failing."""
    sandbox.run("print('first')", "start it", "script:001")
    subprocess.run(["docker", "rm", "-f", sandbox.container], capture_output=True, timeout=30)

    rec = sandbox.run("print('RECOVERED')", "after the container died", "script:002")
    assert rec.ok, rec.stderr
    assert "RECOVERED" in rec.stdout


# --------------------------------------------------------------------------
# failure is an observation, not an exception
# --------------------------------------------------------------------------


def test_a_crash_comes_back_as_a_record_with_the_traceback(sandbox):
    """The agent needs to read the error and correct itself. Raising here would
    kill the run instead."""
    rec = sandbox.run("raise ValueError('deliberate failure')", "crash", "script:012")
    assert not rec.ok
    assert rec.exit_code != 0
    assert "ValueError" in rec.stderr
    assert "deliberate failure" in rec.stderr


def test_artifacts_written_by_the_script_are_collected(sandbox):
    rec = sandbox.run(
        "import matplotlib; matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3]); plt.savefig('/artifacts/chart.png')\n"
        "open('/artifacts/summary.txt', 'w').write('done')\n"
        "print('SAVED')\n",
        "artifacts", "script:013")
    assert rec.ok, rec.stderr
    assert any(a.endswith("chart.png") for a in rec.artifacts), rec.artifacts
    assert any(a.endswith("summary.txt") for a in rec.artifacts), rec.artifacts


def test_the_script_is_persisted_for_replay(sandbox):
    code = "print('reproducible')"
    sandbox.run(code, "persistence", "script:014")
    assert (sandbox.scripts_dir / "014.py").read_text(encoding="utf-8") == code


def test_enormous_output_is_truncated_not_streamed_into_memory(make_sandbox):
    sb = make_sandbox(SandboxLimits(timeout_s=60, max_output_chars=5_000))

    rec = sb.run("print('A' * 500_000)", "output flood", "script:015")
    assert len(rec.stdout) < 20_000
    assert "elided" in rec.stdout


# --------------------------------------------------------------------------
# one container per run, one process per script
# --------------------------------------------------------------------------


def test_scripts_share_one_container(sandbox):
    """The reason for the change: ~320ms of container startup per script
    became ~100ms per exec."""
    sandbox.run("print(1)", "first", "script:001")
    first = sandbox.container
    sandbox.run("print(2)", "second", "script:002")

    assert first is not None
    assert sandbox.container == first


def test_scripts_do_not_share_python_state(sandbox):
    """Statelessness is the point, not a limitation. If script 5 could inherit
    a DataFrame from script 2, neither would be independently re-runnable and
    'every figure traces to a script that ran' would stop being true."""
    sandbox.run("leaked = 'from the previous script'", "define", "script:001")
    rec = sandbox.run("print(leaked)", "read it back", "script:002")

    assert not rec.ok
    assert "NameError" in rec.stderr


def test_artifacts_are_attributed_to_the_script_that_wrote_them(sandbox):
    """Both scripts write /artifacts/out.txt; each file must land in its own
    folder rather than one silently overwriting the other."""
    sandbox.run("open('/artifacts/out.txt','w').write('first')", "a", "script:001")
    sandbox.run("open('/artifacts/out.txt','w').write('second')", "b", "script:002")

    assert (sandbox.artifacts_dir / "001" / "out.txt").read_text() == "first"
    assert (sandbox.artifacts_dir / "002" / "out.txt").read_text() == "second"


# --------------------------------------------------------------------------
# the notebook model: one cell attributed, the whole file replayed
# --------------------------------------------------------------------------


@pytest.fixture
def notebook():
    """A run's notebook, with the marker the sandbox will slice on."""
    nonce = new_nonce()
    return Notebook(nonce=nonce, result_marker="AID_RESULT:"), marker_prefix(nonce)


def _run_cell(sandbox, book, marker, code, purpose="cell"):
    """Append a cell the way the session will: run the candidate, keep on success."""
    index = book.next_index()
    record = sandbox.run(code, purpose, f"script:{index:03d}",
                         program=book.candidate(index, code, purpose),
                         tail_marker=marker)
    if record.ok:
        book.append(index, code, purpose)
    else:
        book.reject(index)
    return record


def test_a_later_cell_uses_what_an_earlier_one_defined(sandbox, notebook):
    """The whole point. Statefulness without a held-open interpreter: cell 1's
    function is in scope in cell 2 because cell 1 ran again."""
    book, marker = notebook
    assert _run_cell(sandbox, book, marker, "def total():\n    return sql('SELECT SUM(revenue) s FROM {t}')['s'][0]").ok

    rec = _run_cell(sandbox, book, marker, "print('TOTAL', total())")

    assert rec.ok, rec.stderr
    assert "TOTAL 1950.0" in rec.stdout


def test_the_cell_is_attributed_and_the_notebook_is_what_ran(sandbox, notebook):
    book, marker = notebook
    _run_cell(sandbox, book, marker, "first = 'defined in cell 1'")
    rec = _run_cell(sandbox, book, marker, "print(first)")

    # ScriptRecord.code and scripts/NNN.py hold the CELL — that is what a
    # finding citing script:002 points at.
    assert rec.code == "print(first)"
    assert (sandbox.scripts_dir / "002.py").read_text(encoding="utf-8") == "print(first)"
    # notebook.py holds the program that actually executed.
    written = (sandbox.scripts_dir / "notebook.py").read_text(encoding="utf-8")
    assert "first = 'defined in cell 1'" in written
    assert "print(first)" in written


def test_stdout_is_this_cells_slice_and_the_replay_is_kept_beside_it(sandbox, notebook):
    book, marker = notebook
    _run_cell(sandbox, book, marker, "print('FROM CELL ONE')")
    rec = _run_cell(sandbox, book, marker, "print('FROM CELL TWO')")

    assert "FROM CELL TWO" in rec.stdout
    assert "FROM CELL ONE" not in rec.stdout, "cell 1's output leaked into cell 2's record"

    replay = (sandbox.scripts_dir / "002.replay.txt").read_text(encoding="utf-8")
    assert "FROM CELL ONE" in replay and "FROM CELL TWO" in replay
    # api.py's has_result_line reads stdout.txt, so it must hold the slice too.
    assert "FROM CELL ONE" not in (sandbox.scripts_dir / "002.stdout.txt").read_text(encoding="utf-8")


def test_a_cell_that_prints_no_result_does_not_inherit_an_earlier_one(sandbox, notebook):
    """The fail-open bug this whole design must not introduce.
    `parse_result_block` takes the LAST AID_RESULT line it is given; under
    replay the full log holds one per cell. If the slice were wrong, every
    control_total and row_count_sanity would pass against stale numbers."""
    book, marker = notebook
    _run_cell(sandbox, book, marker, "emit_result(rows=4, totals={'revenue': 1950.0})")
    rec = _run_cell(sandbox, book, marker, "print('this cell computes nothing checkable')")

    assert rec.ok, rec.stderr
    assert "AID_RESULT" not in rec.stdout


def test_a_replayed_figure_stays_in_one_place(sandbox, notebook):
    """`artifact_path` earns its keep here. A bare /artifacts write in cell 1
    would be re-claimed on every later turn, leaving one copy of the same
    figure under 001/, 002/ and 003/ and giving report.py phantom uncited
    figures to count."""
    book, marker = notebook
    _run_cell(sandbox, book, marker,
              "open(artifact_path('chart.png'), 'w').write('figure from cell 1')")
    _run_cell(sandbox, book, marker, "print('cell two')")
    rec = _run_cell(sandbox, book, marker, "print('cell three')")

    copies = sorted(p for p in sandbox.artifacts_dir.rglob("chart.png"))
    assert len(copies) == 1, copies
    assert copies[0] == sandbox.artifacts_dir / "001" / "chart.png"
    assert copies[0].read_text() == "figure from cell 1"
    # And cell 3 claims nothing it did not write.
    assert rec.artifacts == []


def test_a_failed_cell_leaves_the_notebook_runnable(sandbox, notebook):
    """Rejection is what keeps `python notebook.py` green: the cell runs, the
    traceback comes back, and the file is not appended to."""
    book, marker = notebook
    _run_cell(sandbox, book, marker, "good = 1")
    bad = _run_cell(sandbox, book, marker, "raise ValueError('deliberate')")

    assert not bad.ok
    assert "deliberate" in bad.stderr
    assert [c.index for c in book.cells] == [1]

    # 002 was spent failing; the next accepted cell is 003, and the gap is
    # correct — renumbering would re-point any citation of script:002.
    rec = _run_cell(sandbox, book, marker, "print('GOOD', good)")
    assert rec.ok, rec.stderr
    assert rec.script_id == "script:003"
    assert "GOOD 1" in rec.stdout


def test_the_timeout_names_the_cell_and_what_replay_cost(make_sandbox, notebook):
    """The old message said 'reduce the work per script'. Under replay that is
    the wrong instruction when the cost is the cells before this one."""
    sb = make_sandbox(SandboxLimits(timeout_s=8))
    book, marker = notebook

    assert _run_cell(sb, book, marker, "import time; time.sleep(6)", "slow setup").ok
    rec = _run_cell(sb, book, marker, "import time; time.sleep(30)", "hangs")

    assert rec.exit_code == 124
    assert "cell 002" in rec.stderr, rec.stderr
    assert "Replaying the 1 cell(s) before it" in rec.stderr, rec.stderr
    assert "consolidating or cheapening them" in rec.stderr, rec.stderr


def test_the_timeout_says_so_when_it_died_in_someone_elses_cell(make_sandbox, notebook):
    """The kill can land while replaying work this agent did not write.

    `eda_hypothesis` inherits `eda_shape`'s notebook, so its very first cell
    pays for every cell the first agent left behind. Telling it to reduce
    'this cell' would be accurate about cell 001 and useless to whoever just
    wrote cell 002.
    """
    sb = make_sandbox(SandboxLimits(timeout_s=6))
    book, marker = notebook
    book.append(1, "import time; time.sleep(30)", "inherited, and slow")

    rec = _run_cell(sb, book, marker, "print('cheap')", "the cell just written")

    assert rec.exit_code == 124
    assert "inside cell 001" in rec.stderr, rec.stderr
    assert "not the cell you just submitted (script:002)" in rec.stderr, rec.stderr


def test_a_standalone_script_still_gets_the_old_timeout_advice(make_sandbox):
    """No notebook, no boundaries, no replay to blame."""
    sb = make_sandbox(SandboxLimits(timeout_s=5))

    rec = sb.run("import time\nwhile True: time.sleep(1)\n", "hang", "script:001")

    assert rec.exit_code == 124
    assert "Reduce the work per script" in rec.stderr


def test_a_run_without_a_program_executes_only_that_script(sandbox, notebook):
    """A stale notebook.py is never executed by accident. It is the run's
    artifact and the handoff between the two EDA agents, so it stays on disk —
    but a caller that omits `program` gets exactly the script it passed."""
    book, marker = notebook
    _run_cell(sandbox, book, marker, "defined_in_a_cell = 1")
    assert (sandbox.scripts_dir / "notebook.py").exists()

    rec = sandbox.run("print(defined_in_a_cell)", "no program", "script:099")

    assert not rec.ok
    assert "NameError" in rec.stderr


def test_close_is_idempotent(sandbox):
    sandbox.run("print('x')", "start it", "script:001")
    sandbox.close()
    sandbox.close()
    assert sandbox.container is None


def test_the_sandbox_restarts_after_being_closed(sandbox):
    sandbox.run("print('before')", "a", "script:001")
    sandbox.close()
    rec = sandbox.run("print('after')", "b", "script:002")
    assert rec.ok, rec.stderr
    assert "after" in rec.stdout
