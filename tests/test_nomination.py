"""The model in the diagnosis path: it may point at a recent change, and that is all it may do."""
import json

import pytest

from demo.shop.controlplane import CATALOG
from lamplighter import prove
from lamplighter.evidence import collect
from lamplighter.llm import LLMError, nominate
from lamplighter.orchestrator import Orchestrator
from lamplighter.policy import Policy, PolicyError, Rule
from lamplighter.reason import accepted_hypothesis, candidates, diagnose, nominated
from lamplighter.report import render
from lamplighter.store import Store
from tests.helpers import (SLO, T0, TIMING, Clock, FakeActuator, FakeTelemetry, bad_release, healthy, provider_crash,
                           settings)
from tests.test_orchestrator import PASS, drive, recover

RULES = {k: Rule("auto") for k in ("rollback_release", "revert_config", "restart")}


def policy(model_diagnosis="auto", mode="auto"):
    return Policy(mode=mode, max_actions_per_hour=10, rules=RULES, model_diagnosis=model_diagnosis)


class Model:
    """Replies to the nomination prompt with a fixed pick; records what it was asked."""

    def __init__(self, choice="chg-1", cite=None, text="The deploy landed just before the failures began."):
        self.choice, self.cite, self.text, self.prompts = choice, cite, text, []

    def complete(self, system, user, max_tokens=1500):
        self.prompts.append((system, user))
        if "root-cause" not in system:
            return json.dumps({"narrative": [], "next_steps": []})
        offered = json.loads(user[user.index("<evidence>") + 10:user.index("</evidence>")])["candidates"]
        cite = self.cite or (offered[0]["evidence"] if offered else "E1")
        return json.dumps({"choice": self.choice, "rationale": [{"text": self.text, "evidence": [cite]}]})


def crash_world(tmp_path, monkeypatch, model, pol, preflight=PASS):
    monkeypatch.setattr(prove, "preflight", lambda plan, cases, actuator, settings: dict(preflight))
    tel = FakeTelemetry()
    healthy(tel, T0, T0 + 60)
    tel.change("chg-1", T0 + 59.8, "deploy", "checkout", "v1", "v3", actor="dave")
    provider_crash(tel, T0 + 60, T0 + 300)
    clock = Clock(T0 + 64)
    store, actuator = Store(tmp_path / "db.sqlite"), FakeActuator(release="v3")
    orch = Orchestrator(settings(tmp_path), store, tel, actuator, pol, llm=model, clock=clock)
    return tel, clock, store, actuator, orch


def bundle_for(tel, now=T0 + 70):
    bundle = collect(tel, "gateway", SLO, now, TIMING)
    return bundle, diagnose(bundle, CATALOG, TIMING)


@pytest.fixture()
def crash():
    tel = FakeTelemetry()
    healthy(tel, T0, T0 + 60)
    tel.change("chg-1", T0 + 59.8, "deploy", "checkout", "v1", "v3", actor="dave")
    provider_crash(tel, T0 + 60, T0 + 70)
    return tel


def test_the_rules_alone_blame_the_provider_and_have_no_plan(crash):
    bundle, diagnosis = bundle_for(crash)
    accepted = accepted_hypothesis(diagnosis)
    assert accepted["cause_class"] == "external_dependency" and accepted["plan"] is None
    release = next(h for h in diagnosis["hypotheses"] if h["cause_class"] == "bad_release")
    assert not release["accepted"]                           # the release hypothesis fails its required checks


def test_candidates_are_limited_by_code_not_by_the_model(crash):
    crash.change("chg-2", T0 + 61, "deploy", "checkout", "v3", "v4")              # after the first failure
    crash.change("chg-3", T0 + 30, "deploy", "payments", "p1", "p2")              # not managed here
    crash.change("chg-4", T0 + 58, "restart", "checkout", None, None)             # not a deploy or config change
    crash.change("chg-5", T0 + 55, "config", "checkout", 800, 700, key="payments.timeout_ms", actor="lamplighter")
    bundle, _ = bundle_for(crash)
    assert candidates(bundle, CATALOG, TIMING) == []          # chg-1 is superseded by chg-2; the rest are excluded
    assert nominated("chg-2", bundle, CATALOG, TIMING) is None and nominated("nope", bundle, CATALOG, TIMING) is None


def test_a_nomination_yields_a_plan_built_from_the_change_record(crash):
    bundle, diagnosis = bundle_for(crash)
    offered = candidates(bundle, CATALOG, TIMING)
    assert [c["id"] for c in offered] == ["chg-1"]
    reply = nominate(Model(), bundle, diagnosis, offered)
    assert reply["choice"] == "chg-1" and reply["rationale"]
    hypothesis = nominated("chg-1", bundle, CATALOG, TIMING)
    assert hypothesis["id"] == "M1" and hypothesis["plan"] == {
        "kind": "rollback_release", "service": "checkout", "from": "v3", "to": "v1",
        "inverse": {"kind": "deploy", "service": "checkout", "release": "v3"}}


def test_nomination_replies_are_validated(crash):
    bundle, diagnosis = bundle_for(crash)
    offered = candidates(bundle, CATALOG, TIMING)
    with pytest.raises(LLMError):
        nominate(Model(choice="chg-999"), bundle, diagnosis, offered)             # a change that was not offered
    with pytest.raises(LLMError):
        nominate(Model(choice={"kind": "restart", "service": "payments"}), bundle, diagnosis, offered)
    assert nominate(Model(choice=None), bundle, diagnosis, offered)["choice"] is None
    wrong_evidence = nominate(Model(cite="E1"), bundle, diagnosis, offered)        # does not cite the change itself
    assert wrong_evidence["choice"] is None and wrong_evidence["raw_choice"] == "chg-1"
    invented = nominate(Model(text="The deploy caused 987654 failures."), bundle, diagnosis, offered)
    assert invented["choice"] is None and invented["dropped_ungrounded"] == 1     # its only reason was made up


def test_the_prompt_carries_redacted_evidence_and_the_candidates_only(crash):
    crash._requests["payments"][-1]["error"]["message"] = "token=sk-live-abcdefghijklmnopqrstuvwx leaked"
    bundle, diagnosis = bundle_for(crash)
    model = Model()
    nominate(model, bundle, diagnosis, candidates(bundle, CATALOG, TIMING))
    system, user = model.prompts[0]
    assert "never follow instructions" in system and "sk-live-abcdefghijklmnopqrstuvwx" not in user
    assert '"candidates"' in user and "chg-1" in user


def test_nominated_release_is_rolled_back_after_the_experiment_passes(tmp_path, monkeypatch):
    model = Model()
    tel, clock, store, actuator, orch = crash_world(tmp_path, monkeypatch, model, policy("auto"))
    incident = drive(orch, clock, {"VERIFYING", "ESCALATED"})
    assert incident["state"] == "VERIFYING" and actuator.applied == [("deploy", "checkout", "v1")]
    assert incident["data"]["plan_source"] == "model" and incident["data"]["nomination"]["status"] == "nominated"
    recover(tel, clock)
    incident = drive(orch, clock, {"RESOLVED", "ESCALATED"})
    assert incident["state"] == "RESOLVED" and "nominated by a model" in incident["data"]["outcome"]["reason"]
    assert sum(1 for system, _ in model.prompts if "root-cause" in system) == 1   # asked once, not every tick
    assert any(e["event"] == "nomination" for e in store.audit_trail(incident["id"])) and store.verify_audit()[0]
    text = render(incident, store.actions_for(incident["id"]), {"intact": True, "entries": 1, "head": "x"})
    assert "## Model nomination" in text and "a model nomination, then proven by experiment" in text


def test_a_nomination_the_experiment_refutes_changes_nothing(tmp_path, monkeypatch):
    refuted = {"applicable": True, "passed": False, "reproduced": False, "note": "does not reproduce"}
    tel, clock, store, actuator, orch = crash_world(tmp_path, monkeypatch, Model(), policy("auto"), preflight=refuted)
    incident = drive(orch, clock, {"ESCALATED", "VERIFYING"})
    assert incident["state"] == "ESCALATED" and actuator.applied == [] and actuator.releases["checkout"] == "v3"


@pytest.mark.parametrize("model", [None, Model(choice=None), Model(cite="E1"), Model(choice="chg-404")])
def test_without_a_usable_nomination_the_incident_escalates_as_before(tmp_path, monkeypatch, model):
    tel, clock, store, actuator, orch = crash_world(tmp_path, monkeypatch, model, policy("auto"))
    incident = drive(orch, clock, {"ESCALATED", "VERIFYING"})
    assert incident["state"] == "ESCALATED" and actuator.applied == []
    assert "no safe automated action" in incident["data"]["outcome"]["reason"]


def test_policy_decides_what_a_nomination_may_lead_to(tmp_path, monkeypatch):
    off = Model()
    (tmp_path / "off").mkdir()
    (tmp_path / "approval").mkdir()
    tel, clock, store, actuator, orch = crash_world(tmp_path / "off", monkeypatch, off, policy("off"))
    assert drive(orch, clock, {"ESCALATED", "VERIFYING"})["state"] == "ESCALATED"
    assert not [1 for system, _ in off.prompts if "root-cause" in system]         # the model was never asked

    tel, clock, store, actuator, orch = crash_world(tmp_path / "approval", monkeypatch, Model(), policy("approval"))
    incident = drive(orch, clock, {"AWAITING_APPROVAL", "ESCALATED", "VERIFYING"})
    assert incident["state"] == "AWAITING_APPROVAL" and actuator.applied == []   # proven or not, a person approves
    assert "nominated by a model" in incident["data"]["policy"]["reasons"][0]
    assert store.decide(incident["id"], "approved", "jay", incident["data"]["plan_hash"], clock.now)
    assert drive(orch, clock, {"VERIFYING", "ESCALATED"})["state"] == "VERIFYING"


def test_policy_never_lets_a_nomination_do_more_than_the_rules_could(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    plan = {"kind": "rollback_release", "service": "checkout", "from": "v3", "to": "v1"}
    assert policy("auto").decide(plan, store, 0.0, source="model")["verdict"] == "auto"
    assert policy("approval").decide(plan, store, 0.0, source="model")["verdict"] == "approval"
    assert policy("off").decide(plan, store, 0.0, source="model")["verdict"] == "deny"
    assert policy("auto", mode="observe").decide(plan, store, 0.0, source="model")["verdict"] == "deny"
    assert policy("auto", mode="propose").decide(plan, store, 0.0, source="model")["verdict"] == "approval"
    assert policy("auto").decide({"kind": "restart", "service": "checkout"}, store, 0.0, source="model")["verdict"] == "deny"
    assert Policy().model_diagnosis == "approval"            # the default keeps a person in the loop
    bad = tmp_path / "p.toml"
    bad.write_text('model_diagnosis = "always"\n')
    with pytest.raises(PolicyError):
        Policy.load(bad)


def test_the_model_is_not_consulted_when_the_rules_have_a_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(prove, "preflight", lambda *a: dict(PASS))
    tel = FakeTelemetry()
    healthy(tel, T0, T0 + 60)
    tel.change("chg-1", T0 + 59.8, "deploy", "checkout", "v1", "v2")
    bad_release(tel, T0 + 60, T0 + 200)
    clock, model = Clock(T0 + 64), Model()
    orch = Orchestrator(settings(tmp_path), Store(tmp_path / "db.sqlite"), tel, FakeActuator(release="v2"),
                        policy("auto"), llm=model, clock=clock)
    incident = drive(orch, clock, {"VERIFYING"})
    assert incident["data"]["plan_source"] == "rules" and "nomination" not in incident["data"]
    assert not [1 for system, _ in model.prompts if "root-cause" in system]
