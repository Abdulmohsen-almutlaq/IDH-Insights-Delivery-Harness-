"""Tests for the run notebook — assembly, restoration, and stdout slicing.

Pure text handling, so everything here runs without Docker. Two failures are
worth more than the rest and drive most of the file:

* the boundary marker is built twice — once by `marker_for`, once by the
  `cell()` body inside the preamble — and if they drift `slice_last_cell`
  returns the wrong slice, which makes the invariant suite fail open;
* `restore` is the handoff between the two EDA agents, so a cell it drops,
  renumbers, or subtly rewrites is a citation pointing at the wrong code.
"""

from __future__ import annotations

import contextlib
import io

from aid.notebook import (
    CONTAINER_EXTRACT,
    Notebook,
    cells_reached,
    marker_for,
    preamble_for_prompt,
    render_preamble,
    slice_last_cell,
)

NONCE = "deadbeef"
MARKER = "AID_RESULT:"


def _book() -> Notebook:
    return Notebook(nonce=NONCE, result_marker=MARKER)


def _exec_preamble() -> dict:
    """Run the preamble for real and hand back its namespace.

    EXTRACT and ARTIFACTS are read at exec time, so any monkeypatching of the
    environment has to happen before this call.
    """
    namespace: dict = {}
    exec(compile(render_preamble(NONCE, MARKER), "notebook.py", "exec"), namespace)
    return namespace


# --------------------------------------------------------------------------
# the preamble is a real program
# --------------------------------------------------------------------------


def test_preamble_executes_and_its_cell_marker_matches_marker_for():
    """The one test that catches drift between the two marker constructions.

    Running `cell()` for real also proves the preamble compiles at all and
    that its literal braces survived `.format()`.
    """
    namespace = _exec_preamble()

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        namespace["cell"](7)
    out = buffer.getvalue()

    assert marker_for(NONCE, 7) in out
    reached = cells_reached(out, NONCE)
    assert [index for index, _ in reached] == [7]
    assert reached[0][1] >= 0.0
    assert slice_last_cell(out + "tail\n", NONCE) == "tail\n"


def test_emit_result_formats_only_what_it_is_given():
    namespace = _exec_preamble()

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        namespace["emit_result"](3, {"revenue": 10.5}, "2024-01-01", "2024-03-31", 0)
    line = buffer.getvalue().strip()

    assert line.startswith(MARKER)
    import json

    assert json.loads(line[len(MARKER):]) == {
        "rows": 3,
        "totals": {"revenue": 10.5},
        "date_min": "2024-01-01",
        "date_max": "2024-03-31",
        "duplicate_keys": 0,
    }


def test_artifact_path_routes_each_cell_to_its_own_directory(tmp_path, monkeypatch):
    """Why this helper exists: `_claim_artifacts` diffs the artifacts root, so
    under replay cell 3's figure would look new on every later turn and be
    re-attributed to whichever cell is running. Per-cell directories make a
    replayed savefig overwrite its own file instead."""
    monkeypatch.setenv("AID_ARTIFACTS", str(tmp_path))
    namespace = _exec_preamble()

    namespace["cell"](3)
    third = namespace["artifact_path"]("chart.png")
    namespace["cell"](7)
    seventh = namespace["artifact_path"]("chart.png")

    assert third == str(tmp_path / "003" / "chart.png")
    assert seventh == str(tmp_path / "007" / "chart.png")
    assert (tmp_path / "003").is_dir() and (tmp_path / "007").is_dir()


def test_extract_defaults_to_the_container_path_and_the_env_var_wins(monkeypatch):
    """The fallback is what lets a finished notebook replay on the host."""
    monkeypatch.delenv("AID_EXTRACT", raising=False)
    assert _exec_preamble()["EXTRACT"] == CONTAINER_EXTRACT

    monkeypatch.setenv("AID_EXTRACT", "/elsewhere/extract.parquet")
    assert _exec_preamble()["EXTRACT"] == "/elsewhere/extract.parquet"


def test_prompt_view_hides_the_nonce():
    """Eliding `cell()`'s body is the whole reason that function exists."""
    shown = preamble_for_prompt(NONCE, MARKER)
    assert NONCE not in shown
    assert "def artifact_path(name):" in shown
    assert "def emit_result(" in shown


# --------------------------------------------------------------------------
# assembly
# --------------------------------------------------------------------------


def test_source_carries_headers_and_cell_calls():
    book = _book()
    book.append(1, "print('a')", purpose="count the rows")
    src = book.source()

    assert "# --- script:001 — count the rows" in src
    assert "cell(1)" in src
    assert "print('a')" in src


def test_candidate_does_not_mutate_the_notebook():
    book = _book()
    book.append(1, "x = 1")
    before = book.source()

    candidate = book.candidate(2, "y = 2")

    assert "y = 2" in candidate
    assert book.source() == before
    assert book.next_index() == 2


def test_next_index_follows_the_last_accepted_cell():
    book = _book()
    assert book.next_index() == 1
    book.append(1, "x = 1")
    # script:002 was rejected, so it is spent — the next attempt is 003.
    book.append(3, "y = 3")
    assert book.next_index() == 4


def test_a_rejected_index_is_never_handed_out_again():
    """`script:002` must name exactly one attempt for its lifetime. Reusing it
    would silently re-point any citation of it at different code."""
    book = _book()
    book.append(1, "x = 1")

    book.reject(book.next_index())        # 002 ran, failed, was discarded

    assert book.next_index() == 3
    book.append(3, "y = 3")
    assert [c.index for c in book.cells] == [1, 3]


def test_restore_cannot_see_rejections_so_the_caller_supplies_them():
    """A rejected cell never reached the file, so the source is silent about
    it. Without `spent`, the second agent's first cell reuses the index of the
    first agent's last failed attempt."""
    first = _book()
    first.append(1, "x = 1")
    first.reject(2)

    assert Notebook.restore(first.source(), NONCE, MARKER).next_index() == 2
    assert Notebook.restore(first.source(), NONCE, MARKER, spent=2).next_index() == 3


def test_outline_names_every_accepted_cell():
    book = _book()
    assert "empty" in book.outline()
    book.append(1, "x = 1", purpose="load the extract")
    book.append(2, "y = 2")
    lines = book.outline().splitlines()
    assert lines[0] == "script:001  load the extract"
    assert lines[1].startswith("script:002")


# --------------------------------------------------------------------------
# restore — the handoff between the two EDA agents
# --------------------------------------------------------------------------


def _adversarial_book() -> Notebook:
    book = _book()
    book.open_section("eda_shape")
    book.append(1, "\ndef helper():\n    return 1\n", purpose="define a helper")
    book.append(2, "# --- script:999 not a real header\nprint(helper())")
    book.open_section("eda_hypothesis")
    # 003 was rejected; its index stays spent.
    book.append(4, "", purpose="deliberately empty — the cell did its work in a comment")
    book.append(5, "print('done')", purpose="a purpose with — an em dash in it")
    return book


def test_restore_round_trips_the_rendered_source():
    original = _adversarial_book()
    restored = Notebook.restore(original.source(), NONCE, MARKER)
    assert restored.source() == original.source()


def test_restore_recovers_indices_purposes_and_code():
    original = _adversarial_book()
    restored = Notebook.restore(original.source(), NONCE, MARKER)

    assert [c.index for c in restored.cells] == [1, 2, 4, 5]
    assert restored.next_index() == 6
    assert restored.cells[0].purpose == "define a helper"
    assert restored.cells[0].code == "\ndef helper():\n    return 1"
    assert restored.cells[1].code.startswith("# --- script:999")
    assert restored.cells[2].code == ""
    assert restored.cells[3].purpose == "a purpose with — an em dash in it"


def test_restore_keeps_section_banners():
    original = _adversarial_book()
    restored = Notebook.restore(original.source(), NONCE, MARKER)
    assert restored.sections() == {1: "eda_shape", 4: "eda_hypothesis"}


def test_a_section_survives_a_rejected_first_attempt():
    """The title attaches to the cell that lands, not to the index that was
    spent failing — otherwise a rejected opening cell erases the banner."""
    book = _book()
    book.append(1, "x = 1")
    book.open_section("eda_hypothesis")
    # script:002 was attempted here and rejected.
    book.append(3, "y = 3")

    assert book.sections() == {3: "eda_hypothesis"}
    assert "# eda_hypothesis" in book.source()


def test_restore_survives_crlf_line_endings():
    """The notebook is written on Windows and read back across a bind mount."""
    original = _adversarial_book()
    crlf = original.source().replace("\n", "\r\n")
    assert Notebook.restore(crlf, NONCE, MARKER).source() == original.source()


def test_restore_of_a_bare_preamble_is_empty():
    restored = Notebook.restore(render_preamble(NONCE, MARKER), NONCE, MARKER)
    assert restored.cells == []
    assert restored.next_index() == 1


def test_a_restored_notebook_keeps_appending_where_the_first_agent_stopped():
    first = _book()
    first.open_section("eda_shape")
    first.append(1, "def helper():\n    return 1", purpose="shared helper")

    second = Notebook.restore(first.source(), NONCE, MARKER)
    second.open_section("eda_hypothesis")
    second.append(second.next_index(), "print(helper())", purpose="reuse it")

    src = second.source()
    assert "def helper():" in src
    assert src.index("def helper():") < src.index("print(helper())")
    assert "# --- script:002 — reuse it" in src


# --------------------------------------------------------------------------
# slicing — the fail-open guard
# --------------------------------------------------------------------------


def _replay_log(*cells: tuple[int, str]) -> str:
    return "".join(f"\n{marker_for(NONCE, i)} t=0.10s\n{body}" for i, body in cells)


def test_slice_returns_only_the_final_cells_output():
    log = _replay_log((1, "first\n"), (2, "second\n"), (3, "third\n"))
    assert slice_last_cell(log, NONCE) == "third\n"


def test_a_cell_that_prints_no_result_line_does_not_inherit_an_earlier_one():
    """The rubber-stamp failure. Under replay the full log holds one AID_RESULT
    line per cell, and `parse_result_block` takes the last one it is given."""
    log = _replay_log(
        (1, f'{MARKER} {{"rows": 3}}\n'),
        (2, f'{MARKER} {{"rows": 4}}\n'),
        (3, "no result line here\n"),
    )
    assert MARKER not in slice_last_cell(log, NONCE)


def test_slice_returns_everything_when_no_boundary_was_reached():
    """The preamble itself died — the traceback is the whole useful output."""
    crash = "Traceback (most recent call last):\nModuleNotFoundError: duckdb\n"
    assert slice_last_cell(crash, NONCE) == crash


def test_a_foreign_nonce_matches_nothing():
    log = _replay_log((1, "first\n"))
    assert slice_last_cell(log, "0badc0de") == log
    assert cells_reached(log, "0badc0de") == []


def test_cells_reached_reports_indices_and_elapsed_time():
    log = (
        f"\n{marker_for(NONCE, 1)} t=0.10s\nwork\n"
        f"\n{marker_for(NONCE, 2)} t=12.50s\nmore\n"
    )
    assert cells_reached(log, NONCE) == [(1, 0.10), (2, 12.50)]
