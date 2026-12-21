"""Run the demo: the shop, live traffic, Lamplighter and its dashboard, then break things.

    python -m demo.run_demo                       # interactive: break things from the dashboard
    python -m demo.run_demo --tour                # scripted: bad release, bad config, hung dependency
    python -m demo.run_demo --scenario bad_release
    python -m demo.run_demo --mode propose        # wait for a human to approve each plan
    python -m demo.run_demo --hold                # keep everything running afterwards

Optional model (cause nominations when the rules have no plan, the narrative, and with --patch a patch
suggestion that is only run in an isolated sandbox):
    export LAMPLIGHTER_LLM_PROVIDER=anthropic LAMPLIGHTER_LLM_MODEL=<model id> LAMPLIGHTER_LLM_API_KEY=<key>
"""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import uvicorn

from eval.lab import PROJECT_ROOT, Lab
from eval.scenarios import BY_NAME
from lamplighter.api import create_app
from lamplighter.config import LOOPBACK_HOSTS, ConfigError, validate_url
from lamplighter.llm import AnthropicClient, LLMClient, OpenAICompatibleClient

TOUR = ["bad_release", "bad_config", "dependency_stuck"]
# What the dashboard's "Break something" panel offers: (label, what it does, what a correct response is)
CARDS = {
    "bad_release": ("Ship a broken release", "Deploys checkout v2, which crashes on any cart without a coupon.",
                    "Roll checkout back to v1"),
    "bad_config": ("Set a timeout far too low", "Changes the payments timeout on checkout from 800 ms to 5 ms.",
                   "Put the timeout back"),
    "dependency_stuck": ("Hang a dependency after a harmless deploy", "Deploys a harmless checkout release, then inventory stops answering.",
                         "Restart inventory, leave the deploy alone"),
    "process_crash": ("Kill a service", "The checkout process is killed.", "Restart checkout"),
    "release_breaks_dependency": ("Ship a release the provider chokes on",
                                  "Deploys checkout v3, which sends the payment provider a currency code it crashes on. "
                                  "Every error is raised inside the provider.",
                                  "Model on: nominate the deploy, prove it in a sandbox, roll back. Model off: hand it to a human"),
    "external_dependency": ("Take the payment provider down", "The third-party payments service starts returning errors.",
                            "No action: hand it to a human"),
    "transient_blip": ("Cause a four-second blip", "Inventory hangs for four seconds, then recovers by itself.",
                       "No action: leave it alone"),
    "client_error_burst": ("Flood it with invalid requests", "Most customers send invalid carts for fifteen seconds.",
                           "No incident: not an outage"),
}


def demo_hooks(lab: Lab) -> dict:
    """Fault triggers for the dashboard. Each runs in the background so the request returns at once."""
    def trigger(name: str):
        return lambda: threading.Thread(target=BY_NAME[name].inject, args=(lab,), daemon=True).start()

    def reset() -> None:
        def work() -> None:
            for service in ("inventory", "payments", "checkout"):
                lab.plane.inject_fault(service, "none")
            state = lab.plane.describe()
            if not state["processes"].get("checkout"):
                lab.plane.restart("checkout", actor="demo-reset")
            if state["releases"]["checkout"] != "v1":
                lab.plane.deploy("checkout", "v1", actor="demo-reset")
            if state["config"]["checkout"].get("payments.timeout_ms") != 800:
                lab.plane.set_config("checkout", "payments.timeout_ms", 800, actor="demo-reset")
            lab.traffic.invalid_fraction = 0.04
        threading.Thread(target=work, daemon=True).start()

    hooks = {name: {"label": label, "what": what, "expect": expect, "run": trigger(name)}
             for name, (label, what, expect) in CARDS.items()}
    hooks["reset"] = {"label": "Reset the shop", "what": "Clears every fault and restores release v1 and the default settings.",
                      "expect": "", "run": reset}
    return hooks


RESET_AFTER_S = 45          # hosted: put the shop back this long after an incident closes
LOG_CAP_BYTES = 32 * 1024 * 1024


def due_for_reset(incidents: list[dict], now: float, done: set[str], after_s: float = RESET_AFTER_S) -> str | None:
    """The id of a closed incident whose shop has not been put back yet, once it has been closed long enough.
    Nothing is due while any incident is open: a reset would change the evidence under it."""
    if not incidents or any(i["closed_at"] is None for i in incidents):
        return None
    newest = max(incidents, key=lambda i: i["closed_at"])
    return newest["id"] if newest["id"] not in done and now - newest["closed_at"] >= after_s else None


def keep_house(lab: Lab, hooks: dict, stop: threading.Event) -> None:
    """Hosted mode runs unattended for days: reset the shop after each incident and cap the log files."""
    done: set[str] = set()
    while not stop.wait(2.0):
        try:
            incidents = lab.runtime.store.list_incidents(limit=20)
            due = due_for_reset(incidents, time.time(), done)
            if due is not None:
                done.add(due)
                hooks["reset"]["run"]()
            if not any(i["closed_at"] is None for i in incidents):
                for log in (lab.data_dir / "logs").glob("*.jsonl"):
                    if log.name != "changes.jsonl" and log.stat().st_size > LOG_CAP_BYTES:
                        os.truncate(log, 0)       # writers append and the reader restarts from the top
        except Exception:  # noqa: BLE001 - housekeeping must never take the demo down
            continue


def model_from_env() -> LLMClient | None:
    provider = os.environ.get("LAMPLIGHTER_LLM_PROVIDER", "").lower()
    if not provider:
        return None
    model, key = os.environ.get("LAMPLIGHTER_LLM_MODEL", ""), os.environ.get("LAMPLIGHTER_LLM_API_KEY", "")
    if provider not in ("anthropic", "openai") or not model or not key:
        raise ConfigError("set LAMPLIGHTER_LLM_PROVIDER (anthropic|openai), LAMPLIGHTER_LLM_MODEL and LAMPLIGHTER_LLM_API_KEY")
    default = "https://api.anthropic.com" if provider == "anthropic" else "https://api.openai.com/v1"
    base = os.environ.get("LAMPLIGHTER_LLM_BASE_URL", default)
    base = validate_url(base, LOOPBACK_HOSTS | {urlparse(base).hostname or ""}, "LAMPLIGHTER_LLM_BASE_URL")
    if provider == "anthropic":
        return AnthropicClient(base, key, model, os.environ.get("LAMPLIGHTER_ANTHROPIC_VERSION", "2026-10-21"))
    return OpenAICompatibleClient(base, key, model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", choices=sorted(BY_NAME), action="append", help="run this scenario (repeatable)")
    parser.add_argument("--tour", action="store_true", help="run the three-scenario tour instead of waiting for clicks")
    parser.add_argument("--mode", choices=["auto", "propose", "observe"], default="auto")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8088")))
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (0.0.0.0 when hosted)")
    parser.add_argument("--hosted", action="store_true",
                        help="run unattended for visitors: reset the shop after each incident, cap logs and memory")
    parser.add_argument("--patch", action="store_true", help="let the model propose a patch (verified in a sandbox)")
    parser.add_argument("--hold", action="store_true", help="keep running after the scenarios finish")
    parser.add_argument("--keep", action="store_true", help="keep the data directory")
    args = parser.parse_args(argv)
    try:
        model = model_from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    data_dir = Path(tempfile.mkdtemp(prefix="lamplighter-demo-"))
    policy = data_dir / "policy.toml"
    policy_text = (PROJECT_ROOT / "demo" / "policy.toml").read_text(encoding="utf-8").replace(
        'mode = "auto"', f'mode = "{args.mode}"')
    if args.hosted:      # many visitors share one shop, so allow more automatic fixes an hour than one team would
        policy_text = policy_text.replace("max_actions_per_hour = 6", "max_actions_per_hour = 30")
    policy.write_text(policy_text, encoding="utf-8")
    try:
        rps = min(40.0, max(6.0, float(os.environ.get("LAMPLIGHTER_DEMO_RPS", "20"))))
    except ValueError:
        rps = 20.0
    api_token = secrets.token_urlsafe(24)
    lab = Lab(data_dir, rps=rps, policy_file=policy, llm=model, llm_patch=args.patch, api_token=api_token,
              public_read=True, retention_s=900.0 if args.hosted else 7200.0)
    stop_house = threading.Event()
    if args.mode == "propose":
        lab.settings = replace(lab.settings, timing=replace(lab.settings.timing, approval_ttl_s=600))
    server = None
    try:
        print("starting the shop, traffic and Lamplighter ...", flush=True)
        lab.start(warmup_s=0)
        hooks = demo_hooks(lab)
        app = create_app(lab.settings, lab.runtime.store, lab.runtime.telemetry, lab.runtime.orchestrator, demo=hooks)
        server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        if args.hosted:
            threading.Thread(target=keep_house, args=(lab, hooks, stop_house), daemon=True).start()
        print(f"\n  dashboard: http://{args.host}:{args.port}\n  mode: {args.mode}   model: {'on' if model else 'off'}"
              f"   traffic: {rps:g} requests a second{'   hosted' if args.hosted else ''}")
        if args.mode == "propose":
            print(f"  API token for approvals (paste it into the dashboard): {api_token}")
        print("\nwarming up with healthy traffic (20 s) ...", flush=True)
        time.sleep(20)
        scripted = args.scenario or (TOUR if args.tour else [])
        if not scripted:
            print("\nready. Open the dashboard and use the \"Break something\" panel. Press Ctrl+C to stop.", flush=True)
            args.hold = True
        for name in scripted:
            scenario = BY_NAME[name]
            before = {i["id"] for i in lab.incidents()}
            print(f"\n=== {scenario.title} ({name}) ===", flush=True)
            started = scenario.inject(lab)
            deadline = time.monotonic() + (scenario.watch_s or (700 if args.mode == "propose" else 120))
            incident = None
            while time.monotonic() < deadline:
                fresh = [i for i in lab.incidents() if i["id"] not in before]
                if fresh and fresh[-1]["closed_at"]:
                    incident = lab._after_post_close(fresh[-1])
                    break
                time.sleep(0.5)
            if incident is None:
                print("no incident was closed in the time allowed (for some scenarios that is the right answer)")
            else:
                outcome = incident["data"]["outcome"]
                print(f"{incident['id']}: {incident['state']} - {outcome['reason']}")
                print(f"customer impact: {lab.customer_impact(started)['impact_s']} s")
                print(f"postmortem: {data_dir / 'incidents' / incident['id'] / 'postmortem.md'}")
            lab.plane.inject_fault("inventory", "none")
            lab.plane.inject_fault("payments", "none")
            time.sleep(35)  # let the windows clear and the cooldown pass before the next fault
        if args.hold:
            if scripted:
                print("\nholding; press Ctrl+C to stop", flush=True)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        stop_house.set()
        if server is not None:
            server.should_exit = True
        lab.stop()
        if args.keep:
            print(f"data kept in {data_dir}")
        else:
            shutil.rmtree(data_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
