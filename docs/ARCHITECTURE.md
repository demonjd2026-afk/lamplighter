# Architecture

![Architecture](architecture.png)

## The design position

Published benchmarks agree on where language-model on-call agents fail. On OpenRCA (ICLR 2025) the best
agent solved 11.34% of real failure cases; on ITBench (ICML 2025) agents resolved 13.8% of SRE scenarios. A
2026 failure analysis of 1,675 agent runs found the dominant pitfalls were hallucinated data interpretation
and incomplete exploration, in every model tier, and that prompt engineering alone did not fix them. The
automated-program-repair literature adds a second warning: a patch that passes the available tests is only
"plausible", and may still be wrong.

Newer models do better (a third-party leaderboard lists one at 34.9% on OpenRCA), which is still far from
something to hand production to unsupervised. Sources are listed at the end.

Lamplighter is built around those findings rather than against them:

1. **Facts are computed, never generated.** Every number in a diagnosis comes from code reading telemetry.
2. **A diagnosis is a set of checks, not a paragraph.** A hypothesis is accepted only when all of its
   required checks pass, and each check cites the evidence it used.
3. **Correlation is not enough to act.** Before a rollback or a config revert, the failure must reproduce in
   an isolated copy of the current state and disappear in a copy with the fix (a controlled experiment).
   Before a restart, a freshly started copy of the same release and configuration must serve the requests
   that are failing.
4. **"Done" means proven.** An action is followed by consecutive healthy windows of live traffic with no
   recurrence of the incident's error, or it is undone and a human is paged. The undo only puts back what
   the action changed: if anyone has changed the service since, their change stays.
5. **The model can point, and only point.** When the rules have no plan, the model may nominate one recent
   change as the cause. That is an index into change history. The plan is built by code from the change
   record and runs only if the experiment in point 3 proves it, under a policy that can require a human
   or switch nominations off. The model also writes a filtered narrative and an optional patch suggestion.
   It cannot create a fact, supply a parameter, or run anything outside an isolated sandbox. Everything
   works with it switched off.

## Components

| Module | Responsibility |
|---|---|
| `telemetry.py` | `TelemetrySource` interface (requests, calls, changes, catalog), the JSON-lines adapter, and `Composite`, which joins separate systems into one source. Records are validated; malformed ones are skipped and counted. |
| `connectors/loki.py` | Request and call records from Grafana Loki (`query_range`), read incrementally into a bounded window. |
| `connectors/kubernetes.py` | `KubernetesActuator` over Deployments and ConfigMaps (rollback to an earlier ReplicaSet's template, config revert, restart, rehearsal namespace), and `ChangeJournal`, the change feed built by watching those objects. |
| `detect.py` | Multi-window error-budget burn on the edge SLO. Server errors and slow requests count; client errors never do. |
| `evidence.py` | Onset search, per-service health against a baseline, call-edge health, error signatures, release split, change events, and failure-path localisation. Produces evidence items `E1..En`, each with a locator. |
| `reason.py` | Builds hypotheses (`bad_release`, `bad_config`, `service_degraded`, `process_down`, `external_dependency`, `unexplained_errors`) with required and supporting checks, and the remediation plan with its inverse. Also decides which recent changes a model may nominate, and builds the plan for a nominated one. |
| `policy.py` | TOML policy enforced in code: mode, per-action tier, service allow-lists, hourly rate limit, kill switch, and what a model nomination may lead to (`off`, `approval`, `auto`). Fail-closed. |
| `replay.py` | Cuts failing and golden cases from captured edge traffic and replays them against a sandbox. |
| `prove.py` | Preflight (control and fix replays, or the fresh-instance replay for a restart) and postflight (live windows, signature recurrence). |
| `actions.py` | The only code that changes anything: a fixed action catalogue over the `Actuator` interface, with idempotency keys, a staleness precondition, and compare-and-set on every write, undo included. |
| `orchestrator.py` | The durable state machine, single-worker lease, retries, deduplication, latch and cooldown. |
| `store.py` | SQLite (WAL): incidents, actions, approvals, and a hash-chained audit log. |
| `fixforward.py` | Culprit localisation from stack frame and release diff; optional model patch with static screen and replay in an isolated sandbox (not run at all when the platform has none). |
| `llm.py` | Provider clients (Anthropic Messages API, OpenAI-compatible), redaction, the grounding filter, and the nomination prompt with its validation. |
| `api.py`, `static/` | Authenticated API, HMAC alert webhook, Prometheus Alertmanager webhook, Prometheus metrics, dashboard with a strict CSP. |
| `demo/shop/sandbox.py` | How the demo control plane isolates a sandbox: bubblewrap namespaces, a container, or (labelled as none) a plain process. |

## The incident state machine

```
DETECTED ──> [AWAITING_APPROVAL] ──> PREFLIGHT ──> GATE ──> ACTING ──> VERIFYING ──> RESOLVED
   │                 │                   │           │         │           │
   │                 │                   │           │         │           └─> REVERTING ──> ESCALATED
   │                 │                   │           └─> SELF_RESOLVED (it stopped on its own)
   └─────────────────┴───────────────────┴─> ESCALATED (no safe, proven action)
```

- **DETECTED** collects evidence and diagnoses on every tick until one hypothesis is accepted, the alert
  clears, or the hold period has passed twice without a conclusion. If the rules end without a plan and a
  model is configured, the model is asked once whether one of the recent changes is the cause; a nominated
  plan then goes down the same road as any other.
- **PREFLIGHT** runs the sandbox replays. A plan whose failure does not reproduce, or whose fix does not
  pass, is refuted and never runs. A restart is rehearsed too: a fresh copy of the same release and
  configuration must serve the failing requests, or the restart is refused. A platform that cannot build
  a sandbox gives a failed rehearsal, not a skipped one.
- **GATE** waits out the hold period, then requires that the service is still failing in the freshest
  window, that the world still matches the plan (the release or value the plan expects is still in place),
  and that policy still allows the action.
- **ACTING** records the intent, then makes one idempotent, compare-and-set call: the platform applies the
  change only if the release or value is still the one the plan saw. A lost response or a crash is retried
  with the same key, so the change is applied at most once.
- **VERIFYING** needs consecutive healthy windows. On timeout, an action with an inverse goes to REVERTING.
- **REVERTING** undoes the action only if the service is still exactly as the action left it, and the undo
  itself is compare-and-set. If a person has deployed or changed the value in the meantime, nothing is
  undone and the incident is escalated saying so.

Every transition is one SQLite transaction that also appends to the audit chain.

## How a diagnosis is decided

Localisation walks from the edge toward the origin. At each hop: if most failures were raised locally, stop.
If most are blamed on one dependency, follow it only when that dependency is unhealthy by its own telemetry
or unreachable. If the dependency looks healthy from its own side, the fault is on the caller's side of the
call (configuration, network), and the walk stops at the caller.

Required checks per hypothesis:

| Hypothesis | Required checks |
|---|---|
| `bad_release` | the deploy precedes onset; failures originate in that service; its dominant error is new and raised by its own code; no later deploy supersedes it |
| `bad_config` | the change precedes onset; failures are on the call the setting governs while the dependency is healthy on its own side; no later change of the key |
| `service_degraded`, `process_down` | the failure path ends at the service; it is unhealthy by its own telemetry or unreachable; no recent change to it |
| `external_dependency` | the failure path ends at a service the catalogue marks external; never actionable |
| `unexplained_errors` | local errors with no change to explain them; never actionable |

Exactly one accepted hypothesis is a diagnosis. Zero or several, or an accepted hypothesis with no safe
action, is where the rules stop.

## Where the model enters the diagnosis

The rules follow error attribution, so they are wrong in a specific, common case: a change in a caller that
makes a healthy dependency fail. In the demo, checkout release v3 sends the payment provider a currency
code it crashes on. Every error is raised inside the provider, so the rules accept "the provider is
failing" and have nothing safe to do about a third party. An engineer would look at the deploy thirty
seconds earlier and at errors confined to the new release, and suspect the deploy.

That judgement is what the model is used for, with these limits:

| Limit | Where it is enforced |
|---|---|
| It is asked only when the rules have no plan, once per incident | `orchestrator._nominate` |
| It can only pick from changes the code offers: deploys and config changes by a person, on a managed service, that landed before the first failure and have not been superseded | `reason.candidates` |
| Its reply is one change id or none. Any other id is an error | `llm.nominate` |
| Its pick counts only if a reason it gives survives the grounding filter and cites that change's own evidence | `llm.nominate` |
| The plan is built by code from the change record, never from model text | `reason.nominated` |
| Only rollbacks and config reverts can follow, because only those are tested by a control-and-fix experiment | `policy.MODEL_ACTIONS` |
| Policy decides: `off`, `approval` (the default: a person approves) or `auto` | `policy.decide(source="model")` |
| The experiment decides: the failure must reproduce with the change and disappear without it | `prove.preflight` |

A wrong nomination costs one sandbox experiment and ends in the same escalation as no nomination. The
scenario `external_after_deploy` exists to show that: a harmless deploy is followed by a real provider
outage, the scripted stand-in used in the tests blames the deploy, the failure does not reproduce in the
sandbox, and nothing is changed.

What has been measured: the mechanism is tested end to end with a scripted stand-in for the model. With a
real model (`claude-haiku-5-5`, 3 live runs per scenario) it nominated the guilty deploy in 2 of 3 runs and
the experiment proved it both times, it never nominated the innocent deploy, and no wrong action was taken.
That is a small sample on one model; the numbers are in [MODEL_EVALUATION.md](MODEL_EVALUATION.md).

## Reliability properties, and the tests that hold them

| Property | Mechanism | Test |
|---|---|---|
| An action is applied at most once | intent row + idempotency key honoured by the control plane | `test_lost_response_does_not_cause_a_second_action`, `test_lamplighter_crash_mid_incident_resumes_and_acts_exactly_once` |
| A crashed worker resumes | all state in SQLite; steps are repeatable; lease expiry | `test_worker_restart_resumes_without_repeating_the_action` |
| No action on a blip | hold period + freshest-window check | `test_self_resolved_incident_is_left_alone`, scenario `transient_blip` |
| No action on a stale plan | precondition against platform state, then compare-and-set on the write itself | `test_stale_plan_is_not_executed`, `test_forward_action_does_nothing_if_the_release_changes_at_the_last_moment` |
| A fix that does not work is undone | postflight timeout triggers the inverse | `test_failed_proof_undoes_the_action_and_escalates`, `test_undo_still_happens_when_nothing_changed_since_the_action` |
| An undo never overwrites a newer human change | undo precondition (the service must be as the action left it) and compare-and-set on the undo | `test_undo_is_skipped_when_a_person_deployed_after_the_action`, `test_undo_loses_the_race_cleanly_when_the_change_lands_between_check_and_write`, `test_a_write_that_races_with_a_human_change_is_refused_by_the_api_server` |
| Every action is rehearsed, restarts included | fresh-instance replay before a restart | `tests/test_restart_rehearsal.py`, `test_a_restart_is_rehearsed_on_a_fresh_copy_before_it_happens` |
| A wrong nomination changes nothing | sandbox control replay | `test_a_nomination_the_experiment_refutes_changes_nothing`, `test_a_wrong_nomination_is_refuted_by_the_experiment_and_nothing_is_changed` |
| Model-written code never runs unisolated | isolation is detected by the platform and checked before the model is asked | `test_without_isolation_model_written_code_is_refused_and_the_brief_says_why`, `test_a_hostile_patch_sees_nothing_and_reaches_nothing` |
| No duplicate incidents | one open incident per service, latch until the alert clears, cooldown | `test_no_duplicate_incident_while_one_is_open_or_just_closed` |
| The audit log is tamper-evident | SHA-256 chain over every entry | `test_audit_chain_detects_tampering`, `test_audit_chain_detects_deletion` |

## Connecting it to a real system

Two interfaces separate Lamplighter from what it watches. The demo shop implements both; so do the
connectors in `src/lamplighter/connectors/`.

| | Demo shop | Real stack |
|---|---|---|
| Request and call records | JSON-lines files | **Grafana Loki** (`LAMPLIGHTER_TELEMETRY=loki`) |
| Change feed | the demo control plane's change log | **Kubernetes** change journal |
| Actions and rehearsal | the demo control plane (HTTP) | **Kubernetes** API (`LAMPLIGHTER_PLATFORM=kubernetes`) |
| Alerts | Lamplighter's own burn-rate detection | the same, and optionally **Prometheus Alertmanager** (`POST /v1/alerts/alertmanager`) |
| Catalogue | written by the demo | a JSON file (`LAMPLIGHTER_CATALOG_FILE`) |

**Status, stated plainly.** The connectors are tested against local stand-ins for the Loki and Kubernetes
HTTP APIs (`tests/fakes.py`, 24 tests in `tests/test_connectors.py`), including a full diagnosis from Loki
records and Kubernetes changes that ends in a rollback through the Kubernetes API. They have **not** been
run against a live cluster or a live Loki. Expect to find things a stand-in does not show: API server
admission rules, RBAC, rollout timing, log shipping delay.

### Loki

Lamplighter reasons over individual requests (which release served it, what error it raised, what the
customer sent), so its record source is the log store rather than a metrics store. Each service's stream
carries one JSON object per line: `kind` (`request` or `call`), `status`, `latency_ms`, and for requests
optionally `release`, `error` (`type`, `message`, `upstream`, `stack`), `trace_id`, `method`, `route`, and
at the edge `req` and `resp`. `ts` defaults to the Loki entry time and `release` to a stream label. The
reader keeps a bounded window in memory and asks Loki only for what is new, with a short overlap for late
lines; it pages through large results, and it keeps serving its cache if Loki is briefly unreachable.

Without `req` and `resp` at the edge there is nothing to replay, so no fix can be rehearsed and nothing is
acted on: the system degrades to diagnosis and escalation.

### Kubernetes

- **A release** is the image tag of the service's container.
- **Rollback** puts back the pod template of the newest earlier ReplicaSet that ran the target release,
  which is what `kubectl rollout undo --to-revision` does. It never builds an image name: a release that
  has not run in that Deployment before cannot be deployed from here.
- **Config revert** changes one key of the service's ConfigMap, then restarts the Deployment so pods read it.
- **Restart** stamps the pod template, as `kubectl rollout restart` does.
- **Compare-and-set**: every write is a read, a check of the expected release or value, and a PUT carrying
  the object's `resourceVersion`. The API server refuses the PUT if anything changed in between. A refusal
  caused only by a status update is retried after re-checking; one caused by a real change is a conflict,
  and nothing is written.
- **Idempotency**: the action key is written to an annotation with the change. A retry that finds its own
  key applies nothing and waits for the rollout again.
- **Change feed**: Kubernetes keeps no history of ConfigMap values and reuses ReplicaSets on rollback, so a
  journal polls the catalogue's Deployments and ConfigMaps, records each difference with the old and new
  value, times it by the object's `managedFields`, and persists it.
- **Rehearsal**: a standing copy of the stack in a separate namespace that you provide, with third-party
  dependencies stubbed and its own NetworkPolicy. A sandbox syncs it to the release and configuration under
  test and restarts it; replays go to its URL. With no rehearsal namespace nothing can be rehearsed, so
  nothing is acted on. Model patches are not supported on Kubernetes: a patch is source code and this
  connector only runs images that were already built.

Minimal configuration:

```bash
LAMPLIGHTER_TELEMETRY=loki
LAMPLIGHTER_LOKI_URL=https://loki.example.internal
LAMPLIGHTER_LOKI_SELECTOR='{namespace="shop", app="$service"}'
LAMPLIGHTER_PLATFORM=kubernetes               # in-cluster service account by default
LAMPLIGHTER_K8S_NAMESPACE=shop
LAMPLIGHTER_K8S_REHEARSAL_NAMESPACE=shop-rehearsal
LAMPLIGHTER_K8S_REHEARSAL_URL=https://gateway.shop-rehearsal.example.internal
LAMPLIGHTER_CATALOG_FILE=/etc/lamplighter/catalog.json
LAMPLIGHTER_ALLOWED_HOSTS=loki.example.internal,gateway.shop-rehearsal.example.internal
```

The service account needs `get` and `update` on the catalogue's Deployments and ConfigMaps in both
namespaces and `list` on ReplicaSets in the live one. Nothing else.

### Sandbox isolation in the demo

The demo control plane picks the strongest runner the host offers and reports which one it used in every
case file:

| Runner | What the sandbox gets |
|---|---|
| `bwrap` (Linux, bubblewrap) | Its own user, PID, mount, IPC and network namespace. No network at all. A filesystem holding only the Python runtime, the shop's code and the release, all read-only, plus a private tmpfs. An empty environment. No capabilities. |
| `container` (docker or podman) | `--network none`, read-only root, all capabilities dropped, `no-new-privileges`, non-root user, memory, CPU and PID limits. |
| `process` | A child process with an emptied environment and resource limits. This is **not** isolation and is reported as "none". |

An isolated sandbox has no network, so replays reach it over the runner's stdin and stdout through a small
loopback endpoint on the host. Model-written patches are only ever run under `bwrap` or `container`; under
`process` the patch is not attempted and the model is not asked (`SHOP_ALLOW_UNISOLATED_PATCHES=1` overrides
that for a throwaway machine). `SHOP_SANDBOX_ISOLATION` forces a runner. All three were run on Linux during
development; on macOS only `container` and `process` exist.

## Known limits

- Detection reads the edge's own request log. If no requests reach the edge at all, nothing fires; a real
  deployment needs synthetic probes.
- Localisation follows error attribution. A slowdown with no failed requests is only followed when exactly
  one dependency is unhealthy.
- One fault at a time. Overlapping faults usually produce zero or several accepted hypotheses, which is
  ESCALATED by design.
- A crash or hang shortly after a deploy or setting change to the same service is escalated rather than
  restarted, because the change cannot be ruled out as the cause. The demo's fault buttons wait until the last
  change has left that window (30 seconds in the demo timing profile) so each fault is a single-cause test.
- The rehearsal of a restart shows that a fresh instance serves the failing requests. It cannot show that
  the fault will not come back (the `restart_ineffective` scenario passes rehearsal, restarts, fails its
  proof and escalates). It also means a restart now needs captured failing requests and a sandbox.
- Undoing a failed rollback re-deploys the release that was rolled back, but only while the service is
  still as the rollback left it. That restores the state a human last chose, on the reasoning that a
  rollback which did not help was aimed at the wrong cause.
- The rules misattribute a caller-side change that makes a dependency fail (see "Where the model enters the
  diagnosis"). Without a model that case is escalated, correctly but not ideally.
- The Loki and Kubernetes connectors have only been run against local stand-ins for those APIs.
- The Kubernetes change journal sees a change when it polls (every 5 seconds). Several changes to one
  object between two polls are recorded as one.
- The worker is a single process guarded by a 30 second lease. A step that blocks longer than the lease
  (a slow model call after closing, a long preflight) could overlap with a second worker; actions stay
  safe because of the idempotency keys, but the design is single-worker, not highly available.
- The diagnosis rules cover five cause classes. Anything else is reported, not fixed.

## Sources for the design position

- OpenRCA: Xu et al., "OpenRCA: Can Large Language Models Locate the Root Cause of Software Failures?", ICLR 2025. https://iclr.cc/virtual/2025/poster/32093
- ITBench: Jha et al., "ITBench: Evaluating AI Agents across Diverse Real-World IT Automation Tasks", ICML 2025. https://arxiv.org/abs/2502.05352
- Failure analysis of LLM-based RCA agents over 1,675 runs. https://arxiv.org/abs/2602.09937
- Evidence audits and mined rules on OpenRCA: "How Far Can Root Cause Analysis Go on Real-World Telemetry Data?" https://arxiv.org/abs/2607.13548
- Test overfitting in LLM program repair: Ahmed and Ganhotra, "Is the Cure Still Worse Than the Disease?" https://arxiv.org/abs/2511.16858
- OpenRCA third-party leaderboard entry. https://llm-stats.com/benchmarks/openrca
- Multi-window, multi-burn-rate alerting: Google SRE Workbook, "Alerting on SLOs". https://sre.google/workbook/alerting-on-slos/
