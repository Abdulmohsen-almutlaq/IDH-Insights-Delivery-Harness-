"""The database orientation note.

The test that matters most here is the scoping one. An overview describes ONE
database, and it originally lived inside the package — so the first project to
write one would have shipped its own domain to every other project as a fact
about theirs. That failure is invisible: every prompt still renders, and the
wrong orientation just quietly makes every guess worse.
"""

from __future__ import annotations

import pytest
import yaml

from aid import workspace
from aid.overview import Overview, overview_for_prompt, render_overview_yaml


def test_the_overview_is_scoped_per_profile(monkeypatch):
    """It describes one database, so it belongs beside that database's catalog
    and semantics — not inside the shipped package."""
    monkeypatch.setenv("AID_PROFILE", "acme")
    acme = workspace.overview_path()
    monkeypatch.setenv("AID_PROFILE", "beta")
    beta = workspace.overview_path()

    assert acme != beta
    assert acme.parent.name == "acme" and beta.parent.name == "beta"


def test_the_overview_is_one_of_the_paths_a_workspace_creates():
    """If it is absent from `all_paths`, a new profile gets no directory for it
    and the first write lands somewhere nobody looks."""
    assert "overview" in workspace.all_paths()


def test_ensure_treats_the_overview_as_a_file_not_a_directory(tmp_path, monkeypatch):
    """Creating it as a directory would make every later write fail with a
    confusing IsADirectoryError rather than working."""
    monkeypatch.setattr(workspace, "workspaces_root", lambda: tmp_path)
    workspace.ensure("acme")

    path = workspace.overview_path("acme")
    assert path.parent.is_dir()
    assert not path.is_dir()


def test_no_overview_says_so_rather_than_rendering_blank(tmp_path, monkeypatch):
    """A blank section reads as 'nothing to say about this database', which is
    a claim. 'None has been written' is the truth.

    Isolated to an empty workspace rather than reading the default one: the
    default resolves to this checkout, so whether it has an overview depends on
    what the developer last ran.
    """
    monkeypatch.setattr(workspace, "workspaces_root", lambda: tmp_path)
    monkeypatch.setenv("AID_PROFILE", "empty")
    workspace.ensure("empty")

    text = overview_for_prompt()
    assert "no overview has been written" in text


def test_a_written_overview_reaches_the_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "workspaces_root", lambda: tmp_path)
    monkeypatch.setenv("AID_PROFILE", "acme")
    workspace.ensure("acme")

    from aid.overview import write_overview_text

    write_overview_text("what_this_is: a widget factory\n")
    assert "widget factory" in overview_for_prompt()


# -- rendering --------------------------------------------------------------


def _overview() -> Overview:
    return Overview(
        what_this_is="A business that does a thing.",
        the_spine="orders is the centre.",
        known_traps=["Joining two one-to-many tables multiplies both measures."],
        table_roles={"orders": "spine", "items": "fact"},
    )


def test_the_rendered_file_is_loadable_yaml():
    loaded = yaml.safe_load(render_overview_yaml(_overview()))
    assert loaded["what_this_is"].startswith("A business")
    assert loaded["table_roles"]["orders"] == "spine"
    assert len(loaded["known_traps"]) == 1


def test_the_rendered_file_states_that_it_is_not_evidence():
    """Someone will open this file without reading any docstring, and the rule
    has to be in front of them when they do."""
    text = render_overview_yaml(_overview())
    assert "ORIENTATION" in text
    assert "never citable" in text
    assert yaml.safe_load(text)["status"] == "ORIENTATION"


def test_empty_optional_sections_are_omitted_not_rendered_blank():
    """An empty `where_the_money_is:` invites a reader to believe it was
    considered and found to be nothing."""
    text = render_overview_yaml(_overview())
    assert "where_the_money_is" not in text


# -- what the generator may reason from -------------------------------------


def test_the_generator_is_given_proven_facts_and_not_the_semantics_files():
    """Feeding it per-column meanings invites it to restate them in different
    words, which is the drift the three-file split exists to remove."""
    from aid.catalog import load_catalog
    from aid.overview import catalog_facts

    catalog = load_catalog()
    if catalog is None:
        pytest.skip("no catalog built in this workspace")

    facts = catalog_facts(catalog)
    assert "PROVEN JOINS" in facts
    assert "meaning" not in facts.lower()
