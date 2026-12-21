"""An automatic undo must never overwrite a change a person made after the action.

Two layers are tested: the check before the undo (the world must still be as this incident's action left
it), and compare-and-set on the platform, which closes the gap between that check and the write.
"""
import pytest

from demo.shop.controlplane import ControlPlane, StaleWrite
from lamplighter import prove
from lamplighter.actions import Conflict, ControlPlaneClient, execute, undo_action
from lamplighter.config import LOOPBACK_HOSTS
from lamplighter.orchestrator import Orchestrator
from lamplighter.policy import Policy, Rule
from lamplighter.store import Store
from tests.helpers import T0, Clock, FakeActuator, FakeTelemetry, bad_release, healthy, payments_timeouts, settings
from tests.test_orchestrator import AUTO, PASS, drive


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(prove, "preflight", lambda plan, cases, actuator, settings: dict(PASS))
    tel = FakeTelemetry()
    healthy(tel, T0, T0 + 60)
    tel.change("chg-1", T0 + 59.8, "deploy", "checkout", "v1", "v2")
    bad_release(tel, T0 + 60, T0 + 300)            # the rollback never helps in these tests
    clock = Clock(T0 + 64)
    store, actuator = Store(tmp_path / "db.sqlite"), FakeActuator(release="v2")
    return clock, store, actuator, Orchestrator(settings(tmp_path), store, tel, actuator, AUTO, clock=clock)


def test_undo_is_skipped_when_a_person_deployed_after_the_action(world):
    clock, store, actuator, orch = world
    drive(orch, clock, {"VERIFYING"})
    assert actuator.releases["checkout"] == "v1"                  # Lamplighter rolled back
    actuator.releases["checkout"] = "v2-hotfix"                   # then an engineer ships a hotfix
    incident = drive(orch, clock, {"ESCALATED", "RESOLVED"}, limit=200)
    assert incident["state"] == "ESCALATED"
    assert actuator.releases["checkout"] == "v2-hotfix"           # the hotfix was not overwritten
    assert actuator.applied == [("deploy", "checkout", "v1")]     # and no undo was sent at all
    assert incident["data"]["revert"]["status"] == "SKIPPED"
    assert "NOT undone" in incident["data"]["outcome"]["reason"] and "v2-hotfix" in incident["data"]["outcome"]["reason"]
    assert any(e["event"] == "undo_skipped" for e in store.audit_trail(incident["id"]))


def test_undo_loses_the_race_cleanly_when_the_change_lands_between_check_and_write(world):
    clock, store, actuator, orch = world
    drive(orch, clock, {"VERIFYING"})
    real_state = actuator.state

    def state_then_human_deploy():
        snapshot = real_state()                    # the check sees v1 ...
        actuator.releases["checkout"] = "v2-hotfix"  # ... and the hotfix lands right after it
        return snapshot

    drive(orch, clock, {"REVERTING"}, limit=200)
    actuator.state = state_then_human_deploy
    incident = drive(orch, clock, {"ESCALATED"})
    assert actuator.releases["checkout"] == "v2-hotfix"           # compare-and-set refused the undo
    assert ("deploy", "checkout", "v2") not in actuator.applied
    assert incident["data"]["revert"]["status"] == "SKIPPED"


def test_undo_still_happens_when_nothing_changed_since_the_action(world):
    clock, store, actuator, orch = world
    incident = drive(orch, clock, {"ESCALATED", "RESOLVED"}, limit=200)
    assert incident["state"] == "ESCALATED" and "was undone" in incident["data"]["outcome"]["reason"]
    assert actuator.releases["checkout"] == "v2"


def test_forward_action_does_nothing_if_the_release_changes_at_the_last_moment(world):
    clock, store, actuator, orch = world
    drive(orch, clock, {"ACTING"})
    actuator.releases["checkout"] = "v3"                          # after the gate's check, before the action
    incident = drive(orch, clock, {"ESCALATED", "VERIFYING"})
    assert incident["state"] == "ESCALATED" and actuator.releases["checkout"] == "v3" and actuator.applied == []


def test_config_undo_is_skipped_when_the_value_was_changed_again(tmp_path, monkeypatch):
    monkeypatch.setattr(prove, "preflight", lambda *a: dict(PASS))
    tel = FakeTelemetry()
    healthy(tel, T0, T0 + 60)
    tel.change("chg-9", T0 + 59.8, "config", "checkout", 800, 5, key="payments.timeout_ms")
    payments_timeouts(tel, T0 + 60, T0 + 300)
    clock = Clock(T0 + 64)
    actuator = FakeActuator(release="v1", config={"payments.timeout_ms": 5})
    orch = Orchestrator(settings(tmp_path), Store(tmp_path / "db.sqlite"), tel, actuator, AUTO, clock=clock)
    drive(orch, clock, {"VERIFYING"})
    assert actuator.config["checkout"]["payments.timeout_ms"] == 800
    actuator.config["checkout"]["payments.timeout_ms"] = 1200     # a person tunes it afterwards
    incident = drive(orch, clock, {"ESCALATED"}, limit=200)
    assert actuator.config["checkout"]["payments.timeout_ms"] == 1200
    assert incident["data"]["revert"]["status"] == "SKIPPED"


def test_undo_action_is_pinned_to_what_the_action_left_behind():
    plan = {"kind": "rollback_release", "service": "checkout", "from": "v2", "to": "v1",
            "inverse": {"kind": "deploy", "service": "checkout", "release": "v2"}}
    assert undo_action(plan) == {"kind": "deploy", "service": "checkout", "release": "v2", "expect": "v1"}
    actuator = FakeActuator(release="v9")
    with pytest.raises(Conflict):
        execute(actuator, undo_action(plan), "key-undo-1")
    assert actuator.releases["checkout"] == "v9" and actuator.applied == []


def test_the_demo_control_plane_enforces_compare_and_set_and_keeps_retries_idempotent(tmp_path):
    plane = ControlPlane(tmp_path, 0, "t" * 24, isolation="process")
    plane.live.release_dirs["checkout"] = plane._release_dir("checkout", "v1")
    plane.live.spawn = lambda service, release="v1": None          # no processes needed for this contract
    monkey_healthy = __import__("demo.shop.controlplane", fromlist=["x"])
    original = monkey_healthy.wait_healthy
    monkey_healthy.wait_healthy = lambda url, timeout_s=20.0: True
    try:
        with pytest.raises(StaleWrite):
            plane.deploy("checkout", "v2", "key-00000001", "lamplighter", expect="v1_1")
        assert plane.state["releases"]["checkout"] == "v1"
        first = plane.deploy("checkout", "v2", "key-00000002", "lamplighter", expect="v1")
        assert first["ok"] and plane.state["releases"]["checkout"] == "v2"
        again = plane.deploy("checkout", "v2", "key-00000002", "lamplighter", expect="v1")   # a retry, same key
        assert again["deduplicated"]                                # not a conflict: it already happened
        with pytest.raises(StaleWrite):
            plane.set_config("checkout", "payments.timeout_ms", 800, "key-00000003", "lamplighter", expect=5)
        plane.set_config("checkout", "payments.timeout_ms", 900, "key-00000004", "lamplighter", expect=800)
        assert plane.state["config"]["checkout"]["payments.timeout_ms"] == 900
    finally:
        monkey_healthy.wait_healthy = original
        plane._changes.close()


def test_http_409_from_the_control_plane_is_a_conflict_not_a_retry(tmp_path):
    plane = ControlPlane(tmp_path, 0, "t" * 24, isolation="process")
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        plane.base_port = sock.getsockname()[1]
    plane.serve()
    try:
        client = ControlPlaneClient(plane.url, "t" * 24, LOOPBACK_HOSTS)
        with pytest.raises(Conflict):
            client.deploy("checkout", "v2", "key-00000009", expect="v7")
        assert plane.state["releases"]["checkout"] == "v1"
    finally:
        plane._server.shutdown(); plane._server.server_close(); plane._changes.close()
