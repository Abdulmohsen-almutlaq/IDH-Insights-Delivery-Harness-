"""Where this installation's data lives. One definition, profile-aware.

Six modules each declared their own `RUNS_DIR`, and they had already drifted:
`aid/threshold.py` used `Path("runs")` — relative to the working directory —
while everything else resolved against the repo. Run the API from anywhere but
the repo root and threshold recommendations silently found no previous extract and
returned nothing. No error, no log line, just a feature that quietly stopped
working. That is the cost of a constant defined in more than one place, and it
is why this module exists even before tenancy does.

**Layout.** Without a profile the paths are exactly what they have always been,
so an existing checkout keeps working untouched:

    runs/  watches/  catalog/schema.json  aid/data/semantics/

With `AID_PROFILE=acme` every one of them moves inside a directory of its own:

    workspaces/acme/{runs,watches,catalog,semantics}/

The asymmetry is deliberate. `aid/data/semantics/` sits inside the package for
historical reasons and moving it would break every existing install for no gain;
a profile has no history to preserve, so its data is kept together where it can
be backed up, deleted or moved as one unit — which is what "separate per
customer" has to mean before it means anything else.

**A profile separates data, not permissions.** Anything that can read one
workspace can read the next, because they are directories on one filesystem
owned by one process. This is the unit of *organisation* that per-tenant
isolation is built from — it is not the isolation itself, and it must not be
described as though it were. That needs auth, which does not exist yet.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Profile ids become directory names, so they are constrained to what is safe
# in one on every filesystem. Rejecting rather than sanitising: two ids that
# sanitise to the same directory would silently share a workspace, which is the
# one outcome this must never produce.
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

WORKSPACES_DIRNAME = "workspaces"

# The default workspace's paths, unchanged from before profiles existed.
DEFAULT_RUNS = REPO / "runs"
DEFAULT_WATCHES = REPO / "watches"
DEFAULT_CATALOG = REPO / "catalog"
DEFAULT_SEMANTICS = REPO / "aid" / "data" / "semantics"
DEFAULT_OVERVIEW = REPO / "aid" / "data" / "overview.yaml"


class WorkspaceError(ValueError):
    pass


def workspaces_root() -> Path:
    """Where profile workspaces live. `AID_WORKSPACE_ROOT` moves them all.

    Useful when the data belongs on a mounted volume rather than beside the
    code — a container that redeploys should not take its customers' watches
    with it.
    """
    override = (os.environ.get("AID_WORKSPACE_ROOT") or "").strip()
    return Path(override) if override else REPO / WORKSPACES_DIRNAME


def active_profile() -> str | None:
    """The profile this process is scoped to, or None for the default."""
    value = (os.environ.get("AID_PROFILE") or "").strip()
    if not value:
        return None
    validate_profile_id(value)
    return value


def validate_profile_id(profile: str) -> str:
    if not PROFILE_ID_RE.match(profile):
        raise WorkspaceError(
            f"invalid profile id {profile!r}: it becomes a directory name, so it "
            f"must be lowercase letters, digits, '-' or '_', starting with a "
            f"letter or digit, at most 64 characters.")
    return profile


def root(profile: str | None = None) -> Path | None:
    """This workspace's directory, or None when it is the default one."""
    name = profile if profile is not None else active_profile()
    if not name:
        return None
    return workspaces_root() / validate_profile_id(name)


# --------------------------------------------------------------------------
# the four paths
# --------------------------------------------------------------------------


def runs_dir(profile: str | None = None) -> Path:
    base = root(profile)
    return DEFAULT_RUNS if base is None else base / "runs"


def watches_dir(profile: str | None = None) -> Path:
    base = root(profile)
    return DEFAULT_WATCHES if base is None else base / "watches"


def semantics_dir(profile: str | None = None) -> Path:
    base = root(profile)
    return DEFAULT_SEMANTICS if base is None else base / "semantics"


def catalog_path(profile: str | None = None) -> Path:
    base = root(profile)
    return (DEFAULT_CATALOG if base is None else base / "catalog") / "schema.json"


def overview_path(profile: str | None = None) -> Path:
    """This workspace's orientation note.

    Scoped like every other artifact here, and for the same reason: it
    describes ONE database. Left unscoped it lived inside the package, so the
    first project to write one would have shipped its own domain to every other
    project as though it were a fact about theirs.
    """
    base = root(profile)
    return DEFAULT_OVERVIEW if base is None else base / "overview.yaml"


def all_paths(profile: str | None = None) -> dict[str, Path]:
    return {
        "runs": runs_dir(profile),
        "watches": watches_dir(profile),
        "semantics": semantics_dir(profile),
        "catalog": catalog_path(profile),
        "overview": overview_path(profile),
    }


def ensure(profile: str | None = None) -> dict[str, Path]:
    """Create this workspace's directories. Idempotent.

    Called when a profile is first used rather than when it is added, so a
    profile that is stored and never run leaves nothing on disk to clean up.
    """
    paths = all_paths(profile)
    for name, path in paths.items():
        # `catalog` and `overview` name a FILE; the rest name a directory.
        parent = name in {"catalog", "overview"}
        (path.parent if parent else path).mkdir(parents=True, exist_ok=True)
    return paths


def list_workspaces() -> list[str]:
    """Profile ids that have data on disk. Not the same as stored profiles: a
    profile can exist with no workspace, and a workspace can outlive the
    credential that made it."""
    base = workspaces_root()
    if not base.is_dir():
        return []
    return sorted(d.name for d in base.iterdir()
                  if d.is_dir() and PROFILE_ID_RE.match(d.name))
