"""The run's extracted rows, held in memory and never written to disk.

The rows a run pulls out of the warehouse used to land in `extract.parquet`
next to the brief. They no longer land anywhere: `materialize` selects the
data, keeps the Parquet bytes in this object, and every later step reads from
here. Nothing about the *shape* of the pipeline changed — there is still one
airgap boundary, still one sha256 over the exact bytes analysed, still one
read-only view of the data inside the sandbox at `/data/extract.parquet`. What
changed is that the bytes exist only for the life of the process.

Two consequences worth stating rather than discovering:

* **A run is no longer resumable across a crash.** The graph's checkpointer
  persists state, and an in-memory frame is not state it can persist. Crashing
  after `materialize` means re-extracting from the warehouse.
* **Retention has nothing left to sweep for the extract.** The company data is
  gone when the process is, which is a stronger guarantee than a deletion
  policy, but it also means no past run can be re-analysed from its own bytes.

This object is created once per run, empty, and handed to both `Deps` and the
sandbox before the extract exists — the same lifecycle the file path had, so
the sandbox can still be constructed and preflighted before any query runs.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:                                  # pragma: no cover
    import polars as pl

# What the extract is called inside the sandbox. The agent's code refers to
# this path, so it is part of the prompt contract and does not change just
# because the host side stopped using a file.
EXTRACT_FILENAME = "extract.parquet"


class ExtractNotMaterialized(RuntimeError):
    """Raised when something reads the extract before `materialize` ran.

    A distinct type because the two ways to get here need different fixes: a
    node ordered wrong in the graph, or a sandbox started before the query.
    A bare AttributeError on `None` says neither.
    """


@dataclass
class Extract:
    """This run's rows. Empty until `materialize` fills it, then immutable."""

    _parquet: bytes | None = field(default=None, repr=False)
    _frame: Any = field(default=None, repr=False)
    sha256: str = ""
    row_count: int = 0

    # -- writing -----------------------------------------------------------

    def set(self, parquet: bytes, row_count: int) -> None:
        """Take the materialized bytes. Called once, by `materialize`.

        The frame is decoded lazily rather than here: `introspect` wants only
        the schema, and a run that aborts at the semantics gate should not have
        paid to deserialize rows nobody read.
        """
        self._parquet = parquet
        self._frame = None
        self.row_count = row_count
        self.sha256 = hashlib.sha256(parquet).hexdigest()

    # -- reading -----------------------------------------------------------

    @property
    def materialized(self) -> bool:
        return self._parquet is not None

    def parquet_bytes(self) -> bytes:
        """The exact bytes `sha256` covers, and the exact bytes the sandbox gets."""
        if self._parquet is None:
            raise ExtractNotMaterialized(
                "the extract has not been materialized yet — nothing has been "
                "selected from the database for this run"
            )
        return self._parquet

    def frame(self) -> "pl.DataFrame":
        """The rows as a polars frame. Decoded once, then cached.

        Every caller gets the same object, so no caller may mutate it. Polars
        frames are value-like in practice — the operations the analysis nodes
        use all return new frames — so this is a convention, not a guard.
        """
        if self._frame is None:
            import polars as pl

            self._frame = pl.read_parquet(io.BytesIO(self.parquet_bytes()))
        return self._frame

    def schema(self) -> dict[str, Any]:
        """Column names and dtypes, without decoding the rows."""
        import polars as pl

        return dict(pl.read_parquet_schema(io.BytesIO(self.parquet_bytes())))
