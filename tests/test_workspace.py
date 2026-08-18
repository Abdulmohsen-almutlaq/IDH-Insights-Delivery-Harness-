"""Per-profile data separation, and the duplication it replaced.

Six modules each declared their own copy of these paths and they had already
drifted — `aid/materiality.py` resolved `runs` against the working directory
while everything else resolved against the repo. The first test here is the one
that would have caught that.
"""

from __future__ import annotations

import importlib

import pytest

from aid import workspace
from aid.workspace import WorkspaceError


@pytest.fixture(autouse=True)
def _no_ambient_profile(monkeypatch):
    monkeypatch.delenv("AID_PROFILE", raising=False)
    monkeypatch.delenv("AID_WORKSPACE_ROOT", raising=False)


# --------------------------------------------------------------------------
# one definition
# --------------------------------------------------------------------------


def test_every_module_agrees_on_where_runs_live():
    """The drift that motivated this module: `Path("runs")` in one place and
    `REPO / "runs"` in five others meant floor recommendations silently found
    nothing whenever the process ran from another directory."""
    for name in ("aid.materiality", "aid.retention", "aid.runner"):
        module = importlib.import_module(name)
        assert module.RUNS_DIR == workspace.runs_dir(), name


def test_every_runs_dir_is_absolute():
    """A relative path is resolved against the working directory, which is
    whatever the operator happened to be in."""
    for name in ("aid.materiality", "aid.retention", "aid.runner"):
        assert importlib.import_module(name).RUNS_DIR.is_absolute(), name


def test_the_watch_and_semantics_roots_agree_too():
    import aid.api
    import aid.cli
    import aid.data
    import aid.runner

    assert aid.cli.WATCH_DIR == aid.runner.WATCH_DIR == aid.api.WATCH_DIR
    assert aid.cli.SEMANTICS_DIR == aid.data.SEMANTICS_DIR == aid.api.SEMANTICS_DIR


# --------------------------------------------------------------------------
# the default workspace
# --------------------------------------------------------------------------


def test_without_a_profile_the_paths_are_unchanged():
    """An existing checkout must keep working untouched."""
    assert workspace.active_profile() is None
    assert workspace.root() is None
    assert workspace.runs_dir() == workspace.REPO / "runs"
    assert workspace.watches_dir() == workspace.REPO / "watches"
    assert workspace.catalog_path() == workspace.REPO / "catalog" / "schema.json"
    assert workspace.semantics_dir() == workspace.REPO / "aid" / "data" / "semantics"


# --------------------------------------------------------------------------
# a profile workspace
# --------------------------------------------------------------------------


def test_a_profile_moves_every_path_into_its_own_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("AID_PROFILE", "acme")

    for path in workspace.all_paths().values():
        assert path.is_relative_to(tmp_path / "acme"), path


def test_two_profiles_never_share_a_path(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path))
    acme = set(map(str, workspace.all_paths("acme").values()))
    beta = set(map(str, workspace.all_paths("beta").values()))
    assert acme.isdisjoint(beta)


def test_the_workspace_root_can_be_relocated(monkeypatch, tmp_path):
    """A container that redeploys should not take its customers' watches with
    it, so the data has to be able to live on a mounted volume."""
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path / "mnt" / "data"))
    assert workspace.runs_dir("acme") == tmp_path / "mnt" / "data" / "acme" / "runs"


def test_ensure_creates_the_directories_and_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path))
    first = workspace.ensure("acme")
    workspace.ensure("acme")

    assert first["runs"].is_dir() and first["watches"].is_dir()
    assert first["semantics"].is_dir()
    assert first["catalog"].parent.is_dir()      # the file itself is not created


# --------------------------------------------------------------------------
# the id
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "../escape", "a/b", "ACME", "", "-leading", "x" * 65, "acme prod", "acme.prod",
])
def test_an_unsafe_profile_id_is_refused(bad):
    """The id becomes a directory name. Rejecting rather than sanitising: two
    ids that sanitise to the same directory would silently share a workspace."""
    with pytest.raises(WorkspaceError):
        workspace.validate_profile_id(bad)


@pytest.mark.parametrize("good", ["acme", "acme-prod", "acme_prod", "a", "customer1"])
def test_a_reasonable_profile_id_is_accepted(good):
    assert workspace.validate_profile_id(good) == good


def test_a_traversal_attempt_cannot_escape_the_workspace_root(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("AID_PROFILE", "../../etc")
    with pytest.raises(WorkspaceError):
        workspace.active_profile()


# --------------------------------------------------------------------------
# listing
# --------------------------------------------------------------------------


def test_listing_reports_only_real_workspaces(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "acme" / "runs").mkdir(parents=True)
    (tmp_path / "beta").mkdir()
    (tmp_path / "NotAProfile").mkdir()
    (tmp_path / "loose-file.txt").write_text("x", encoding="utf-8")

    assert workspace.list_workspaces() == ["acme", "beta"]


def test_listing_an_absent_root_is_empty_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("AID_WORKSPACE_ROOT", str(tmp_path / "nope"))
    assert workspace.list_workspaces() == []
