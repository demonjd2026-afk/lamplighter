<p align="center">
  <a href="https://youtu.be/LboGV5gW9nw"><img src="docs/thumbnail.png" alt="Watch the Lamplighter demo on YouTube" width="820"></a>
</p>

<h1 align="center">Lamplighter</h1>

<p align="center"><strong>An on-call engineer that has to prove its work.</strong><br>
It watches a running system, finds the root cause of a failure, ships the fix, and proves on recorded and live
traffic that the fix worked. When it cannot prove something, it does not act: it hands a human the evidence.</p>

<p align="center">
  <a href="https://lamplighter-11c2.onrender.com"><strong>Live demo</strong></a> ·
  <a href="https://youtu.be/LboGV5gW9nw"><strong>Demo video (2:50)</strong></a> ·
  <a href="https://youtu.be/LVmSNv-wg_0"><strong>Original demo (2:26)</strong></a> ·
  <a href="https://demonjd2026-afk.github.io/lamplighter/pitch-deck.html"><strong>Pitch deck</strong></a> ·
  <a href="#quickstart"><strong>Quickstart</strong></a> ·
  <a href="docs/EVALUATION.md"><strong>Evaluation</strong></a> ·
  <a href="docs/MODEL_EVALUATION.md"><strong>Model evaluation</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> ·
  <a href="docs/THREAT_MODEL.md"><strong>Threat model</strong></a>
</p>

<p align="center">
  <a href="https://lamplighter-11c2.onrender.com"><img alt="Live demo on Render" src="https://img.shields.io/badge/live%20demo-Render-46E3B7"></a>
  <a href="https://youtu.be/LboGV5gW9nw"><img alt="Demo video on YouTube" src="https://img.shields.io/badge/demo%20video-YouTube-FF0000?logo=youtube&logoColor=white"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-blue">
  <img alt="165 tests, plus 6 end-to-end" src="https://img.shields.io/badge/tests-165%20%2B%206%20end--to--end-2f9e44">
  <a href="docs/EVALUATION.md"><img alt="Evaluation: 30 of 30 as designed, 27 of 30 ideal, 0 wrong actions" src="https://img.shields.io/badge/evaluation-30%2F30%20as%20designed%2C%200%20wrong%20actions-1f6b4a"></a>
  <a href="docs/MODEL_EVALUATION.md"><img alt="Model evaluation with DeepEval" src="https://img.shields.io/badge/model%20evaluation-DeepEval-7048e8"></a>
  <a href="LICENSE"><img alt="Licence: MIT" src="https://img.shields.io/badge/licence-MIT-f08c00"></a>
</p>

Built by [Jayanth Dolai](https://www.linkedin.com/in/jayanth-dolai-7b115213a/) for **Homingo Hack Days, Edition 01**,
Automation track, problem statement **B3: The AI on-call engineer**.

## Contents

- [Demo](#demo)
- [Changes since the final presentation](#changes-since-the-final-presentation)
- [At a glance](#at-a-glance)
- [The problem](#the-problem)
- [What it does](#what-it-does)
- [Results](#results)
- [Architecture](#architecture)
- [How it stays safe](#how-it-stays-safe)
- [Quickstart](#quickstart)
- [Run it online](#run-it-online)
- [The dashboard](#the-dashboard)
- [Tests and evaluation](#tests-and-evaluation)
- [Project layout](#project-layout)
- [AI tools, models and libraries used](#ai-tools-models-and-libraries-used)
- [Limitations](#limitations)
- [What's next](#whats-next)
- [Hackathon submission](#hackathon-submission)
- [Licence](#licence)

## Demo

**[▶ Watch on YouTube (2:50)](https://youtu.be/LboGV5gW9nw)**: a release that makes the payment provider crash is
shipped; the rules alone would blame the provider, so a model nominates the deploy as the suspect, the sandbox
proves it, and the release is rolled back and proven fixed in 35 seconds. The case file shows the root cause, the
experiment and the patch left for review. Then a killed service is restarted only after the restart is rehearsed,
and a third-party outage that cannot be fixed is handed to a human.

The video shows one real session of the demo shop, recorded on 21 December 2026 with `claude-haiku-5-5` switched
on and the sandboxes running in containers: the incidents, timings, model nomination, notes and patch on screen
are what that run produced. The dashboard was rendered frame by frame from that recording, because the machine
used for capture has no graphics card.

**[Original demo from the final presentation (2:26)](https://youtu.be/LVmSNv-wg_0)**: the project as it was presented on
20 December 2026, before the changes below. It says 24 of 24, which was the evaluation at the time.

## Changes since the final presentation

The judges' feedback after the final on 20 December 2026 listed what to improve. This is what changed, point
by point, and what is still open. The pitch deck and the case-file screenshot were updated on 21 December to
match, and on 23 December a new demo video was recorded on the current build; the original is still linked
in the [Demo](#demo) section.

| Feedback | What changed | Still open |
|---|---|---|
| Auto-undo can overwrite a newer human change | An undo now runs only if the service is still exactly as the action left it, and every write, undo included, is compare-and-set on the platform. If someone deployed in between, nothing is undone and the incident says so. | |
| "Rehearses every fix" skipped restarts | A restart is now rehearsed too: a fresh copy of the same release and configuration must serve the failing requests, or the restart is refused. | The rehearsal shows a restart can help, not that the fault will stay away. |
| The same model writes and grades its own eval | The faithfulness judge must be a different model (`LAMPLIGHTER_JUDGE_*`). Self-grading needs an explicit flag and is labelled. | Re-scored on 21 December 2026 with `claude-sonnet-5-5` judging `claude-haiku-5-5`: faithfulness 0.99. Both models are from one vendor; a judge from another vendor would be a stronger check. |
| AI-written patches run on the host with no isolation | Sandboxes run in bubblewrap namespaces or a container: no network, read-only filesystem, empty environment, no capabilities. Without either, a model patch is not run at all. | On macOS without Docker, and on the free hosting tier, there is no isolation, so patches are refused there. |
| AI only writes summaries; diagnosis is all rules | When the rules have no plan, the model may nominate one recent change as the cause. Code builds the plan and a sandbox experiment must prove it. A new scenario shows a case the rules get wrong and this path gets right. | Measured once with `claude-haiku-5-5`, 3 runs per scenario: it found the bad release in 2 of 3 runs and declined in the third; 0 wrong actions. A small sample on one model. |
| Synthetic demo shop only; no real monitoring or Kubernetes connectors | Connectors for Grafana Loki (records), Kubernetes (actions, change feed, rehearsal namespace) and Prometheus Alertmanager (alerts). | Tested against local stand-ins for those APIs. Not yet run against a live cluster. |

## At a glance

| | |
|---|---|
| **What it does** | Detects an SLO breach, diagnoses the root cause, rehearses the fix in a sandbox, applies it, and proves it on live traffic |
| **When it will not act** | No cause can be established, the fix fails rehearsal, policy does not allow it, the service changed under it, or the system has already recovered. Then it escalates with the evidence |
| **Actions it can take** | Roll back a release, revert a config value, restart a service. A fixed catalogue, under a policy enforced in code. Each is rehearsed first, and each write is compare-and-set |
| **Role of the AI model** | Optional. When the rules have no plan it may nominate one recent change as the cause; it writes the incident narrative; it can suggest a patch. It cannot create a fact, supply a parameter or run anything outside an isolated sandbox |
| **Guard on the model** | A nomination is only an id from a list the code offers, and must be proven by a sandbox experiment. Only sentences that cite real evidence with matching numbers survive. A patch is screened and replayed in an isolated sandbox, never deployed |
| **Works with** | The bundled demo shop; Grafana Loki, Kubernetes and Prometheus Alertmanager through connectors that are tested against stand-ins for those APIs, not yet against a live cluster |
| **Measured** | 10 fault scenarios x 3 runs, no model: 30 of 30 handled as designed, 27 of 30 with the ideal response, 0 wrong actions; 350 of 350 planted fabrications dropped |
| **Self-checks** | 165 fast tests, 6 end-to-end tests against real processes, a threat model with a test behind each control |
| **Stack** | Python 3.11+, FastAPI, SQLite; three.js dashboard; the demo shop and the connectors are standard-library Python |
| **Needs to run** | Python only. No account, API key or container (bubblewrap or Docker adds sandbox isolation when present) |
| **Try it** | [Live demo](https://lamplighter-11c2.onrender.com), or one command locally |

## The problem

When software breaks at 3 AM, a person still wakes up, reads logs, traces the cause and ships a fix. Most of
what they need is already in the logs, the metrics, the code and the change history.

Handing that job to a language model alone does not work: it will name a plausible cause that is wrong, and
act on it. An automated responder is only useful if it can be trusted, which means every claim it makes has to
point at evidence, every action has to be rehearsed first, and "I don't know" has to be an allowed answer.

Lamplighter is built around that constraint. Decisions are made by coded checks over collected evidence. The
model writes, and what it writes is filtered. Where the coded checks run out it may point at a suspect, and
then an experiment decides, not the model.

## What it does

For teams that run services and carry a pager. When the edge starts failing its SLO, Lamplighter:

| Step | What happens |
|---|---|
| **1. Detects** | Multi-window error-budget burn. Server errors and slow requests count; client errors never page. |
| **2. Collects evidence** | By code: onset, per-service health against a baseline, call edges, error signatures, change events, and the failure path from the edge to its origin. |
| **3. Diagnoses** | Explicit hypotheses. Each has named checks that cite evidence; one is accepted only if all its required checks pass. If that yields no plan and a model is on, the model may nominate one recent change. |
| **4. Rehearses the fix** | In an isolated sandbox: the failing requests must reproduce the failure in a copy of the current state, and be served in a copy with the fix, while healthy recorded traffic comes back identical. For a restart, a fresh copy of the same release must serve them. |
| **5. Acts** | Through a fixed catalogue (roll back a release, revert a config value, restart a service), under a policy enforced in code, with an idempotency key, and only if the service is still in the state the plan saw. |
| **6. Proves it** | On live traffic, or undoes its own change and escalates. If a person has changed the service since, their change is left alone. |
| **7. Writes the postmortem** | Including which line of which release broke and the diff that introduced it. |

A language model is optional, and everything above runs without it. With one configured it can:

- **Nominate a cause when the rules have no plan.** It picks one change from a list the code offers, or none.
  Code builds the plan from that change's record, policy decides whether a person must approve it
  (the default), and it runs only if the sandbox experiment shows the failure reproduces with the change and
  disappears without it. A wrong pick costs one experiment and changes nothing.
- **Write the narrative**, filtered so that only sentences citing real evidence with matching numbers survive.
- **Suggest a code patch**: screened, replayed in an isolated sandbox, written to a file, never deployed.

## Results

`python -m eval.run_eval --runs 3` starts a fresh copy of the demo shop for every run, injects one real
fault, and scores the response against ground truth. Full table and limits: [docs/EVALUATION.md](docs/EVALUATION.md).

| | Lamplighter, no model | Naive responder (blame the latest change, else restart) |
|---|---|---|
| Handled as designed over 30 runs (10 fault scenarios x 3) | 30/30 | |
| Ideal response | 27/30 | 15/30 |
| Wrong actions taken | 0 | not executed, decision only |
| Median time to detect (resolved incidents) | about 2 s after the first failed request | |
| Median customer-visible impact (resolved incidents) | 9.0 s | |

The three runs that were handled as designed but not ideally are one scenario, `release_breaks_dependency`:
a release sends the payment provider something it crashes on, every error is raised inside the provider,
and the rules blame the provider and hand the incident to a human. Nothing wrong is done, but the right
answer was a rollback. That is the case the model nomination exists for. With a scripted stand-in for the
model the end-to-end test rolls the release back after the experiment proves it, and in the mirror-image
scenario (`external_after_deploy`, an innocent deploy followed by a real provider outage) the experiment
refutes the nomination and nothing is changed.

With a real model (`claude-haiku-5-5`, 21 December 2026, 3 live runs per scenario):

| Scenario | Model nominated the deploy | Sandbox experiment | Correct outcome | Wrong actions |
|---|---|---|---|---|
| `release_breaks_dependency` (the deploy is guilty) | 2 of 3 | 2 passed | 2 of 3 | 0 |
| `external_after_deploy` (the deploy is innocent) | 0 of 3 | not needed | 3 of 3 | 0 |

In the run it missed, the model declined to nominate and the incident was escalated, which is what happens
with no model at all. In one innocent-deploy run its reply was unusable, which is treated the same way. Six
runs on one model is a small sample: it shows the path works with a real model and stayed safe, not how
often it will be right. Because the model never blamed the innocent deploy, the case where the experiment
refutes a real model's wrong nomination was not exercised here; that is covered only by the scripted test.

These numbers come from the demo's timing profile, where windows are scaled down to seconds, on one small
system whose scenarios were written alongside the rules. They show the system does what it is designed to
do. They are not a claim about unseen production systems; the production defaults use 5 minute and 1 hour
windows and a 2 minute hold.

The model path is measured separately, in [docs/MODEL_EVALUATION.md](docs/MODEL_EVALUATION.md). The filter
that stands between the model and the postmortem was given 419 labelled sentences built from five recorded
incidents: it dropped 350 of 350 fabrications of the kinds it is built for (changed numbers, invented or
missing citations, numbers borrowed from other evidence, malformed items) and kept 69 of 69 faithful ones.
It does not catch a false claim that has no number and cites a real evidence id (0 of 20), which is why
model prose never feeds a decision.

With `claude-haiku-5-5` writing 15 narratives over the same five incidents (21 December 2026): 15 of 15
replies were usable, 150 sentences were produced and the filter removed 4, and every narrative named the
diagnosed component. DeepEval's faithfulness metric, judged by a different model (`claude-sonnet-5-5`),
averaged 0.99 before the filter and 0.99 after, so on this model the filter removes little and the judge
sees no measurable difference. In 3 of 3 runs (24 November 2026) the model's patch for the broken release
passed the sandbox replay; such a patch is marked plausible and left for human review.

The scenario the naive responder always gets wrong is the instructive one: a dependency hangs eight seconds
after an unrelated deploy. Lamplighter rejects the deploy as a cause (the failures are not raised by that
service's code) and restarts the dependency that is unhealthy by its own telemetry.

## Architecture

![Lamplighter architecture](docs/architecture.png)

Module by module, with the state machine and the sources behind the design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## How it stays safe

- No policy file means propose-only. Unknown actions are denied. There is an hourly rate limit and a kill-switch file.
- A plan is bound to the state it was made against; if a human already changed things, it does not run. The
  same holds for the undo: it only puts back what the action changed. Both are enforced by compare-and-set
  on the platform, not only by a check beforehand.
- Every action is rehearsed in a sandbox first, restarts included.
- A model nomination can lead only to a rollback or a config revert, only after the experiment proves it,
  and by default only after a person approves.
- Model-written code runs only in an isolated sandbox, or not at all.
- Nothing happens before a hold period, and nothing happens if the service has recovered by itself.
- Every state change and action is in a SQLite store with a hash-chained audit log (`lamplighter audit`).
- Telemetry and model output are treated as untrusted input throughout.

Details, the tests behind each control, and what is not covered: [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md).

## Quickstart

Requires Python 3.11 or newer. No account, API key or container is needed.

```bash
git clone https://github.com/demonjd2026-afk/lamplighter.git
cd lamplighter
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Then run it:

```bash
python -m demo.run_demo                          # interactive: break things from the dashboard
python -m demo.run_demo --tour                   # scripted: bad release, bad config, hung dependency
python -m demo.run_demo --scenario bad_release   # one scenario (see eval/scenarios.py for all ten)
python -m demo.run_demo --mode propose           # wait for a human to approve each plan in the dashboard
```

Open the dashboard at http://127.0.0.1:8088. In interactive mode, wait about 20 seconds for healthy traffic to
build up, then use the "Break something" panel: each button injects one real fault into the demo shop and
says what a correct response is. Watch the street react, then read the incident below it. Those buttons and
their routes exist only in the demo; `lamplighter run` does not have them.

```bash
pytest                 # 165 fast tests (166 with the evals extra; 2 isolation tests skip without bwrap or Docker)
pytest --e2e           # plus 6 end-to-end tests against real processes (about 4 minutes)
python -m eval.run_eval --runs 3   # the evaluation above (about 25 minutes)
python -m eval.model_eval          # the guard benchmark: offline, no key, a few seconds
```

To switch the model on (optional):

```bash
export LAMPLIGHTER_LLM_PROVIDER=anthropic        # or: openai (any OpenAI-compatible endpoint)
export LAMPLIGHTER_LLM_MODEL=<model id from your provider>
export LAMPLIGHTER_LLM_API_KEY=<your key>
python -m demo.run_demo --scenario bad_release --patch
python -m demo.run_demo --scenario release_breaks_dependency   # the model nominates, the sandbox proves

pip install -e ".[evals]"                                 # DeepEval, only needed for --judge
export LAMPLIGHTER_JUDGE_PROVIDER=openai                  # the judge must be a different model from the writer
export LAMPLIGHTER_JUDGE_MODEL=<another model id>
export LAMPLIGHTER_JUDGE_API_KEY=<its key>
python -m eval.model_eval --runs 3 --judge --patch-runs 3 --nomination-runs 3   # rewrites docs/MODEL_EVALUATION.md
```

Sandbox isolation is picked automatically: bubblewrap on Linux if installed (`apt install bubblewrap`), else
Docker or podman if the `python:3.12-alpine` image is present, else none. With none, everything still runs
except model patches, which are refused. The case file shows which was used.

To run it as a service against a real stack, see `.env.example` and `lamplighter run`. There are connectors
for Grafana Loki, Kubernetes and Prometheus Alertmanager
([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#connecting-it-to-a-real-system)). They are tested against local
stand-ins for those APIs; the demo shop is still the only system Lamplighter has actually been run against.

## Run it online

**Live demo: https://lamplighter-11c2.onrender.com** It runs on Render's free plan, so the first visit after a quiet spell takes
about a minute to wake, then about 30 seconds for the lamps to light. It runs with the model on
(`claude-haiku-5-5`), so each incident's case file also gets the model's filtered notes a few seconds after it closes.

To host your own copy:

The demo runs as one small web service. `render.yaml` is a Render blueprint for it:

1. On [Render](https://render.com), choose **New > Blueprint** and pick this repository.
2. Accept the defaults and deploy. No keys or database are needed.
3. Open the service URL, wait for the lamps to light, and use the "Break something" panel.

Hosted mode (`python -m demo.run_demo --host 0.0.0.0 --hosted`) differs from the local demo in four ways: it puts
the shop back 45 seconds after each incident, sends 10 requests a second instead of 20, allows 30 automatic
fixes an hour instead of 6, and caps its log files and memory so it can run for days. Everyone who opens the link
shares one shop, so two visitors will see each other's incidents. On Render's free plan the service sleeps when
idle and takes about a minute to wake; on the smallest instance a fix takes about 40 seconds instead of 20.

## The dashboard

![The dashboard after a fix: every lamp lit, "Fixed and proven in 20 seconds"](docs/dashboard.jpg)

A live 3D street: every service is a lamp. Amber means healthy, red means failing, unlit means not
answering. Points of light on the wires are requests, and failed ones burn out before they arrive. The
mint drone is Lamplighter: it flies to the lamp it is fixing and stays until the fix is proven. There is a
light and a dark theme (the button in the top bar, or `?theme=light`).

The dashboard source is in `ui/` and is bundled into `src/lamplighter/static/app.bundle.js`, which is
committed, so running the project needs no Node.js. To rebuild after editing: `cd ui && npm install && npm run build`.

Below the street, every incident has a case file: trigger, root cause, decision, the checks behind the
diagnosis, the proof, an activity log, the line that broke and, when a model is on, its filtered notes.

![The case file for one incident](docs/case-file.jpg)

## Tests and evaluation

| What | Command | Result |
|---|---|---|
| Unit, security and connector tests | `pytest` | 165 pass |
| End-to-end, real processes | `pytest --e2e` | 6 pass |
| Fault scenarios with ground truth, no model | `python -m eval.run_eval --runs 3` | 30 of 30 as designed, 27 of 30 ideal, 0 wrong actions ([docs/EVALUATION.md](docs/EVALUATION.md)) |
| Guard on model output | `python -m eval.model_eval` | 350 of 350 fabrications dropped, 69 of 69 faithful sentences kept ([docs/MODEL_EVALUATION.md](docs/MODEL_EVALUATION.md)) |
| Live model, with DeepEval and an independent judge | `python -m eval.model_eval --runs 3 --judge` | 15 of 15 narratives usable, faithfulness 0.99; 3 of 3 patches plausible (24 Nov run) |
| Model nominations, live model | `python -m eval.model_eval --nomination-runs 3` | bad release found in 2 of 3 runs; innocent deploy left alone in 3 of 3; 0 wrong actions |

## Project layout

```
src/lamplighter/   the system (see docs/ARCHITECTURE.md for a module table)
src/lamplighter/connectors/   Grafana Loki and Kubernetes
demo/shop/         the watched system: three services, a control plane with isolated sandboxes, a traffic generator, four releases
demo/run_demo.py   the demo runner
render.yaml        one-click hosting of the live demo on Render
eval/              fault scenarios with ground truth, the lab, both evaluation runners, fixtures and raw results
ui/                dashboard source (three.js scene and HUD); builds the committed bundle
tests/             unit, security and end-to-end tests
docs/              architecture, threat model, evaluation, model evaluation, pitch deck
LICENSE            MIT
```

## AI tools, models and libraries used

- **Building:** Claude (Anthropic) was used as a coding assistant for design, implementation and tests, and to
  capture and edit the demo video. The voice-over is my own.
- **At run time:** no model is bundled or required. Optionally, any model reachable through the Anthropic
  Messages API or an OpenAI-compatible chat completions endpoint; the model id is supplied by the user.
  The model path was exercised with `claude-haiku-5-5`.
- **Libraries:** FastAPI and Uvicorn (API and dashboard); pytest and httpx (tests); DeepEval (optional,
  the faithfulness judge in the model evaluation); three.js (MIT), bundled
  into the dashboard with esbuild; the Oxanium, Manrope and JetBrains Mono typefaces (SIL Open Font License, texts in
  `src/lamplighter/static/fonts/LICENSES.txt`). Everything else, including the demo shop, is the Python standard library.
- **Data:** all synthetic. The demo shop generates its own traffic; no real personal data is used anywhere.
- **Design references:** OpenRCA, ITBench, a 2026 failure analysis of LLM root-cause agents, the program
  repair literature on test overfitting, and the Google SRE Workbook on SLO alerting. Links are in
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#sources-for-the-design-position).

## Limitations

- Five cause classes are handled. Anything else is diagnosed as far as the evidence goes and escalated.
- One fault at a time; overlapping faults escalate.
- Detection needs traffic at the edge; there are no synthetic probes yet.
- The Loki, Kubernetes and Alertmanager connectors are tested against local stand-ins for those APIs and have
  not been run against a live cluster.
- Model nominations were measured on one model with three runs per scenario: it found the guilty release in 2 of 3. That is a small sample.
- The faithfulness judge and the writer are different models from the same vendor.
- Sandbox isolation needs bubblewrap or a container engine. Without one, sandboxes are plain processes and
  model patches are refused. Model patches are not supported on Kubernetes.
- Without a model, a caller-side change that makes a dependency fail is blamed on the dependency and escalated.
- A passing patch is "plausible", not "correct". It is for human review.
- Single worker process; not highly available.

## What's next

- Run the connectors against a live cluster (kind or k3s with Loki), and fix what that turns up.
- Measure model nominations on more runs and more models, and score narratives with a judge from another vendor.
- OpenTelemetry traces as a record source, and Argo Rollouts as an actuator.
- Record and replay through Keploy, so dependencies are mocked from real traffic instead of run in the sandbox.
- Synthetic probes, so a total outage with no edge traffic is still detected.
- Opening plausible model patches as pull requests.
- More cause classes (resource exhaustion, bad feature flag, expired certificate), each with its own checks and scenarios.

## Hackathon submission

| | |
|---|---|
| Hackathon | Homingo Hack Days, Edition 01 (organised as part of the Homingo family, powered by SurgeLabs) |
| Track | Automation |
| Problem statement | B3: The AI on-call engineer |
| Demo video (current build, 2:50) | https://youtu.be/LboGV5gW9nw |
| Original demo (final presentation, 2:26) | https://youtu.be/LVmSNv-wg_0 |
| Pitch deck | https://demonjd2026-afk.github.io/lamplighter/pitch-deck.html ([PDF](docs/pitch-deck.pdf)) |
| Repository | https://github.com/demonjd2026-afk/lamplighter |
| Live demo | https://lamplighter-11c2.onrender.com (free plan: allow a minute to wake) |
| Data | Synthetic only. The demo shop generates its own traffic |

## Licence

MIT. See [LICENSE](LICENSE). Copyright (c) 2026 Jayanth Dolai.
