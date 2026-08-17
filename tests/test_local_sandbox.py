"""UnsafeLocalSandbox — the dev escape hatch.

Separate from `test_sandbox.py` because that module is skipped wholesale when
Docker is unavailable, and this implementation is exactly the one that runs
when Docker is not in the picture. It is also the one most likely to rot: no
production run uses it, so a signature change here fails silently on `aid run
--scripted` rather than in CI.
"""

from __future__ import annotations

import os

import pytest

from aid.notebook import Notebook, marker_prefix, new_nonce
from aid.sandbox.docker import UnsafeLocalSandbox

MARKER = "AID_RESULT:"


@pytest.fixture
def sandbox(tmp_path):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    extract = fixtures / "extract.parquet"
    extract.write_bytes(b"not really parquet; no test here reads it")
    return UnsafeLocalSandbox(
        extract_path=extract,
        scripts_dir=tmp_path / "scripts",
        artifacts_dir=tmp_path / "artifacts",
        fixtures_root=fixtures,
        timeout_s=60,
    )


@pytest.fixture
def notebook():
    nonce = new_nonce()
    return Notebook(nonce=nonce, result_marker=MARKER), marker_prefix(nonce)


def _run_cell(sandbox, book, marker, code, purpose="cell"):
    index = book.next_index()
    record = sandbox.run(code, purpose, f"script:{index:03d}",
                         program=book.candidate(index, code, purpose),
                         tail_marker=marker)
    if record.ok:
        book.append(index, code, purpose)
    else:
        book.reject(index)
    return record


def test_it_refuses_an_extract_outside_the_fixtures_root(tmp_path):
    """The gate is on the DATA, not the output. Unsandboxed model-written code
    may only ever run against fixtures."""
    real = tmp_path / "real" / "extract.parquet"
    real.parent.mkdir()
    real.write_bytes(b"")

    with pytest.raises(PermissionError, match="fixture data"):
        UnsafeLocalSandbox(extract_path=real, scripts_dir=tmp_path / "s",
                           artifacts_dir=tmp_path / "a",
                           fixtures_root=tmp_path / "fixtures")


def test_a_standalone_script_still_runs(sandbox):
    rec = sandbox.run("print('hello')", "smoke", "script:001")
    assert rec.ok, rec.stderr
    assert "hello" in rec.stdout
    assert (sandbox.scripts_dir / "001.py").read_text(encoding="utf-8") == "print('hello')"


def test_the_notebook_replays_and_only_the_cell_is_attributed(sandbox, notebook):
    """The failure this guards against: writing `program` to NNN.py, so a dev
    run's `scripts/002.py` holds the whole notebook and a citation of
    script:002 points at every cell in the run."""
    book, marker = notebook
    _run_cell(sandbox, book, marker, "def helper():\n    return 'from cell one'")
    rec = _run_cell(sandbox, book, marker, "print(helper())")

    assert rec.ok, rec.stderr
    assert "from cell one" in rec.stdout
    assert rec.code == "print(helper())"
    assert (sandbox.scripts_dir / "002.py").read_text(encoding="utf-8") == "print(helper())"
    assert "def helper():" in (sandbox.scripts_dir / "notebook.py").read_text(encoding="utf-8")


def test_stdout_is_sliced_and_the_full_replay_is_kept(sandbox, notebook):
    book, marker = notebook
    _run_cell(sandbox, book, marker, f"print('{MARKER}', 'cell one result')")
    rec = _run_cell(sandbox, book, marker, "print('cell two says nothing checkable')")

    assert MARKER not in rec.stdout, "cell 2 inherited cell 1's result line"
    assert MARKER in (sandbox.scripts_dir / "002.replay.txt").read_text(encoding="utf-8")


def test_a_replayed_figure_is_written_once_under_its_own_cell(sandbox, notebook):
    """AID_ARTIFACTS points at the artifacts ROOT here, as it does under
    Docker: `artifact_path()` appends the running cell's own NNN. Pointing it
    at the per-script directory instead would nest a second one and lay dev
    runs out differently from container runs."""
    book, marker = notebook
    _run_cell(sandbox, book, marker,
              "open(artifact_path('chart.png'), 'w').write('figure')")
    _run_cell(sandbox, book, marker, "print('two')")
    _run_cell(sandbox, book, marker, "print('three')")

    copies = list(sandbox.artifacts_dir.rglob("chart.png"))
    assert copies == [sandbox.artifacts_dir / "001" / "chart.png"]


def test_a_bare_artifacts_write_is_still_claimed_by_the_script(sandbox):
    """The fallback for code that ignores artifact_path. Moving AID_ARTIFACTS
    to the root would otherwise strand these files where nothing lists them."""
    rec = sandbox.run(
        "import os\n"
        "open(os.path.join(os.environ['AID_ARTIFACTS'], 'stray.txt'), 'w').write('x')\n",
        "bare write", "script:007")

    assert rec.ok, rec.stderr
    assert rec.artifacts == [os.path.join("007", "stray.txt")]
    assert (sandbox.artifacts_dir / "007" / "stray.txt").read_text() == "x"
