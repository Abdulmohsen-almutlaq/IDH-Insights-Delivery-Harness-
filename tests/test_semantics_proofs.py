"""Proofs that remove a human question, and the ones that must not.

The point of each test here is a review marker that no longer appears. The
danger is the opposite: a rule loose enough to answer a question it cannot
actually answer, which does not fail loudly — it ships a wrong `additive` and
every aggregate built on that column is silently meaningless.
"""

from __future__ import annotations

from aid.catalog import ColumnProfile


def _col(name, type="integer", n_distinct=1000, min=None, max=None, **kw):
    return ColumnProfile(name=name, type=type, nullable=True, n_distinct=n_distinct,
                         min=None if min is None else str(min),
                         max=None if max is None else str(max), **kw)


# -- coordinates: PROVEN ---------------------------------------------------


def test_a_latitude_is_proven_never_summable():
    lat = _col("geolocation_lat", "double precision", 717_372, -36.605, 45.066)
    reason = lat.never_sum_reason()
    assert reason and reason.startswith("PROVEN geographic latitude")


def test_a_longitude_outside_the_latitude_bound_is_named_correctly():
    lng = _col("geolocation_lng", "double precision", 717_615, -101.467, 121.105)
    assert "longitude" in lng.coordinate_reason()


def test_a_low_cardinality_column_inside_the_bound_is_not_a_coordinate():
    """A flag holding -1, 0 and 1 fits ±90 perfectly. Cardinality is what stops
    it being called a place."""
    flag = _col("direction", "integer", n_distinct=3, min=-1, max=1)
    assert flag.coordinate_reason() is None


def test_a_real_measure_is_never_mistaken_for_a_coordinate():
    price = _col("price", "numeric", 5_968, 0.85, 6_735.0)
    assert price.coordinate_reason() is None
    assert price.never_sum_reason() is None


# -- numeric codes: DERIVED, never PROVEN ----------------------------------


def test_a_postcode_is_derived_not_summable():
    zipc = _col("customer_zip_code_prefix", "integer", 14_994, 1003, 99_990)
    reason = zipc.code_reason()
    assert reason and reason.startswith("DERIVED")


def test_the_code_rule_never_claims_to_be_proven():
    """Auto-promotion reads the first word. A code is argued for, not proven,
    and labelling it PROVEN would let it skip the review it still deserves."""
    zipc = _col("seller_zip_code_prefix", "integer", 2_246, 1001, 99_730)
    assert "PROVEN" not in zipc.code_reason()


def test_a_count_that_reaches_zero_is_not_a_code():
    """The distinguishing property: a real count starts at zero, a code does not."""
    qty = _col("items_shipped", "integer", 5_000, 0, 90_000)
    assert qty.code_reason() is None


def test_a_high_cardinality_integer_without_an_identifier_name_is_left_alone():
    """The name is doing real work here, so the rule is DERIVED. Without the
    name test this would silently disable summing on ordinary counts."""
    anon = _col("units", "integer", 5_000, 1, 99_999)
    assert anon.code_reason() is None


# -- derived additivity ----------------------------------------------------


def _proven(col, additive):
    from aid.describe import SemanticsProposal, _prove_column

    proposal = SemanticsProposal(columns=[{
        "name": col.name, "meaning": "m", "role": "measure", "additive": additive}])
    return _prove_column(col, proposal, None)


def test_an_obvious_money_column_no_longer_asks_a_human():
    """Asking whether revenue can be summed trains reviewers to approve without
    reading, and that habit is what gets the hard questions approved too."""
    out = _proven(_col("price", "numeric", 5_968, 0.85, 6_735.0), additive=True)
    assert out.additive is True
    assert out.basis.startswith("DERIVED additive")
    assert not out.basis.startswith("GUESSED")     # GUESSED is what blocks


def test_a_low_cardinality_numeric_still_asks_a_human():
    """20 distinct integers is an ordinal whatever it is called, and summing an
    ordinal is meaningless in a way no query can detect."""
    out = _proven(_col("payment_installments", "integer", 24, 0, 24), additive=True)
    assert out.basis.startswith("SUSPECT") or out.additive is None


def test_a_physical_dimension_is_left_to_a_human_on_purpose():
    """Summing shipped weight is meaningful; summing product width is not. No
    query separates them, and a system that pretends to is worse than one that
    asks."""
    out = _proven(_col("product_width_cm", "integer", 95, 6, 118), additive=True)
    assert out.basis.startswith("GUESSED") or out.additive is None


def test_a_coordinate_overrides_a_model_that_called_it_additive():
    out = _proven(_col("geolocation_lat", "double precision", 717_372, -36.6, 45.1),
                  additive=True)
    assert out.additive is False and out.never_sum is True
