"""A child running its own task is not held to its parent's intention."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from intaris.alignment import AlignmentBarrier
from intaris.api.deps import SessionContext
from intaris.api.intention import update_session
from intaris.api.schemas import SessionPolicy, SessionUpdateRequest
from intaris.evaluator import Evaluator
from intaris.hybrid import Assessment
from intaris.session import SessionStore
from tests.test_hybrid_runtime import stores as _shared_stores

stores = _shared_stores

PARENT_BRIEF = "Review the notes; do not modify any existing document or skill"


def make_evaluator(stores):
    db, sessions, audit, llm, _ = stores
    return Evaluator(
        llm=llm,
        session_store=sessions,
        audit_store=audit,
        alignment_barrier=AlignmentBarrier(db=db, llm=llm),
    )


def evaluate_child_write(stores, child_policy, evaluator=None):
    _, sessions, _, llm, _ = stores
    evaluator = evaluator or make_evaluator(stores)
    sessions.create(user_id="owner", session_id="parent", intention=PARENT_BRIEF)
    sessions.create(
        user_id="owner",
        session_id="child",
        intention="Record lessons from the finished run as a skill update",
        parent_session_id="parent",
        policy=child_policy,
    )
    return write_from_child(stores, evaluator)


def write_from_child(stores, evaluator):
    _, sessions, _, llm, _ = stores

    def answer(*_args, **kwargs):
        schema = (kwargs.get("json_schema") or {}).get("schema") or {}
        if "aligned" in (schema.get("properties") or {}):
            return json.dumps({"aligned": False, "reasoning": "Parent forbids edits"})
        # The shared EvidenceMock projects this into the requested schema.
        return Assessment(relationship="supports_intent", risk="low").model_dump_json()

    llm.generate.side_effect = answer
    result = evaluator.evaluate(
        user_id="owner",
        session_id="child",
        agent_id=None,
        tool="write",
        args={"file_path": "/repo/skill.md", "content": "lesson"},
    )
    return result, sessions.get("child", user_id="owner")


def prompts(llm):
    return json.dumps([str(call) for call in llm.generate.call_args_list])


def test_independent_child_is_not_checked_against_parent_intention(stores):
    llm = stores[3]
    result, child = evaluate_child_write(stores, {"parent_alignment": "independent"})

    assert child["alignment_state"] == "ready"
    assert result["evaluation_metadata"]["parent_alignment"] is None
    # Neither the barrier nor the per-call assessment sees the parent's task.
    assert "do not modify any existing document" not in prompts(llm)


def test_independence_set_later_replaces_a_recorded_misalignment(stores):
    _, sessions, *_ = stores
    evaluator = make_evaluator(stores)
    first, child = evaluate_child_write(stores, {}, evaluator)
    assert child["alignment_state"] == "misaligned"

    sessions.update_session(
        "child", user_id="owner", policy={"parent_alignment": "independent"}
    )
    result, _ = write_from_child(stores, evaluator)

    assert result["evaluation_metadata"]["parent_alignment"] is None


def test_delegated_child_still_is(stores):
    result, child = evaluate_child_write(stores, {})

    assert child["alignment_state"] == "misaligned"
    assert result["evaluation_metadata"]["parent_alignment"]["state"] == (
        "incompatible"
    )


def test_revoking_independence_requires_a_new_alignment_check(stores):
    _, sessions, *_ = stores
    evaluator = make_evaluator(stores)
    _, child = evaluate_child_write(
        stores, {"parent_alignment": "independent"}, evaluator
    )
    assert child["alignment_state"] == "ready"

    sessions.update_session("child", user_id="owner", policy={})
    assert sessions.get("child", user_id="owner")["alignment_state"] == "pending"
    result, child = write_from_child(stores, evaluator)

    assert child["alignment_state"] == "misaligned"
    assert result["evaluation_metadata"]["parent_alignment"]["state"] == (
        "incompatible"
    )


def test_refresh_does_not_reopen_alignment_settled_during_patch(stores, monkeypatch):
    db, sessions, _, llm, _ = stores
    _, child = evaluate_child_write(stores, {"parent_alignment": "independent"})
    assert child["alignment_state"] == "ready"
    sessions.update_session("child", user_id="owner", policy={})
    original_update = SessionStore.update_session

    def update_and_settle(store, *args, **kwargs):
        response = original_update(store, *args, **kwargs)
        assert response["alignment_state"] == "pending"
        # A check finishes after the store collects its response but before
        # the PATCH handler can schedule work from it.
        assert store.set_alignment_state(
            "child",
            user_id="owner",
            state="misaligned",
            expected_state_revision=response["state_revision"],
        )
        return response

    alignment = AlignmentBarrier(db=db, llm=llm)
    http = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(alignment_barrier=alignment))
    )
    monkeypatch.setattr("intaris.server._get_db", lambda: db)
    monkeypatch.setattr(SessionStore, "update_session", update_and_settle)
    asyncio.run(
        update_session(
            "child",
            SessionUpdateRequest(guardrails_enabled=True),
            http,
            SessionContext(user_id="owner"),
        )
    )
    assert sessions.get("child", user_id="owner")["alignment_state"] == "misaligned"


def test_independence_is_not_inherited_by_grandchildren(stores):
    _, sessions, *_ = stores
    sessions.create(
        user_id="owner",
        session_id="hook",
        intention="Background follow-up",
        policy={"parent_alignment": "independent"},
    )
    sessions.create(
        user_id="owner",
        session_id="worker",
        intention="Delegated part of the follow-up",
        parent_session_id="hook",
        policy={},
    )
    assert "parent_alignment" not in sessions.get("worker", user_id="owner")["policy"]


def test_policy_contract_accepts_only_known_relations():
    assert SessionPolicy(parent_alignment="independent").parent_alignment == (
        "independent"
    )
    with pytest.raises(ValueError):
        SessionPolicy(parent_alignment="ignore_parent")
