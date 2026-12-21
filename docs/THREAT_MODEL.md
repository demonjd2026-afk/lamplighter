# Threat model

An automated on-call engineer holds the keys to production. This document lists what could go wrong, what
stops it, the test that checks the control, and what is not covered.

## Assets

- The ability to change production (the control-plane token, or the Kubernetes service-account token).
- The integrity of the audit trail.
- Whatever personal or secret data appears in logs and captured traffic.

## Trust boundaries

| Input | Trusted? | Why |
|---|---|---|
| Telemetry (logs, error messages, captured requests) | No | Written by the watched systems; error text and request bodies are attacker-influenced. |
| Change feed and control-plane responses | Partly | Authenticated source, but still validated. |
| Language-model output | No | Can be wrong, and can be steered by text in the telemetry it reads. |
| Policy file, environment | Yes | Operator-controlled. |
| API callers | Only with the token or a valid HMAC signature | |

## Threats and controls

| # | Threat | Control | Test |
|---|---|---|---|
| 1 | Prompt injection through log text makes the system take an action | The model has no tools. Actions come from a fixed catalogue; parameters come from change history, never from model text. The model's one input to a decision is a nomination: the id of one change out of a list the code offers, or none. A nominated plan is built by code, limited to rollbacks and config reverts, subject to policy (`off`, `approval` by default, `auto`), and runs only if a sandbox experiment shows the failure reproduces with the change and disappears without it. Injected text can at worst make the model nominate an innocent change, which the experiment refutes, or nominate nothing, which is the same as having no model. | `test_narrative_survives_prompt_injection_in_logs`, `test_candidates_are_limited_by_code_not_by_the_model`, `test_nomination_replies_are_validated`, `test_a_wrong_nomination_is_refuted_by_the_experiment_and_nothing_is_changed`, `test_policy_never_lets_a_nomination_do_more_than_the_rules_could` |
| 2 | The model invents facts in the postmortem | Grounding filter: a sentence is kept only if every citation exists and every number it states appears in the cited evidence. The section is labelled as model-written. | `test_only_cited_and_numerically_supported_sentences_survive`; measured in [MODEL_EVALUATION.md](MODEL_EVALUATION.md) |
| 3 | A model-written patch is malicious or wrong | Off by default. Static screen (no new imports, no `eval`/`exec`/`open`/dunder access, entry points kept), then replay in an isolated sandbox: no network, a read-only filesystem that holds only the runtime and the release, an empty environment, no capabilities (bubblewrap namespaces or a container). On a host with neither, the patch is not run and the model is not asked. A passing patch is labelled "plausible" and written to a file; it is never deployed. | `test_static_screen_rejects_dangerous_patches`, `test_wrong_and_hostile_patches_are_rejected_by_replay_and_screen`, `test_a_hostile_patch_sees_nothing_and_reaches_nothing`, `test_without_isolation_model_written_code_is_refused_and_the_brief_says_why` |
| 4 | Secrets or personal data leak to the model provider or into reports | Redaction of tokens, keys, emails, phone and card-like numbers and sensitive keys before anything is sent or rendered. Only evidence summaries are sent, not raw logs. | `test_secrets_in_evidence_are_redacted_before_they_reach_the_model`, `test_incident_view_redacts_secrets` |
| 5 | A wrong diagnosis changes production | Required checks; a sandbox rehearsal before every action (control and fix replays for a rollback or revert, a fresh-instance replay for a restart); hold period; staleness precondition; postflight proof with automatic undo. | `tests/test_orchestrator.py`, `tests/test_restart_rehearsal.py`, `eval/` scenarios |
| 6 | The automation acts repeatedly or runs away | Hourly rate limit, one open incident per service, latch and cooldown, kill-switch file, `observe` and `propose` modes. Fail-closed defaults: no policy file means propose-only. | `test_policy_tiers_allow_lists_rate_limit_and_kill_switch`, `test_kill_switch_stops_a_pre_approved_action` |
| 7 | Duplicate or replayed actions after a crash or a lost response | Intent recorded before the call; idempotency key on every mutation (on Kubernetes, an annotation written with the change). | `test_lost_response_does_not_cause_a_second_action`, `test_rollback_restores_the_previous_pod_template_and_is_idempotent` |
| 7a | The automation overwrites a change a person made in the meantime, on the way in or on the undo | Every write is compare-and-set on the platform: a rollback applies only while the bad release is still running, an undo only while this incident's own change is still in place. Before an undo the state is checked as well, and a mismatch means the undo is skipped, audited and escalated. On Kubernetes the write carries the `resourceVersion` it read. | `tests/test_undo_safety.py`, `test_a_write_that_races_with_a_human_change_is_refused_by_the_api_server`, `test_undo_on_kubernetes_only_puts_back_what_the_action_changed` |
| 7b | The automation deploys something that was never released | A rollback on Kubernetes restores the pod template of an earlier ReplicaSet of the same Deployment; it cannot name an image. | `test_it_never_deploys_a_release_that_did_not_run_before` |
| 8 | Unauthenticated approval of a plan | Bearer token compared in constant time; decisions bind to the plan hash and to the AWAITING_APPROVAL state; the first decision wins. Routes with no configured secret are disabled. | `test_decision_requires_token_matching_plan_and_waiting_incident`, `test_with_no_token_configured_everything_protected_is_closed` |
| 9 | Forged or replayed alert webhooks | HMAC-SHA256 over timestamp and body, 5 minute tolerance, 16 KiB cap, service must exist in the catalogue, effect is deduplicated. The Alertmanager route uses a bearer token (Alertmanager cannot sign a body), validates the service label, and an alert can only open an incident: the diagnosis is made from Lamplighter's own evidence, not from the alert. | `test_webhook_checks_signature_freshness_and_service`, `test_alertmanager_webhook_opens_an_incident_for_a_firing_alert` |
| 10 | Server-side request forgery (replay or actions pointed at an internal address) | Every outbound URL passes an allow-list of hosts; plain HTTP only on loopback; no credentials in URLs. Replay targets come from the platform and are checked again; the Kubernetes rehearsal URL must be listed in `LAMPLIGHTER_ALLOWED_HOSTS`. A service name is validated before it is put into a Loki query. | `test_urls_outside_the_allow_list_are_refused`, `test_replay_refuses_targets_outside_the_allow_list`, `test_loki_refuses_hosts_and_selectors_it_should_not_use`, `test_settings_select_the_connectors_and_refuse_half_configured_ones` |
| 11 | Header or request injection through captured traffic | Only GET/POST/PUT/PATCH/DELETE with a plain absolute path are replayed. | `test_only_ordinary_captured_requests_are_replayed` |
| 12 | Path traversal (incident ids, release names, static files) | Strict patterns, resolved-path containment, a two-file static allow-list. | `test_incident_ids_are_validated`, `test_release_reader_cannot_leave_the_releases_root`, `test_security_headers_and_static_allow_list` |
| 13 | Cross-site scripting in the dashboard or postmortem | The dashboard inserts server data with `textContent` only; CSP `default-src 'none'; script-src 'self'; font-src 'self'`; no inline script and nothing loaded from another origin (three.js and the typeface are served from the app itself); markup in reports is escaped. | `test_security_headers_and_static_allow_list`, `test_report_neutralises_markup_from_telemetry` |
| 14 | Malformed telemetry crashes or misleads the pipeline | Type validation on every record; bad lines are skipped and counted (`lamplighter_telemetry_skipped_lines`). | `test_malformed_records_are_skipped_and_counted` |
| 15 | Tampering with the audit trail | SHA-256 hash chain; `lamplighter audit` verifies it. | `test_audit_chain_detects_tampering`, `test_audit_chain_detects_deletion` |
| 16 | Replaying non-idempotent traffic damages production | Replays run only against sandbox stacks, never the live system. | by construction (`prove.py`); `test_rehearsal_namespace_is_synced_to_the_release_and_config_under_test` |
| 17 | Secrets of the Lamplighter process reach the code it runs | Every shop process, live or sandbox, starts with an emptied environment: API keys and tokens of the parent are not inherited. An isolated sandbox also cannot see the data directory or the project. | `test_shop_processes_never_inherit_secrets_from_the_environment`, `test_a_hostile_patch_sees_nothing_and_reaches_nothing` |

## Not covered

- **Transport security and rate limiting.** The API binds to loopback and speaks plain HTTP. Put it behind a
  TLS-terminating reverse proxy with request limits before exposing it.
- **Isolation where none is available.** On a host with neither bubblewrap nor a container engine (macOS
  without Docker, most free hosting tiers) sandboxes are plain processes. Released code is still rehearsed
  there; model-written code is refused. Namespaces and containers share the host kernel, so a kernel
  exploit is out of scope: use a microVM if that matters to you.
- **Isolation of the Kubernetes rehearsal namespace.** Lamplighter syncs and uses that namespace; it does
  not create its NetworkPolicy or its dependency stubs. If the rehearsal stack can reach a real payment
  provider, a replayed checkout is a real charge. That boundary is the operator's to build.
- **The connectors against live systems.** They are tested against local stand-ins for the Loki and
  Kubernetes APIs only.
- **How well a model nominates.** The limits around a nomination are tested; the quality of a model's
  choices has been measured only on one model and six runs. A model that nominates badly costs sandbox time
  during an outage, and with `model_diagnosis = "auto"` a nomination the experiment happens to confirm runs
  without a person.
- **Semantic truth of the narrative.** The grounding filter checks citations and numbers. A sentence that
  cites real evidence and misstates what it means can pass. That is why the section is labelled and why
  nothing in it is executed.
- **Compromise of the host or the database file.** The audit chain detects edits; it does not prevent them,
  and an attacker who can rewrite the whole chain can forge it. Ship the head hash elsewhere if that matters.
- **Redaction completeness.** Pattern-based redaction misses secrets in unusual formats.
- **Poisoned telemetry aimed at the checks themselves.** An attacker who can forge both a change event and
  matching error logs could steer a diagnosis, or a model nomination, toward a rollback. The sandbox control
  replay limits this (the failure must really reproduce), and the action set is limited to reversible
  operations.
- **Single-tenant, single-token access control.** There are no roles or per-user identities.
- **Dependencies.** Runtime dependencies are FastAPI and Uvicorn; versions are bounded, not pinned by hash. The dashboard bundle contains three.js 0.170, built once and committed; it is not rebuilt or audited automatically.
