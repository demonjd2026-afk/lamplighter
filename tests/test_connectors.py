"""The Loki and Kubernetes connectors, against local stand-ins for the two HTTP APIs (tests/fakes.py)."""
import json
import time

import pytest

from lamplighter.actions import ActionError, Conflict, TransientError, execute, precondition, undo_action
from lamplighter.cli import connect
from lamplighter.config import LOOPBACK_HOSTS, ConfigError, Settings
from lamplighter.connectors.kubernetes import (ACTION_ANNOTATION, RESTART_ANNOTATION, ChangeJournal, KubeClient,
                                               KubernetesActuator, image_tag, parse_value)
from lamplighter.connectors.loki import LokiError, LokiRecords
from lamplighter.detect import evaluate
from lamplighter.evidence import collect
from lamplighter.reason import accepted_hypothesis, diagnose
from lamplighter.telemetry import Composite
from tests.fakes import FakeKube, FakeLoki
from tests.helpers import SLO, TIMING, Clock

CATALOG = {"services": {
    "gateway": {"deps": ["checkout"], "edge": True, "managed": False, "slo": {"target": 0.99, "latency_ms": 2000}},
    "checkout": {"deps": ["payments"], "managed": True, "restart_safe": True, "has_releases": True, "has_config": True,
                 "kubernetes": {"deployment": "checkout", "container": "app", "configmap": "checkout-config"}},
    "payments": {"deps": [], "managed": False, "external": True},
}}
NS = "shop"


# ---- Loki ------------------------------------------------------------------------
@pytest.fixture()
def loki():
    fake = FakeLoki()
    yield fake
    fake.close()


def test_loki_records_are_read_filtered_and_given_missing_fields(loki):
    clock = Clock(1000.0)
    loki.push("checkout", 990.0, {"kind": "request", "status": 200, "latency_ms": 12.5}, version="1.8.3")
    loki.push("checkout", 991.0, {"kind": "call", "target": "payments", "status": 200, "latency_ms": 30, "error": None})
    loki.push("checkout", 992.0, {"kind": "request", "status": "500", "latency_ms": 9})     # wrong type: skipped
    loki.push("checkout", 993.0, "not json at all")
    loki.push("payments", 994.0, {"kind": "request", "status": 200, "latency_ms": 3})       # another service
    source = LokiRecords(loki.url, LOOPBACK_HOSTS, token="s3cret-token", tenant="team-a", clock=clock)
    requests = source.requests("checkout", 900.0, 1000.0)
    assert [(r["ts"], r["service"], r["release"]) for r in requests] == [(990.0, "checkout", "1.8.3")]
    assert [c["target"] for c in source.calls("checkout", 900.0, 1000.0)] == ["payments"]
    assert source.skipped_lines() == 2
    sent = loki.queries[0]
    assert sent["query"] == '{service="checkout"}' and sent["direction"] == "forward"
    headers = {name.lower(): value for name, value in sent["headers"].items()}
    assert headers["authorization"] == "Bearer s3cret-token" and headers["x-scope-orgid"] == "team-a"


def test_loki_reads_only_what_is_new_and_never_duplicates(loki):
    clock = Clock(1000.0)
    source = LokiRecords(loki.url, LOOPBACK_HOSTS, clock=clock)
    loki.push("checkout", 995.0, {"kind": "request", "status": 200, "latency_ms": 1, "trace_id": "a"})
    assert len(source.requests("checkout", 900.0, 1001.0)) == 1
    clock.now = 1010.0
    loki.push("checkout", 1005.0, {"kind": "request", "status": 500, "latency_ms": 1, "trace_id": "b"})
    assert [r["trace_id"] for r in source.requests("checkout", 900.0, 1011.0)] == ["a", "b"]
    second = loki.queries[-1]
    assert int(second["start"]) >= int((995.0 - 5.0) * 1e9)       # only the tail was asked for again
    clock.now = 1010.2                                             # inside the refresh interval: no new query
    count = len(loki.queries)
    source.requests("checkout", 900.0, 1011.0)
    assert len(loki.queries) == count


def test_loki_extends_backwards_when_asked_for_older_data(loki):
    clock = Clock(5000.0)
    for ts in (4000.0, 4500.0, 4990.0):
        loki.push("checkout", ts, {"kind": "request", "status": 200, "latency_ms": 1, "trace_id": str(ts)})
    source = LokiRecords(loki.url, LOOPBACK_HOSTS, clock=clock)
    assert len(source.requests("checkout", 4980.0, 5000.0)) == 1   # a short window first (detection)
    assert len(source.requests("checkout", 3900.0, 5000.0)) == 3   # then the long look back (evidence)
    assert len(source.requests("checkout", 3900.0, 5000.0)) == 3


def test_loki_pages_through_more_lines_than_one_response_holds(loki, monkeypatch):
    monkeypatch.setattr("lamplighter.connectors.loki.PAGE_LIMIT", 10)
    clock = Clock(2000.0)
    for i in range(35):
        loki.push("checkout", 1900.0 + i, {"kind": "request", "status": 200, "latency_ms": 1, "trace_id": f"t{i}"})
    source = LokiRecords(loki.url, LOOPBACK_HOSTS, clock=clock)
    assert len(source.requests("checkout", 1800.0, 2000.0)) == 35


def test_loki_outage_keeps_serving_the_cache_and_a_cold_start_fails_loudly(loki):
    clock = Clock(1000.0)
    source = LokiRecords(loki.url, LOOPBACK_HOSTS, clock=clock)
    loki.fail = True
    with pytest.raises(LokiError):
        source.requests("checkout", 900.0, 1000.0)                 # nothing cached: do not pretend it is quiet
    loki.fail = False
    clock.now = 1002.0
    loki.push("checkout", 995.0, {"kind": "request", "status": 200, "latency_ms": 1})
    assert len(source.requests("checkout", 900.0, 1002.0)) == 1
    loki.fail, clock.now = True, 1010.0
    assert len(source.requests("checkout", 900.0, 1010.0)) == 1    # Loki is down: the cache still answers
    assert source.errors == 2


def test_loki_refuses_hosts_and_selectors_it_should_not_use(loki):
    with pytest.raises(ConfigError):
        LokiRecords("https://loki.example.com", LOOPBACK_HOSTS)
    with pytest.raises(LokiError):
        LokiRecords(loki.url, LOOPBACK_HOSTS, selector='{app="checkout"}')
    source = LokiRecords(loki.url, LOOPBACK_HOSTS)
    assert source.requests('x"} or {a="', 0.0, 1.0) == [] and not loki.queries     # never reaches the query


# ---- Kubernetes -----------------------------------------------------------------------
@pytest.fixture()
def kube():
    clock = Clock(10_000.0)
    fake = FakeKube(clock)
    fake.add_deployment(NS, "checkout", "registry.example/shop/checkout:1.8.2")
    fake.add_configmap(NS, "checkout-config", {"payments.timeout_ms": "800", "feature.flag": "on"})
    clock.now += 600
    fake.human_set_image(NS, "checkout", "registry.example/shop/checkout:1.8.3")
    clock.now += 30
    client = KubeClient(fake.url)
    actuator = KubernetesActuator(client, NS, lambda: CATALOG, clock=clock, sleep=lambda _s: None, rollout_timeout_s=5)
    yield fake, clock, client, actuator
    fake.close()


def test_image_tags_and_configmap_values():
    assert image_tag("registry.example:5000/shop/checkout:1.8.3") == "1.8.3"
    assert image_tag("checkout") == "latest" and image_tag("r/checkout@sha256:abc") == "sha256:abc"
    assert parse_value("800") == 800 and parse_value("0800") == "0800" and parse_value("on") == "on"


def test_state_reads_releases_and_config_from_the_cluster(kube):
    fake, clock, client, actuator = kube
    state = actuator.state()
    assert state["releases"] == {"checkout": "1.8.3"}
    assert state["config"] == {"checkout": {"payments.timeout_ms": 800, "feature.flag": "on"}}
    assert state["sandbox_isolation"]["runs_patches"] is False


def test_rollback_restores_the_previous_pod_template_and_is_idempotent(kube):
    fake, clock, client, actuator = kube
    plan = {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2"}
    assert precondition(actuator, plan)[0]
    result = execute(actuator, plan, "inc-1:abcd:do")
    assert result["ok"] and result["change"]["from"] == "1.8.3" and result["change"]["to"] == "1.8.2"
    assert fake.image(NS, "checkout") == "registry.example/shop/checkout:1.8.2"
    template = fake.deployment(NS, "checkout")["spec"]["template"]
    assert "pod-template-hash" not in template["metadata"]["labels"]         # the controller's label is not copied
    assert fake.deployment(NS, "checkout")["metadata"]["annotations"][ACTION_ANNOTATION] == "inc-1:abcd:do"
    puts = sum(1 for method, _ in fake.requests if method == "PUT")
    again = execute(actuator, plan, "inc-1:abcd:do")                         # the response was lost; retry
    assert again["ok"] and sum(1 for method, _ in fake.requests if method == "PUT") == puts   # nothing written twice


def test_rollback_refuses_when_a_person_deployed_something_else_first(kube):
    fake, clock, client, actuator = kube
    fake.human_set_image(NS, "checkout", "registry.example/shop/checkout:1.8.4")
    with pytest.raises(Conflict):
        execute(actuator, {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2"}, "k-000001")
    assert fake.image(NS, "checkout").endswith(":1.8.4")


def test_a_write_that_races_with_a_human_change_is_refused_by_the_api_server(kube):
    fake, clock, client, actuator = kube
    # the human change lands after Lamplighter read the Deployment and before its PUT arrives
    fake.before_put = lambda _path: fake.human_set_image(NS, "checkout", "registry.example/shop/checkout:1.8.4")
    with pytest.raises(Conflict):
        execute(actuator, {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2"}, "k-000002")
    assert fake.image(NS, "checkout").endswith(":1.8.4")                     # the newer change survived


def test_a_status_update_between_read_and_write_is_retried_not_treated_as_a_conflict(kube):
    fake, clock, client, actuator = kube
    fake.before_put = lambda _path: fake.touch_status(NS, "checkout")        # only resourceVersion moved
    result = execute(actuator, {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2"}, "k-000003")
    assert result["ok"] and fake.image(NS, "checkout").endswith(":1.8.2")


def test_undo_on_kubernetes_only_puts_back_what_the_action_changed(kube):
    fake, clock, client, actuator = kube
    plan = {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2",
            "inverse": {"kind": "deploy", "service": "checkout", "release": "1.8.3"}}
    execute(actuator, plan, "inc-2:ffff:do")
    fake.human_set_image(NS, "checkout", "registry.example/shop/checkout:1.8.5")   # a hotfix after the rollback
    with pytest.raises(Conflict):
        execute(actuator, undo_action(plan), "inc-2:ffff:undo")
    assert fake.image(NS, "checkout").endswith(":1.8.5")


def test_it_never_deploys_a_release_that_did_not_run_before(kube):
    fake, clock, client, actuator = kube
    with pytest.raises(ActionError, match="refusing to invent"):
        actuator.deploy("checkout", "9.9.9", "k-000004", expect="1.8.3")
    with pytest.raises(ActionError):
        actuator.deploy("payments", "1.0", "k-000005")                       # not managed here
    assert fake.image(NS, "checkout").endswith(":1.8.3")


def test_config_revert_is_compare_and_set_and_rolls_the_pods(kube):
    fake, clock, client, actuator = kube
    fake.human_set_config(NS, "checkout-config", "payments.timeout_ms", "5")
    plan = {"kind": "revert_config", "service": "checkout", "key": "payments.timeout_ms", "from": 5, "to": 800}
    generation = fake.deployment(NS, "checkout")["metadata"]["generation"]
    result = execute(actuator, plan, "inc-3:aaaa:do")
    assert result["ok"] and fake.configmap(NS, "checkout-config")["data"] == {"payments.timeout_ms": "800", "feature.flag": "on"}
    assert fake.deployment(NS, "checkout")["metadata"]["generation"] == generation + 1   # pods restarted to read it
    fake.human_set_config(NS, "checkout-config", "payments.timeout_ms", "1200")
    with pytest.raises(Conflict):
        execute(actuator, {**plan, "from": 5}, "inc-3:bbbb:do")
    with pytest.raises(ActionError):
        actuator.set_config("checkout", "no.such.key", 1, "k-000006")
    assert fake.configmap(NS, "checkout-config")["data"]["payments.timeout_ms"] == "1200"


def test_restart_stamps_the_template_and_reports_a_rollout_that_never_finishes(kube):
    fake, clock, client, actuator = kube
    assert actuator.restart("checkout", "k-000007")["ok"]
    stamped = fake.deployment(NS, "checkout")["spec"]["template"]["metadata"]["annotations"][RESTART_ANNOTATION]
    assert stamped.endswith("Z") and fake.image(NS, "checkout").endswith(":1.8.3")
    fake.rollout_ready = False
    clock_steps = iter(range(1000))
    slow = KubernetesActuator(client, NS, lambda: CATALOG, rollout_timeout_s=3,
                              clock=lambda: 20_000.0 + next(clock_steps), sleep=lambda _s: None)
    assert slow.restart("checkout", "k-000008")["ok"] is False               # applied, but pods never became ready


def test_api_errors_are_classified(kube):
    fake, clock, client, actuator = kube
    fake.token = "expected-token"
    with pytest.raises(ActionError):
        actuator.restart("checkout", "k-000009")                             # 401: retrying will not help
    fake.close()
    with pytest.raises(TransientError):
        client.request("GET", "/apis/apps/v1/namespaces/shop/deployments/checkout")


def test_rehearsal_namespace_is_synced_to_the_release_and_config_under_test(kube):
    fake, clock, client, _ = kube
    fake.add_deployment("shop-rehearsal", "checkout", "registry.example/shop/checkout:0.0.1")
    fake.add_configmap("shop-rehearsal", "checkout-config", {"payments.timeout_ms": "1"})
    actuator = KubernetesActuator(client, NS, lambda: CATALOG, "shop-rehearsal", "http://127.0.0.1:9/",
                                  clock=clock, sleep=lambda _s: None, rollout_timeout_s=5)
    control = actuator.sandbox_create({}, {})
    assert control["url"] == "http://127.0.0.1:9" and "shop-rehearsal" in control["isolation"]
    assert fake.image("shop-rehearsal", "checkout").endswith(":1.8.3")       # the live release
    assert fake.configmap("shop-rehearsal", "checkout-config")["data"]["payments.timeout_ms"] == "800"
    with pytest.raises(TransientError):
        actuator.sandbox_create({}, {})                                      # one rehearsal at a time
    actuator.sandbox_delete(control["id"])
    fixed = actuator.sandbox_create({"checkout": "1.8.2"}, {"payments.timeout_ms": 950})
    assert fake.image("shop-rehearsal", "checkout").endswith(":1.8.2")       # the proposed fix
    assert fake.configmap("shop-rehearsal", "checkout-config")["data"]["payments.timeout_ms"] == "950"
    assert fake.image(NS, "checkout").endswith(":1.8.3")                     # production was not touched
    actuator.sandbox_delete(fixed["id"])
    with pytest.raises(ActionError, match="patch rehearsal"):
        actuator.sandbox_create({}, {}, {"logic.py": "x"})


def test_without_a_rehearsal_namespace_nothing_can_be_rehearsed(kube):
    fake, clock, client, actuator = kube
    from lamplighter import prove
    from tests.helpers import settings
    plan = {"kind": "rollback_release", "service": "checkout", "from": "1.8.3", "to": "1.8.2"}
    cases = {"failing": [{"method": "POST", "route": "/x", "req": {}}], "golden": []}
    result = prove.preflight(plan, cases, actuator, settings(__import__("pathlib").Path("/tmp")))
    assert result["passed"] is False and "could not be rehearsed" in result["note"]


# ---- the change journal -------------------------------------------------------------------
def test_journal_backfills_the_last_rollout_then_records_new_changes(kube, tmp_path):
    fake, clock, client, actuator = kube
    journal = ChangeJournal(client, NS, lambda: CATALOG, tmp_path / "journal.json", interval_s=5, clock=clock)
    first = journal.changes(0, clock.now + 1)
    assert [(c["kind"], c["from"], c["to"], c["actor"]) for c in first] == [("deploy", "1.8.2", "1.8.3", "kubectl-set")]
    assert first[0]["ts"] == 10_600.0                                        # when the new ReplicaSet was created

    clock.now += 60
    fake.human_set_config(NS, "checkout-config", "payments.timeout_ms", "5")
    clock.now += 10
    changes = journal.changes(0, clock.now + 1)
    assert [(c["kind"], c["key"], c["from"], c["to"], c["actor"]) for c in changes[1:]] == [
        ("config", "payments.timeout_ms", 800, 5, "kubectl-edit")]
    assert changes[1]["ts"] == clock.now - 10                                # the object's own write time

    clock.now += 60
    execute(actuator, {"kind": "revert_config", "service": "checkout", "key": "payments.timeout_ms", "from": 5, "to": 800},
            "inc-9:cccc:do")
    clock.now += 10
    latest = journal.changes(0, clock.now + 1)[-1]
    assert (latest["kind"], latest["from"], latest["to"], latest["actor"]) == ("config", 5, 800, "lamplighter")

    reopened = ChangeJournal(client, NS, lambda: CATALOG, tmp_path / "journal.json", interval_s=5, clock=clock)
    assert [c["id"] for c in reopened.changes(0, clock.now + 1)] == [c["id"] for c in journal.changes(0, clock.now + 1)]


def test_journal_times_a_rollback_by_the_write_not_by_the_reused_replicaset(kube, tmp_path):
    fake, clock, client, actuator = kube
    clock.now += 300
    fake.human_set_image(NS, "checkout", "registry.example/shop/checkout:1.8.2")   # back to the old template
    clock.now += 20
    journal = ChangeJournal(client, NS, lambda: CATALOG, tmp_path / "j.json", clock=clock)
    change = journal.changes(0, clock.now + 1)[0]
    assert (change["from"], change["to"]) == ("1.8.3", "1.8.2") and change["ts"] == clock.now - 20


def test_journal_survives_an_unreachable_cluster(kube, tmp_path):
    fake, clock, client, actuator = kube
    journal = ChangeJournal(client, NS, lambda: CATALOG, tmp_path / "j.json", clock=clock)
    assert len(journal.changes(0, clock.now + 1)) == 1
    fake.token = "now-required"
    clock.now += 30
    assert len(journal.changes(0, clock.now + 1)) == 1 and journal.errors == 1


# ---- both together: a diagnosis from Loki records and Kubernetes changes ---------------------------
def test_a_bad_release_is_diagnosed_and_rolled_back_through_the_real_connectors(kube, loki, tmp_path):
    fake, clock, client, actuator = kube
    journal = ChangeJournal(client, NS, lambda: CATALOG, tmp_path / "j.json", clock=clock)

    class Catalog:
        @staticmethod
        def catalog():
            return CATALOG

    onset = 10_600.2                                           # the 1.8.3 ReplicaSet was created at 10,600
    error = {"type": "KeyError", "message": "'coupon'", "upstream": None,
             "stack": [{"file": "logic.py", "line": 34, "func": "_discount_percent", "in_release": True}]}
    for i in range(450):                                       # 45 s healthy on 1.8.2
        ts = onset - 45 + i / 10
        loki.push("gateway", ts, {"kind": "request", "status": 200, "latency_ms": 20, "trace_id": f"h{i}",
                                  "method": "POST", "route": "/checkout", "req": {"n": i % 5}, "resp": {"ok": True}})
        loki.push("gateway", ts, {"kind": "call", "target": "checkout", "status": 200, "latency_ms": 18, "error": None,
                                  "trace_id": f"h{i}"})
        loki.push("checkout", ts, {"kind": "request", "status": 200, "latency_ms": 15, "trace_id": f"h{i}"}, version="1.8.2")
        loki.push("checkout", ts, {"kind": "call", "target": "payments", "status": 200, "latency_ms": 9, "error": None,
                                   "trace_id": f"h{i}"})
    for i in range(280):                                       # then every request fails on 1.8.3
        ts = onset + i / 10
        loki.push("gateway", ts, {"kind": "request", "status": 500, "latency_ms": 20, "trace_id": f"b{i}",
                                  "method": "POST", "route": "/checkout", "req": {"n": i % 5}, "resp": None,
                                  "error": {"type": "UpstreamError", "message": "checkout returned 500",
                                            "upstream": "checkout", "upstream_kind": "http_5xx"}})
        loki.push("gateway", ts, {"kind": "call", "target": "checkout", "status": 500, "latency_ms": 18,
                                  "error": "http_5xx", "trace_id": f"b{i}"})
        loki.push("checkout", ts, {"kind": "request", "status": 500, "latency_ms": 4, "trace_id": f"b{i}", "error": error},
                  version="1.8.3")
    clock.now = onset + 28
    telemetry = Composite(LokiRecords(loki.url, LOOPBACK_HOSTS, clock=clock), journal, Catalog)
    assert evaluate(telemetry, "gateway", SLO, clock.now, TIMING) is not None
    bundle = collect(telemetry, "gateway", SLO, clock.now, TIMING)
    hypothesis = accepted_hypothesis(diagnose(bundle, CATALOG, TIMING))
    assert hypothesis["cause_class"] == "bad_release" and hypothesis["component"] == "checkout"
    assert hypothesis["plan"]["from"] == "1.8.3" and hypothesis["plan"]["to"] == "1.8.2"
    assert precondition(actuator, hypothesis["plan"])[0]
    assert execute(actuator, hypothesis["plan"], "inc-7:9999:do")["ok"]
    assert fake.image(NS, "checkout") == "registry.example/shop/checkout:1.8.2"


# ---- configuration ------------------------------------------------------------------------------------
def test_settings_select_the_connectors_and_refuse_half_configured_ones(monkeypatch, tmp_path, kube, loki):
    fake = kube[0]
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(CATALOG))
    for name in list(__import__("os").environ):
        if name.startswith("LAMPLIGHTER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LAMPLIGHTER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LAMPLIGHTER_TELEMETRY", "loki")
    with pytest.raises(ConfigError, match="CATALOG_FILE"):
        Settings.from_env()
    monkeypatch.setenv("LAMPLIGHTER_CATALOG_FILE", str(catalog))
    monkeypatch.setenv("LAMPLIGHTER_LOKI_URL", loki.url)
    monkeypatch.setenv("LAMPLIGHTER_PLATFORM", "kubernetes")
    with pytest.raises(ConfigError, match="K8S_NAMESPACE"):
        Settings.from_env()
    monkeypatch.setenv("LAMPLIGHTER_K8S_NAMESPACE", NS)
    monkeypatch.setenv("LAMPLIGHTER_K8S_API_URL", fake.url)
    monkeypatch.setenv("LAMPLIGHTER_K8S_TOKEN_FILE", str(tmp_path / "token"))
    (tmp_path / "token").write_text("abc\n")
    monkeypatch.setenv("LAMPLIGHTER_K8S_REHEARSAL_NAMESPACE", "shop-rehearsal")
    with pytest.raises(ConfigError, match="together"):
        Settings.from_env()
    monkeypatch.setenv("LAMPLIGHTER_K8S_REHEARSAL_URL", "https://rehearsal.internal.example")
    with pytest.raises(ConfigError, match="ALLOWED_HOSTS"):
        Settings.from_env()                                    # replays are only sent to hosts that were allowed
    monkeypatch.setenv("LAMPLIGHTER_ALLOWED_HOSTS", "rehearsal.internal.example")
    settings = Settings.from_env()                             # no control plane token needed on Kubernetes
    assert (settings.telemetry_backend, settings.platform) == ("loki", "kubernetes")
    fake.token = "abc"
    telemetry, actuator = connect(settings)
    assert isinstance(telemetry, Composite) and isinstance(actuator, KubernetesActuator)
    assert actuator.state()["releases"] == {"checkout": "1.8.3"}             # the token file was sent
    assert telemetry.catalog()["services"]["checkout"]["has_releases"]
    telemetry._changes.stop()
