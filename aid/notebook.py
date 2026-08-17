"""The run's analysis notebook — one growing Python file, replayed every turn.

The agents used to write one throwaway script per turn. Each started from
nothing, so each re-imported duckdb, re-read the extract, and recomputed the
same row count and totals before doing any new work; a script needing the pivot
table an earlier one built simply built it again. That was not carelessness, it
was the execution model: one fresh `python script.py` per script, chosen so that
every file in `runs/<id>/scripts/` stays independently re-runnable.

This module keeps that guarantee and removes the cost, by making the unit of
reproducibility the *file* rather than the turn:

    preamble          harness-written, the model never edits it
    cell 001          agent code
    cell 002          agent code, may call anything cell 001 defined
    ...

Every turn executes the whole file. A function defined in cell 1 is in scope in
cell 7 because cell 1 ran again, not because a process was held open — so the
notebook is a single program that runs top to bottom, and `python notebook.py`
reproduces the entire analysis.

Two rules make that true rather than aspirational:

**Only successful cells are appended.** A cell that raises is executed, its
traceback is handed back as an observation, and the file is left as it was. The
notebook is therefore always green.

**A rejected cell still consumes its index.** If `script:004` fails, the
notebook goes 003, 005. The gap is correct: the boundary marker, `scripts/NNN.py`,
`ScriptRecord.script_id` and the evidence id a finding cites must all name the
same attempt, and renumbering would silently re-point a citation.

WHAT THE PREAMBLE MAY CONTAIN
-----------------------------
Shape, never numbers. `rows`, `duplicate_keys`, `date_min/max` and the control
totals are claims about the agent's *result table*, and the harness checks them
against figures it computed independently. A convenience helper that derived any
of them from the extract would let a cell satisfy the invariant without its
analysis ever having produced the number — the same defect as a preamble that
computed the control totals outright. So: a loader, a SQL shim, a JSON
formatter, and nothing that aggregates.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field

# Where things live inside the sandbox. Duplicated from aid.sandbox.docker
# rather than imported: this module is pure text assembly and must stay
# importable without the container runtime, and the preamble reads AID_EXTRACT
# first anyway so a host replay overrides both.
CONTAINER_EXTRACT = "/data/extract.parquet"
CONTAINER_ARTIFACTS = "/artifacts"

NOTEBOOK_FILENAME = "notebook.py"


def new_nonce() -> str:
    """Per-run token embedded in the cell boundary marker.

    A cell could otherwise print the marker text and split its own output,
    which would hand the invariant checker the wrong slice. This is cheap
    insurance rather than a security boundary — a cell can already print any
    AID_RESULT line it likes, and the defence against that is the harness
    computing the expected totals itself.
    """
    return secrets.token_hex(4)


def marker_prefix(nonce: str) -> str:
    return f"<<<AID_CELL/{nonce}"


def marker_for(nonce: str, index: int) -> str:
    return f"{marker_prefix(nonce)} {index:03d}>>>"


# --------------------------------------------------------------------------
# preamble
# --------------------------------------------------------------------------

# `{nonce}` is the only substitution. Everything else is literal, so the text
# below is what actually runs.
_PREAMBLE = '''\
"""AID analysis notebook — generated. Cells below are appended by the agent.

Runs top to bottom. `AID_EXTRACT=<path> python notebook.py` reproduces the
whole analysis outside the sandbox.
"""

import json
import os
import time

EXTRACT = os.environ.get("AID_EXTRACT", "{extract}")
ARTIFACTS = os.environ.get("AID_ARTIFACTS", "{artifacts}")

_T0 = time.perf_counter()
_CELL = 0


def cell(n):
    """Cell boundary. Written by the harness, not by you."""
    global _CELL
    _CELL = n
    print("\\n{marker_prefix} %03d>>> t=%.2fs" % (n, time.perf_counter() - _T0), flush=True)


def artifact_path(name):
    """Where to save a figure. ALWAYS use this — never a bare /artifacts path.

    Returns a path inside this cell's own directory, so re-running the notebook
    overwrites the same file instead of the harness attributing your figure to
    whichever cell happens to be running now.
    """
    directory = os.path.join(ARTIFACTS, "%03d" % _CELL)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, name)


def sql(query):
    """duckdb over the extract as a DataFrame. `{{t}}` expands to the extract."""
    # Imported here, like polars in load(): a notebook that never ran SQL
    # should still replay on a host that has no duckdb.
    import duckdb

    return duckdb.sql(query.replace("{{t}}", "'%s'" % EXTRACT)).df()


def load(engine="polars"):
    """The extract as a frame. Reads the file; computes nothing."""
    if engine == "pandas":
        import pandas as pd

        return pd.read_parquet(EXTRACT)
    import polars as pl

    return pl.read_parquet(EXTRACT)


def emit_result(rows, totals=None, date_min=None, date_max=None, duplicate_keys=None):
    """Print the machine-checkable result line for THIS cell.

    Formats JSON and nothing else. Every value is one you computed — the
    harness compares them against figures it derived independently, so a number
    this function supplied for you would check itself.
    """
    payload = {{"rows": int(rows), "totals": {{k: float(v) for k, v in (totals or {{}}).items()}}}}
    if date_min is not None:
        payload["date_min"] = str(date_min)
    if date_max is not None:
        payload["date_max"] = str(date_max)
    if duplicate_keys is not None:
        payload["duplicate_keys"] = int(duplicate_keys)
    print("{result_marker} " + json.dumps(payload), flush=True)
'''

# The body of `cell()` is the one thing worth hiding: it carries the nonce, and
# showing it invites a cell to print a boundary. Everything else the model needs
# to read, so only this function is elided in the rendered view.
_ELIDED_CELL = '''\
def cell(n):
    """Cell boundary. Written by the harness, not by you."""
    ...
'''


def render_preamble(nonce: str, result_marker: str) -> str:
    return _PREAMBLE.format(
        extract=CONTAINER_EXTRACT,
        artifacts=CONTAINER_ARTIFACTS,
        marker_prefix=marker_prefix(nonce),
        result_marker=result_marker,
    )


def preamble_for_prompt(nonce: str, result_marker: str) -> str:
    """The preamble as the model should see it — `cell()`'s body elided."""
    text = render_preamble(nonce, result_marker)
    start = text.index("def cell(n):")
    end = text.index("def artifact_path(name):")
    return text[:start] + _ELIDED_CELL + "\n\n" + text[end:]


# --------------------------------------------------------------------------
# the notebook
# --------------------------------------------------------------------------


@dataclass
class Cell:
    index: int
    purpose: str
    code: str
    thought: str = ""

    @property
    def script_id(self) -> str:
        return f"script:{self.index:03d}"


@dataclass
class Notebook:
    """Accumulates accepted cells and renders the program to execute.

    Holds no file handles and touches no disk. The session owns persistence;
    this owns the text.
    """

    nonce: str
    result_marker: str
    cells: list[Cell] = field(default_factory=list)
    # Sections let the two agents share one file legibly: eda_shape's work and
    # eda_hypothesis's are the same program, but a reader should be able to see
    # where one stopped and the other started. Held as (earliest index the
    # title may attach to, title) rather than a plain index->title map — see
    # open_section.
    _sections: list[tuple[int, str]] = field(default_factory=list)
    # Highest index ever handed out, accepted or not. See reject().
    _spent: int = 0

    # -- assembly ----------------------------------------------------------

    def open_section(self, title: str) -> None:
        """Label the cells that follow.

        The title lands on the next cell that is actually *accepted*, which is
        not necessarily `next_index()`: if the agent's first attempt in this
        section fails it consumes its index without ever reaching the file, and
        a title pinned to that index would vanish with it.
        """
        self._sections.append((self.next_index(), title))

    def sections(self) -> dict[int, str]:
        """The banner each accepted cell opens, keyed by cell index."""
        return self._resolve_sections(self.cells)

    def _resolve_sections(self, cells: list[Cell]) -> dict[int, str]:
        titles: dict[int, str] = {}
        for floor, title in self._sections:
            for cell in cells:
                if cell.index >= floor and cell.index not in titles:
                    titles[cell.index] = title
                    break
        return titles

    def next_index(self) -> int:
        return max(self._spent, self.cells[-1].index if self.cells else 0) + 1

    def reject(self, index: int) -> None:
        """Record an attempt that ran, failed, and was not appended.

        It keeps its index for good. `script:004` failing means the notebook
        goes 003, 005 — the gap is the point. `scripts/004.py`, its stdout, its
        ScriptRecord and anything a finding cited must all name that one
        attempt, so handing 004 out again would silently re-point a citation at
        different code.
        """
        self._spent = max(self._spent, index)

    def candidate(self, index: int, code: str, purpose: str = "", thought: str = "") -> str:
        """The program to execute for a cell that has not been accepted yet.

        A cell is run before it is appended, so what executes is the accepted
        history plus the candidate. If it fails, nothing was added.
        """
        return self._render(self.cells + [Cell(index, purpose, code, thought)])

    def append(self, index: int, code: str, purpose: str = "", thought: str = "") -> Cell:
        cell = Cell(index, purpose, code, thought)
        self.cells.append(cell)
        self._spent = max(self._spent, index)
        return cell

    def source(self) -> str:
        return self._render(self.cells)

    def _render(self, cells: list[Cell]) -> str:
        parts = [render_preamble(self.nonce, self.result_marker)]
        titles = self._resolve_sections(cells)
        for cell in cells:
            title = titles.get(cell.index)
            if title:
                parts.append(f"\n# {'=' * 72}\n# {title}\n# {'=' * 72}")
            header = f"\n# --- {cell.script_id}"
            if cell.purpose:
                header += f" — {' '.join(cell.purpose.split())}"
            parts.append(header)
            parts.append(f"cell({cell.index})")
            parts.append(cell.code.rstrip("\n"))
        return "\n".join(parts) + "\n"

    # -- what the model reads ----------------------------------------------

    def outline(self) -> str:
        """One line per accepted cell. What is already in scope."""
        if not self.cells:
            return "(empty — your cell will be the first)"
        return "\n".join(
            f"{c.script_id}  {' '.join(c.purpose.split()) or '(no purpose given)'}"
            for c in self.cells
        )

    # -- reconstruction ----------------------------------------------------

    @classmethod
    def restore(cls, source: str, nonce: str, result_marker: str, spent: int = 0) -> "Notebook":
        """Rebuild from a notebook.py on disk.

        The two EDA agents run as separate graph nodes with separate sessions,
        and the run state carries no notebook field. The file is the handoff:
        `eda_hypothesis` reads what `eda_shape` left and keeps appending, so
        there is exactly one source of truth and it is the artifact itself.

        Cells are found by their `# --- script:NNN` header *paired with* the
        `cell(NNN)` call on the following line — the boundary marker is not in
        the source, it only ever appears in stdout at run time.

        `nonce` is the restoring session's, not the one baked into the preamble
        on disk. That is safe only because the preamble is re-rendered and the
        whole file rewritten before each exec, so the marker the sandbox slices
        on and the marker in the running program are always the same one. Read
        the nonce off the file and slicing would eventually cut on a stale
        marker instead.

        `thought` is not recoverable: it is never rendered into the source. It
        lives in the run's trace artifact.

        `spent` is the highest index already handed out in this run, rejections
        included. The source cannot show it — a rejected cell never reached the
        file — so the caller must supply it, typically the highest `NNN.py` in
        the scripts directory. Leave it at 0 and the second agent's first cell
        can reuse the index of the first agent's last failed attempt.
        """
        book = cls(nonce=nonce, result_marker=result_marker, _spent=spent)
        # The file crosses a bind mount and is written on Windows, so it can
        # come back CRLF. Normalising once here beats making every pattern
        # below newline-agnostic — and getting that wrong fails the same way
        # the marker scan did: zero cells, silently.
        source = source.replace("\r\n", "\n")
        # An index mismatch between the header and the call means the line is
        # not a real boundary (a cell printing something header-shaped, say).
        matches = [m for m in _CELL_RE.finditer(source) if int(m.group(1)) == int(m.group(3))]
        pending = _split_section(source[: matches[0].start()])[1] if matches else ""
        for i, match in enumerate(matches):
            index = int(match.group(1))
            purpose = match.group(2).partition("—")[2].strip()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(source)
            code, pending_next = _split_section(source[match.end() : end])
            if pending:
                book._sections.append((index, pending))
            pending = pending_next
            # rstrip only: the renderer keeps a cell's leading blank lines, so
            # stripping the front here would break the round trip.
            book.cells.append(Cell(index=index, purpose=purpose, code=code.rstrip("\n")))
        return book


# A cell opens with its header comment and the `cell(n)` call the renderer
# emits directly beneath it. Indices are captured separately rather than
# back-referenced: the header is zero-padded (`script:001`), the call is not.
_CELL_RE = re.compile(r"^# --- script:(\d+)([^\n]*)\ncell\((\d+)\)\n", re.MULTILINE)

# The section banner belongs to the cell that *follows* it, so it is found at
# the tail of the preceding region.
_BANNER_RE = re.compile(r"\n#\s*={10,}\n#\s*(.*?)\n#\s*={10,}\s*\Z")


def _split_section(region: str) -> tuple[str, str]:
    """Split a trailing section banner off a region: (text before it, title)."""
    match = _BANNER_RE.search(region)
    if not match:
        return region, ""
    return region[: match.start()], match.group(1).strip()


# --------------------------------------------------------------------------
# slicing
# --------------------------------------------------------------------------


def slice_after_marker(stdout: str, marker: str) -> str:
    """The output following the LAST occurrence of `marker`'s line.

    THE reason this function exists: `parse_result_block` takes the last
    AID_RESULT line in the text it is given. Under replay the full log holds
    one such line per cell, so a cell that printed none would silently inherit
    its predecessor's — and row_count_sanity, every control_total::* and
    date_coverage would then pass against numbers the cell never produced. The
    invariant suite would become a rubber stamp.

    Slice BEFORE truncating. The 200k truncator cuts from the middle and would
    happily eat a boundary.

    Takes the marker rather than the nonce because the sandbox is handed a
    `tail_marker` and has no business knowing how one is built.
    """
    cut = stdout.rfind(marker)
    if cut == -1:
        # No boundary at all: the program died before reaching the last cell
        # (an import error in the preamble, or a crash in an earlier cell).
        # Returning everything is right — the traceback is the useful part.
        return stdout
    line_end = stdout.find("\n", cut)
    return stdout[line_end + 1:] if line_end != -1 else ""


def boundaries(stdout: str, marker: str) -> list[tuple[int, float]]:
    """(index, seconds since the program started) for every boundary reached.

    Feeds the timeout message. A run that dies at cell 12 having spent 90s
    replaying cells 1-11 needs to be told that, not told to 'reduce the work
    per script' — the work per script may be fine and the replay may be the
    cost. The stamp is taken when a cell *starts*, so a cell's own cost is the
    gap to the next boundary (or to the kill).
    """
    out: list[tuple[int, float]] = []
    for match in re.finditer(
        rf"^{re.escape(marker)} (\d+)>>> t=([\d.]+)s\s*$", stdout, re.MULTILINE
    ):
        out.append((int(match.group(1)), float(match.group(2))))
    return out


# Nonce-shaped wrappers, for callers that hold a run's nonce rather than the
# marker built from it.


def slice_last_cell(stdout: str, nonce: str) -> str:
    return slice_after_marker(stdout, marker_prefix(nonce))


def cells_reached(stdout: str, nonce: str) -> list[tuple[int, float]]:
    return boundaries(stdout, marker_prefix(nonce))
