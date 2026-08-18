"""What the data means, in three files with three different jobs.

    overview.yaml        what this database is about — orientation, unproven
    joins.yaml           how tables relate — one entry per pair, provable
    semantics/*.yaml     what each column means — hand-written, human-reviewed

The split is deliberate. A join is a fact about a PAIR of tables, so keeping it
inside each table's file forced it to be written twice, from both sides, in
different words — `olist_orders.yaml` called the items edge "ONE-TO-MANY, FANS
OUT" while `olist_order_items.yaml` called the same edge "many-to-one, SAFE".
Two copies drift, and a reader cannot tell which one is current.

They also differ in what makes them trustworthy, which is the deeper reason:

    overview   nobody proved it. It says where to look, and nothing else.
    joins      a query proved it. A machine can regenerate it.
    semantics  a person decided it. Only a person can.
"""

from pathlib import Path
from typing import Any

from aid import workspace

DATA_DIR = Path(__file__).parent
SEMANTICS_DIR = workspace.semantics_dir()
OVERVIEW_PATH = DATA_DIR / "overview.yaml"
JOINS_PATH = DATA_DIR / "joins.yaml"


def _read(path: Path) -> dict:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_semantics(table: str) -> dict:
    """Read the semantics YAML for a source table. Missing file is an error —
    a table with no declared grain must not be queryable."""
    path = SEMANTICS_DIR / f"{table}.yaml"
    if not path.exists():
        raise FileNotFoundError(
            f"no semantics declared for table '{table}' ({path}); "
            f"a table without a declared grain must not reach the planner"
        )
    return _read(path)


def load_overview() -> dict:
    """The database in a paragraph. Orientation only — never evidence.

    Missing is not an error: a database nobody has described yet is still
    queryable, table by table. The planner just has less to aim with.
    """
    return _read(OVERVIEW_PATH) if OVERVIEW_PATH.exists() else {}


def load_joins() -> list[dict[str, Any]]:
    """Every known relationship, one entry per pair of tables."""
    return (_read(JOINS_PATH) if JOINS_PATH.exists() else {}).get("edges") or []


def joins_for(tables: list[str] | set[str]) -> list[dict[str, Any]]:
    """The edges between the tables a watch is allowed to use.

    Both ends must be available. An edge to a table the planner may not
    reference is noise at best, and at worst an invitation to reference it.
    Traps involving unavailable tables are still described in the overview.
    """
    allowed = set(tables)
    return [e for e in load_joins() if allowed.issuperset(e.get("tables") or [])]


def unsafe_joins() -> list[dict[str, Any]]:
    """The edges that fan out. What a SQL gate would need to enforce."""
    return [e for e in load_joins() if not e.get("safe", True)]
