"""The analysis session: one notebook, cells accepted only if they ran.

These go through the real sandbox on purpose. The failure this whole design
must not introduce is a fail-open invariant suite, and it can only appear when
a real replay produces a log holding one result line per cell. A fake sandbox
would prove that the fake slices correctly.

Skipped when Docker or the image is unavailable.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import polars as pl
import pytest

from aid.contracts import ControlTotal, ExtractManifest, Materiality, Watch
from aid.graph.nodes.analysis import _AnalysisSession
from aid.notebook import NOTEBOOK_FILENAME, Notebook
from aid.ports import Deps
from aid.sandbox import DEFAULT_IMAGE, DockerSandbox, docker_available, image_exists

pytestmark = pytest.mark.skipif(
    not (docker_available() and image_exists(DEFAULT_IMAGE)),
    reason=f"needs docker + `docker build -t {DEFAULT_IMAGE} docker/sandbox`",
)

WATCH = Watch(
    id="w", schedule="0 8 * * MON", question="did revenue move?",
    datasets=["orders"], dimensions=["state"], required_columns=["state", "revenue"],
    materiality=Materiality(min_relative_change=0.10, min_absolute_value=5000),
    control_totals=[ControlTotal(metric="total_revenue", column="revenue",
                                 agg="sum", tolerance=0.001)],
)

# The fixture frame: 4 rows, revenue summing to 1950.0.
TOTAL_REVENUE = 1950.0


@pytest.fixture
def run_dir(tmp_path):
    extract = tmp_path / "extract.parquet"
    pl.DataFrame({"state": ["SP", "RJ", "MG", "SP"],
                  "revenue": [1000.0, 500.0, 250.0, 200.0]}).write_parquet(extract)
    return tmp_path


@pytest.fixture
def make_session(run_dir):
    """Sessions sharing one run directory, as the two EDA nodes do."""
    built: list[DockerSandbox] = []

    def _make(section: str = "eda_shape") -> _AnalysisSession:
        sandbox = DockerSandbox(
            extract_path=run_dir / "extract.parquet",
            scripts_dir=run_dir / "scripts",
            artifacts_dir=run_dir / "artifacts",
        )
        built.append(sandbox)
        deps = Deps(db=SimpleNamespace(), sandbox=sandbox,
                    llm=SimpleNamespace(), run_dir=run_dir)
        state = {
            "watch": WATCH,
            "manifest": ExtractManifest(
                run_id="r1", view_name="v", view_sql="SELECT 1",
                extract_path=str(run_dir / "extract.parquet"), sha256="abc",
                row_count=4, created_at=datetime.now(timezone.utc)),
            "semantics": None,
            "control_totals_expected": {"total_revenue": TOTAL_REVENUE},
        }
        return _AnalysisSession(state, deps, start_index=0, section=section)

    yield _make
    for sandbox in built:
        sandbox.close()


def _named(result: dict) -> dict:
    """Invariant observations keyed by name. They read `[FAIL] <name>: <detail>`,
    and a name can itself contain `::`, so split on the colon-space."""
    out = {}
    for line in result["invariants"]:
        out[line.split("] ", 1)[-1].partition(": ")[0]] = line
    return out


def _emit(total: float) -> str:
    return (f"emit_result(rows=4, totals={{'total_revenue': {total}}}, "
            f"date_min='2024-01', date_max='2024-03', duplicate_keys=0)")


# --------------------------------------------------------------------------
# the fail-open bug — the reason any of this is careful
# --------------------------------------------------------------------------


def test_a_cell_that_prints_no_result_fails_instead_of_inheriting_one(make_session):
    """Under replay, cell 2's raw output contains cell 1's AID_RESULT line, and
    `parse_result_block` takes the last line it is given. If the slice were
    wrong this would PASS — and row_count_sanity, every control_total and
    date_coverage would be rubber stamps for the rest of the run."""
    session = make_session()
    first = session.run_cell(_emit(TOTAL_REVENUE), "establish the total")
    assert first["status"] == "ok", first

    second = session.run_cell("print('this cell computes nothing checkable')", "prose only")

    assert second["status"] == "error"
    names = _named(second)
    assert "result_block" in names
    assert "printed no" in names["result_block"]


def test_a_cell_printing_a_wrong_total_fails_on_its_own_number(make_session):
    """The other half: the slice must carry THIS cell's line, not the previous
    correct one. A passing control total here would mean the check is reading
    an earlier cell's answer."""
    session = make_session()
    assert session.run_cell(_emit(TOTAL_REVENUE), "correct total")["status"] == "ok"

    wrong = session.run_cell(_emit(TOTAL_REVENUE * 2), "double-counted total")

    assert wrong["status"] == "error"
    assert "FAIL" in _named(wrong)["control_total::total_revenue"]


# --------------------------------------------------------------------------
# one notebook, appended to only when a cell ran
# --------------------------------------------------------------------------


def test_a_later_cell_calls_what_an_earlier_one_defined(make_session):
    session = make_session()
    session.run_cell("def total():\n    return sql('SELECT SUM(revenue) s FROM {t}')['s'][0]",
                     "a helper worth defining once")

    result = session.run_cell("print('TOTAL', total())", "use it")

    assert session.scripts[-1].ok, session.scripts[-1].stderr
    assert "TOTAL 1950.0" in result["summary"]
    assert "script:001" in result["notebook"] and "script:002" in result["notebook"]


def test_a_failed_cell_never_reaches_the_file(make_session):
    """The sandbox writes the CANDIDATE notebook before it execs, so a rejected
    cell is on disk for the duration of the run. If the session did not put the
    accepted notebook back, the next agent would restore a file that crashes."""
    session = make_session()
    session.run_cell("good = 1", "define something")

    bad = session.run_cell("raise ValueError('deliberate')", "a cell that raises")

    assert bad["status"] == "error"
    assert "NOT added to the notebook" in " ".join(bad["next_actions"])
    on_disk = (session.deps.scripts_dir() / NOTEBOOK_FILENAME).read_text(encoding="utf-8")
    assert "deliberate" not in on_disk
    assert "good = 1" in on_disk


def test_a_rejected_cell_keeps_its_index(make_session):
    """script:002 named the failed attempt, so the next cell is 003. The gap is
    correct — renumbering would re-point any citation of script:002."""
    session = make_session()
    session.run_cell("good = 1", "first")
    session.run_cell("raise ValueError('deliberate')", "rejected")

    third = session.run_cell("print('GOOD', good)", "carries on")

    assert third["script_id"] == "script:003"
    assert "GOOD 1" in third["summary"]
    assert [s.script_id for s in session.scripts] == ["script:001", "script:002", "script:003"]


def test_the_rejected_attempt_is_still_on_disk_under_its_own_id(make_session):
    """Rejection is not erasure. The code, its stderr and its non-zero exit
    code stay together under 002 so the attempt remains auditable."""
    session = make_session()
    session.run_cell("raise ValueError('deliberate')", "rejected")

    scripts = session.deps.scripts_dir()
    assert (scripts / "001.py").read_text(encoding="utf-8") == "raise ValueError('deliberate')"
    assert "deliberate" in (scripts / "001.stderr.txt").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# the handoff between the two agents
# --------------------------------------------------------------------------


def test_the_second_agent_inherits_the_first_agents_notebook(make_session):
    """`eda_hypothesis` gets a fresh session and RunState carries no notebook,
    so the file on disk is the entire handoff mechanism."""
    shape = make_session("eda_shape")
    shape.run_cell("def total():\n    return 1950.0", "helper defined by the first agent")

    hypothesis = make_session("eda_hypothesis")
    result = hypothesis.run_cell("print('INHERITED', total())", "call it from the second agent")

    assert hypothesis.scripts[-1].ok, hypothesis.scripts[-1].stderr
    assert "INHERITED 1950.0" in result["summary"]
    assert result["script_id"] == "script:002"

    source = (hypothesis.deps.scripts_dir() / NOTEBOOK_FILENAME).read_text(encoding="utf-8")
    assert "# eda_shape" in source and "# eda_hypothesis" in source


def test_the_second_agent_does_not_reuse_a_rejected_index(make_session):
    """The restored source cannot show a rejected cell — it never got in. The
    scripts directory can, and that is where `spent` comes from."""
    shape = make_session("eda_shape")
    shape.run_cell("kept = 1", "accepted")
    shape.run_cell("raise ValueError('deliberate')", "rejected as script:002")

    hypothesis = make_session("eda_hypothesis")

    assert hypothesis.notebook.next_index() == 3


def test_the_spent_index_comes_from_the_scripts_directory_not_start_index(make_session):
    """Pinning which of the two paths is load-bearing. `start_index` is 0 here
    and there is no notebook to restore, so only the glob over `NNN.py` can
    know that 001 and 002 are gone."""
    session = make_session()
    scripts = session.deps.scripts_dir()
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "001.py").write_text("x = 1", encoding="utf-8")
    (scripts / "002.py").write_text("y = 2", encoding="utf-8")

    assert session.index == 0
    assert session.notebook.next_index() == 3
    assert session.notebook.cells == []


def test_an_infrastructure_failure_does_not_leave_the_candidate_on_disk(make_session):
    """`run` must not raise on analysis failure — but a dead docker daemon is
    not an analysis failure. The sandbox has already written the candidate by
    then, so the accepted notebook has to go back before the exception leaves."""
    session = make_session()
    session.run_cell("kept = 1", "accepted")

    def _explode(*args, **kwargs):
        raise RuntimeError("docker daemon went away")

    session.deps.sandbox.run = _explode
    with pytest.raises(RuntimeError, match="docker daemon"):
        session.run_cell("this_cell = 'never accepted'", "dies mid-flight")

    on_disk = (session.deps.scripts_dir() / NOTEBOOK_FILENAME).read_text(encoding="utf-8")
    assert "never accepted" not in on_disk
    assert "kept = 1" in on_disk
    # The attempt still consumed its index.
    assert session.notebook.next_index() == 3


def test_the_finished_notebook_runs_top_to_bottom(make_session):
    """'One file, and it runs' — the sharpest claim in the design. Replayed
    here through the sandbox rather than on the host, so it needs no host
    duckdb, but it is the same file and the same top-to-bottom execution."""
    session = make_session()
    session.run_cell("rows = sql('SELECT COUNT(*) n FROM {t}')['n'][0]", "count")
    session.run_cell("raise ValueError('discarded')", "rejected in the middle")
    session.run_cell(_emit(TOTAL_REVENUE), "the result")

    source = (session.deps.scripts_dir() / NOTEBOOK_FILENAME).read_text(encoding="utf-8")
    restored = Notebook.restore(source, session.nonce, "AID_RESULT:")
    assert [c.index for c in restored.cells] == [1, 3]

    replayed = session.deps.sandbox.run("", "replay the finished file", "script:900",
                                        program=source)
    assert replayed.ok, replayed.stderr
    assert replayed.stdout.count("AID_RESULT:") == 1
