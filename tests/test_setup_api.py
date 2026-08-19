"""The setup screen's endpoint.

What matters here is not that the JSON has the right shape — it is that a
button's enabled state and the reason beside it come from ONE place. A screen
saying "ready" while the endpoint refuses is the failure this file exists to
catch, so the tests assert the two agree.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("AID_ENABLE_AUTHORING", raising=False)
    import aid.api

    return TestClient(aid.api.app)


@pytest.fixture
def writable(monkeypatch):
    monkeypatch.setenv("AID_ENABLE_AUTHORING", "1")
    import aid.api

    return TestClient(aid.api.app)


def _step(payload: dict, step_id: str) -> dict:
    return next(s for s in payload["steps"] if s["id"] == step_id)


# --------------------------------------------------------------------------
# shape
# --------------------------------------------------------------------------


def test_the_steps_come_back_in_dependency_order(client):
    """The order is the contract: each step is only reachable once the one
    before it is done, and the page renders them in exactly this sequence."""
    steps = [s["id"] for s in client.get("/api/admin/setup").json()["steps"]]
    assert steps == ["database", "sandbox", "model", "catalog", "semantics", "watch"]


def test_next_step_is_the_first_unfinished_one(client):
    payload = client.get("/api/admin/setup").json()
    unfinished = [s["id"] for s in payload["steps"] if not s["done"]]
    assert payload["next_step"] == (unfinished[0] if unfinished else None)


def test_the_schema_is_named_whether_or_not_it_worked(client):
    """An empty result and a wrong AID_DB_SCHEMA are the same screen otherwise,
    and that ambiguity is the most common way this setup fails."""
    database = client.get("/api/admin/setup").json()["database"]
    assert "schema" in database
    if not database["ok"]:
        assert database["detail"]


def test_the_credential_steps_offer_no_button(client):
    """A database password and a sandbox token must not travel through an
    unauthenticated page. Those two steps say what to do instead."""
    payload = client.get("/api/admin/setup").json()
    for step_id in ("database", "sandbox"):
        step = _step(payload, step_id)
        assert step["action"] is None
        assert step["hint"]


# --------------------------------------------------------------------------
# the button and the endpoint must agree
# --------------------------------------------------------------------------


def test_a_disabled_button_always_says_why(client):
    payload = client.get("/api/admin/setup").json()
    for step in payload["steps"]:
        action = step["action"]
        if action and not action["enabled"]:
            assert action["disabled_reason"], f"{step['id']} is off with no reason"


def test_an_enabled_button_carries_no_stale_reason(writable):
    """A reason left standing beside a live button is a claim the UI would have
    to know to ignore."""
    payload = writable.get("/api/admin/setup").json()
    for step in payload["steps"]:
        action = step["action"]
        if action and action["enabled"]:
            assert action["disabled_reason"] is None


def test_every_button_states_what_it_will_spend(client):
    """`describe` is one model call per table. A click that costs money must
    not be the first place that is mentioned."""
    payload = client.get("/api/admin/setup").json()
    for step in payload["steps"]:
        if step["action"]:
            assert step["action"]["cost"]


def test_the_describe_cost_names_the_number_of_calls(client):
    action = _step(client.get("/api/admin/setup").json(), "semantics")["action"]
    assert "call" in action["cost"]


def test_read_only_instances_offer_no_working_button(client):
    """Authoring off means the endpoints refuse, so the buttons must too."""
    payload = client.get("/api/admin/setup").json()
    assert payload["authoring_enabled"] is False
    assert all(not s["action"]["enabled"] for s in payload["steps"] if s["action"])


# --------------------------------------------------------------------------
# the write path
# --------------------------------------------------------------------------


def test_the_gate_refuses_when_authoring_is_off(client):
    assert client.post("/api/admin/setup/catalog",
                       headers={"X-AID-Authoring": "1"}).status_code == 403
    assert client.post("/api/admin/setup/describe",
                       headers={"X-AID-Authoring": "1"}).status_code == 403


def test_a_request_without_the_ui_header_is_refused(writable):
    """A form post or an <img> cannot set a custom header. This is what stops
    another page in the browser from spending the operator's credits."""
    response = writable.post("/api/admin/setup/catalog")
    assert response.status_code == 400
    assert "X-AID-Authoring" in str(response.json()["detail"])


def test_describing_a_table_that_is_not_in_the_catalog_is_refused(writable):
    """Refused before the model is called, so a typo costs nothing."""
    response = writable.post("/api/admin/setup/describe",
                             headers={"X-AID-Authoring": "1"},
                             json={"tables": ["no_such_table_anywhere"]})
    assert response.status_code in (409, 422)
    if response.status_code == 422:
        assert "no_such_table_anywhere" in str(response.json()["detail"])


# --------------------------------------------------------------------------
# the sandbox step reports where code will run
# --------------------------------------------------------------------------


def test_a_configured_executor_is_reported_as_remote(monkeypatch):
    monkeypatch.setenv("AID_SANDBOX_URL", "http://127.0.0.1:9")
    import aid.api

    payload = TestClient(aid.api.app).get("/api/admin/setup").json()
    assert payload["sandbox"]["kind"] == "remote"
    assert payload["sandbox"]["target"] == "http://127.0.0.1:9"
    # Nothing is listening, so it must not claim to be ready.
    assert payload["sandbox"]["ok"] is False
    assert _step(payload, "sandbox")["detail"]


def test_with_no_url_the_sandbox_is_local_docker(monkeypatch):
    monkeypatch.delenv("AID_SANDBOX_URL", raising=False)
    import aid.api

    assert TestClient(aid.api.app).get("/api/admin/setup").json()["sandbox"]["kind"] == "docker"
