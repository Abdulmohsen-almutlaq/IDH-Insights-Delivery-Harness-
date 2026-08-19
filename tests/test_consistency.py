"""Cross-table semantics checks.

The hard part of this check is not what it catches — it is what it must NOT
catch. A rule that flags every foreign key makes review worse, and it does so
while looking like it is working.
"""

from __future__ import annotations

import io

from aid.consistency import check_consistency

CUSTOMERS = """
table: olist_customers
grain_keys: [customer_id]
columns:
  customer_id: {type: text, role: key, additive: false, meaning: id}
  customer_zip_code_prefix: {type: integer, role: dimension, additive: false, meaning: zip}
"""

ORDERS = """
table: olist_orders
grain_keys: [order_id]
columns:
  order_id: {type: text, role: key, additive: false, meaning: id}
  customer_id: {type: text, role: dimension, additive: false, meaning: fk}
"""


def _write(tmp_path, **files):
    for name, text in files.items():
        (tmp_path / f"{name}.yaml").write_text(text, encoding="utf-8")
    return tmp_path


def test_an_ordinary_foreign_key_is_not_an_inconsistency(tmp_path):
    """`customer_id` is a key where it identifies and a dimension where it
    references. That is what a foreign key IS. Flagging it would fire on 4 of
    the 5 shared columns in the real schema, all of them correct."""
    _write(tmp_path, olist_customers=CUSTOMERS, olist_orders=ORDERS)
    assert check_consistency(tmp_path) == []


def test_a_unit_disagreement_is_caught(tmp_path):
    a = "table: a\ncolumns:\n  price: {type: numeric, role: measure, unit: BRL, additive: true}\n"
    b = "table: b\ncolumns:\n  price: {type: numeric, role: measure, unit: USD, additive: true}\n"
    found = check_consistency(_write(tmp_path, a=a, b=b))
    assert len(found) == 1 and found[0].field == "unit"
    assert "BRL" in found[0].detail and "USD" in found[0].detail


def test_an_additivity_disagreement_is_caught_and_names_both_sides(tmp_path):
    """The expensive one: one file says summable, the other says not, and
    nothing downstream can tell which reader was right."""
    a = "table: a\ncolumns:\n  score: {type: numeric, role: measure, additive: true}\n"
    b = "table: b\ncolumns:\n  score: {type: numeric, role: measure, additive: false}\n"
    found = check_consistency(_write(tmp_path, a=a, b=b))
    assert len(found) == 1 and found[0].field == "additive"
    assert "a" in found[0].detail and "b" in found[0].detail


def test_a_measure_here_and_an_identifier_there_is_caught(tmp_path):
    """Unlike key/dimension, this pair cannot both be true."""
    a = "table: a\ncolumns:\n  code: {type: integer, role: measure, additive: true}\n"
    b = "table: b\ncolumns:\n  code: {type: integer, role: key, additive: true}\n"
    found = check_consistency(_write(tmp_path, a=a, b=b))
    assert [f.field for f in found] == ["role"]


def test_a_type_collision_is_caught(tmp_path):
    a = "table: a\ncolumns:\n  ref: {type: text, role: key}\n"
    b = "table: b\ncolumns:\n  ref: {type: integer, role: key}\n"
    found = check_consistency(_write(tmp_path, a=a, b=b))
    assert [f.field for f in found] == ["type"]


def test_drafts_are_excluded_unless_asked_for(tmp_path):
    """A draft has not been agreed yet, so disagreeing with a promoted file is
    expected rather than a finding."""
    (tmp_path / "a.yaml").write_text(
        "table: a\ncolumns:\n  price: {type: numeric, unit: BRL}\n", encoding="utf-8")
    (tmp_path / "_draft_b.yaml").write_text(
        "table: b\ncolumns:\n  price: {type: numeric, unit: USD}\n", encoding="utf-8")

    assert check_consistency(tmp_path) == []
    assert len(check_consistency(tmp_path, include_drafts=True)) == 1


def test_the_real_semantics_files_agree_with_each_other():
    """Guards the rule against the actual schema. If this starts failing with
    a wall of foreign keys, the rule has been loosened wrongly."""
    assert check_consistency(include_drafts=True) == []
