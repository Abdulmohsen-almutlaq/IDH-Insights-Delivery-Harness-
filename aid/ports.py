"""The three seams the graph depends on but does not implement.

Nodes take these as injected dependencies rather than importing concrete
clients, so the deterministic gates can be tested against fakes without a
database, a container runtime, or an API key.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from aid.contracts import ScriptRecord


@runtime_checkable
class DbConnector(Protocol):
    """Runs OUTSIDE the sandbox. The only component that touches the warehouse.

    Implementations must connect with a role that has no DDL/DML grants outside
    the scratch schema, a statement timeout, and a row cap. Read-only is a
    database-role property; it is not something the prompt can promise.
    """

    scratch_schema: str

    def list_tables(self) -> list[str]: ...

    def describe_table(self, name: str) -> dict[str, Any]:
        """Schema, dtypes, and the semantics YAML for this source table."""
        ...

    def create_view(self, view_name: str, select_sql: str) -> None: ...

    def extract_to_parquet(self, view_name: str, dest: Path, max_rows: int) -> int:
        """Materialize the view to Parquet. Returns the row count written.

        This is the airgap boundary: after this call, nothing downstream needs
        the database again.
        """
        ...

    def drop_view(self, view_name: str) -> None: ...


@runtime_checkable
class Sandbox(Protocol):
    """Runs model-written code. Never sees the database, only the extract."""

    def run(self, code: str, purpose: str, script_id: str, *,
            program: str | None = None, tail_marker: str | None = None) -> ScriptRecord:
        """Execute against the mounted extract with no network.

        Must not raise on analysis failure — a non-zero exit code comes back as
        a ScriptRecord so the agent can read the traceback and correct.

        `code` is what this `script_id` is answerable for: it is what lands in
        `scripts/NNN.py` and in `ScriptRecord.code`, and what a finding citing
        `script:NNN` points at. `program` is what actually executes. They are
        the same thing for a standalone script and differ under the notebook
        model, where one cell is attributed but the whole file replays.

        `tail_marker` splits the two apart in the output: when set, the
        returned `stdout` is only the text following the marker's last
        occurrence, so a replayed log cannot hand this script an earlier
        cell's result line.

        The keyword arguments are optional in the signature but not in
        practice: once the caller passes them, an implementation that still
        declares `run(self, code, purpose, script_id)` raises TypeError.
        """
        ...

    def close(self) -> None:
        """Release whatever the sandbox holds open. Must be idempotent, and a
        no-op for implementations that hold nothing."""
        ...


@runtime_checkable
class LlmClient(Protocol):
    """Structured-output calls for the three agent nodes."""

    def structured(self, *, system: str, user: str, schema: type, max_tokens: int = 4096) -> Any:
        """Return an instance of `schema` (a pydantic model)."""
        ...

    def loop(
        self,
        *,
        system: str,
        user: str,
        tools: list[dict[str, Any]],
        handlers: dict[str, Any],
        max_iterations: int,
    ) -> list[dict[str, Any]]:
        """Run a bounded tool-use loop. Returns the observation trail."""
        ...


@dataclass
class Deps:
    """Injected via config["configurable"]["deps"] on every node call."""

    db: DbConnector
    sandbox: Sandbox
    llm: LlmClient
    run_dir: Path
    # One Deps per run, so this cache's lifetime is exactly a run's: the
    # source schema cannot change between plan_extract's first attempt and its
    # last retry (nothing before `materialize` can write), so re-describing
    # the same table on every retry is pure repeated work for an identical
    # answer. Not a field a node should touch directly — use describe_table().
    _catalog_cache: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)

    def describe_table(self, name: str) -> dict[str, Any]:
        """`db.describe_table`, memoized for the life of this run.

        `plan_extract` calls this once per declared dataset on every retry;
        without caching, a run that gets rejected twice re-queries and
        re-serializes the same schema+semantics three times for no new
        information.
        """
        if name not in self._catalog_cache:
            self._catalog_cache[name] = self.db.describe_table(name)
        return self._catalog_cache[name]

    def extract_path(self) -> Path:
        """Where this run's extract is. Raises if it expired under retention.

        A purged run and a broken run look identical from a missing file, and
        the second sends whoever finds it hunting for a bug that is not there.
        The tombstone left by the sweep is what tells them apart, so it is read
        here — at the one place every node goes through — rather than in each
        of the five callers.
        """
        path = self.run_dir / "extract.parquet"
        if not path.exists():
            from aid.retention import purge_status

            purged = purge_status(self.run_dir)
            if purged:
                raise FileNotFoundError(
                    f"{self.run_dir.name}: the extract was deleted on "
                    f"{purged.get('purged_at')} under {purged.get('policy')}. "
                    f"The manifest, scripts and brief are intact, so the run is "
                    f"still auditable — but it can no longer be replayed against "
                    f"the original bytes. Re-run the watch to extract again."
                )
        return path

    def scripts_dir(self) -> Path:
        d = self.run_dir / "scripts"
        d.mkdir(parents=True, exist_ok=True)
        return d


def set_log_node(config: dict[str, Any], name: str) -> None:
    """Tell the context logger which node is about to call the model.

    Ambient rather than a parameter on LlmClient.structured/loop: the port
    describes talking to a model, and which graph node happens to be doing it
    is not part of that contract.
    """
    logger = (config.get("configurable") or {}).get("logger") if config else None
    if logger is not None:
        logger.set_node(name)


def deps_from(config: dict[str, Any]) -> Deps:
    """Pull Deps out of a LangGraph RunnableConfig, with a legible failure."""
    try:
        return config["configurable"]["deps"]
    except (KeyError, TypeError) as exc:  # pragma: no cover - wiring error
        raise RuntimeError(
            "graph invoked without deps; pass config={'configurable': {'deps': Deps(...)}}"
        ) from exc
