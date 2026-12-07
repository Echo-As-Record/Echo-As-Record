"""Working closure regressions using synthetic records through the SDK."""

import pytest
from ear_contracts import new_id
from ear_dependency.domain import Step, Trigger, event_causes
from ear_dependency.records import load, put
from ear_storage_client import Context

from .fixtures import World


def test_ignored_history_does_not_consume_working_limit():
    w = World(max_records=10)
    w.seed("source")
    w.node("a", ["source"])
    event = w.change("source")
    w.client.write(
        [put(Trigger(event=event, status="ignored", reason="raw_append")) for _ in range(6000)],
        Context.system(),
    ).check()
    assert len(w.service.records()) == 1
    w.service.tick()
    assert len(w.requests("a")) == 1
    assert len(w.service.records()) == 2
    # Audit remains available explicitly, with a bounded diagnostic read.
    with pytest.raises(RuntimeError, match="record_limit"):
        w.service.records(history=True)


def test_open_work_over_limit_fails_without_partial_scheduling():
    w = World(max_records=2)
    w.seed("source")
    w.node("a", ["source"])
    for _ in range(3):
        w.change("source")
    with pytest.raises(RuntimeError, match="record_limit"):
        w.service.tick()
    assert not w.requests()


def test_terminal_chain_and_pending_generation_recover_from_v1_payloads():
    w = World()
    w.seed("source")
    event = w.change("source")
    trigger = w.triggers()[0]
    trigger.status = "waiting"
    successor = Step(target_id=new_id(), target_type="plugin_a", target_version=1, state="done")
    upstream = Step(
        target_id=successor.target_id,
        target_type="plugin_a",
        target_version=1,
        state="done",
        successor_id=successor.id,
    )
    step = Step(
        target_id=new_id(),
        target_type="plugin_b",
        target_version=1,
        state="done",
        trigger_ids=[trigger.id],
        upstream_step_ids=[upstream.id],
        pending_causes=event_causes(event),
    )
    w.client.write(
        [put(trigger, 1), put(step), put(upstream), put(successor)], Context.system()
    ).check()
    records = load(w.client, 4)
    assert set(records) == {trigger.id, step.id, upstream.id, successor.id}
    with pytest.raises(RuntimeError, match="record_limit"):
        load(w.client, 3)
    w.service.tick()
    assert w.service.records() == []
    assert event.event_id == trigger.event.event_id


def test_terminal_target_history_preserves_generation_with_small_working_limit():
    w = World(max_records=3)
    w.seed("source")
    target = w.node("a", ["source"])
    # Unreferenced terminal history exceeds the working budget, but latest lookup
    # retains only one candidate and must not reset the generation to one.
    w.client.write(
        [
            put(
                Step(
                    target_id=target,
                    target_type="plugin_a",
                    target_version=1,
                    state="done",
                    generation=n,
                )
            )
            for n in range(1, 8)
        ],
        Context.system(),
    ).check()
    w.change("source")
    w.service.tick()
    steps = [r for r in w.service.records() if isinstance(r, Step)]
    assert len(steps) == 1 and steps[0].generation == 8
    assert steps[0].reason == "generation_limit"
    assert not w.requests()
