"""Command line entry point: `lamplighter run | audit | show <incident-id>`."""
from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
from dataclasses import dataclass

from .actions import Actuator, ControlPlaneClient
from .config import LOOPBACK_HOSTS, ConfigError, Settings
from .llm import LLMClient, client_from
from .orchestrator import Orchestrator
from .policy import Policy, PolicyError
from .store import Store
from .telemetry import CatalogFile, Composite, JsonlTelemetry, TelemetrySource


@dataclass
class Runtime:
    settings: Settings
    store: Store
    telemetry: TelemetrySource
    orchestrator: Orchestrator


def connect(settings: Settings) -> tuple[TelemetrySource, Actuator]:
    """Wire the telemetry source and the actuator the settings ask for.

    Defaults are the JSON-lines files and the HTTP control plane the demo shop provides. With
    LAMPLIGHTER_TELEMETRY=loki the request and call records come from Loki; with
    LAMPLIGHTER_PLATFORM=kubernetes actions go to the Kubernetes API and the change feed is the
    Kubernetes change journal. The catalogue then comes from LAMPLIGHTER_CATALOG_FILE."""
    retention = max(settings.telemetry_retention_s, settings.timing.lookback_s * 2)
    files = JsonlTelemetry(settings.data_dir, retention_s=retention)
    catalog = CatalogFile(settings.catalog_file) if settings.catalog_file else files
    records: object = files
    if settings.telemetry_backend == "loki":
        from .connectors.loki import LokiRecords
        records = LokiRecords(settings.loki_url, settings.allowed_hosts | {_host(settings.loki_url)},
                              selector=settings.loki_selector, token=settings.loki_token,
                              tenant=settings.loki_tenant, release_label=settings.loki_release_label,
                              retention_s=retention)
    changes: object = files
    if settings.platform == "kubernetes":
        from .connectors.kubernetes import ChangeJournal, KubeClient, KubernetesActuator
        client = KubeClient(settings.k8s_api_url, settings.k8s_token_file, settings.k8s_ca_file,
                            settings.allowed_hosts)
        journal = ChangeJournal(client, settings.k8s_namespace, catalog.catalog,
                                settings.data_dir / "kubernetes-changes.json")
        journal.start()
        changes = journal
        actuator: Actuator = KubernetesActuator(client, settings.k8s_namespace, catalog.catalog,
                                                settings.k8s_rehearsal_namespace, settings.k8s_rehearsal_url,
                                                settings.k8s_rollout_timeout_s)
    else:
        actuator = ControlPlaneClient(settings.controlplane_url, settings.controlplane_token, settings.allowed_hosts)
    if records is files and changes is files and catalog is files:
        return files, actuator
    return Composite(records, changes, catalog), actuator


def _host(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url).hostname or ""


def build(settings: Settings, llm: LLMClient | None = None) -> Runtime:
    store = Store(settings.db_path)
    telemetry, actuator = connect(settings)
    policy = Policy.load(settings.policy_file)
    orchestrator = Orchestrator(settings, store, telemetry, actuator, policy, llm or client_from(settings))
    return Runtime(settings, store, telemetry, orchestrator)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lamplighter")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the worker and the API")
    sub.add_parser("audit", help="verify the audit chain")
    show = sub.add_parser("show", help="print an incident's postmortem")
    show.add_argument("incident_id")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings.from_env()
        if args.command == "audit":
            intact, entries, bad = Store(settings.db_path).verify_audit()
            print(f"audit chain intact over {entries} entries" if intact else f"audit chain BROKEN at entry {bad}")
            return 0 if intact else 1
        if args.command == "show":
            path = settings.data_dir / "incidents" / args.incident_id / "postmortem.md"
            if not re.fullmatch(r"inc-\d{8}-\d{6}-[0-9a-f]{6}", args.incident_id) or not path.is_file():
                print("no postmortem for that incident", file=sys.stderr)
                return 1
            print(path.read_text(encoding="utf-8"))
            return 0
        if settings.public_read and settings.bind_host not in LOOPBACK_HOSTS:
            raise ConfigError("LAMPLIGHTER_PUBLIC_READ is only allowed when bound to loopback")
        runtime = build(settings)
    except (ConfigError, PolicyError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    import uvicorn

    from .api import create_app

    stop = threading.Event()
    worker = threading.Thread(target=runtime.orchestrator.run, args=(stop,), daemon=True, name="worker")
    worker.start()
    try:
        uvicorn.run(create_app(settings, runtime.store, runtime.telemetry, runtime.orchestrator),
                    host=settings.bind_host, port=settings.bind_port, log_level="warning", access_log=False)
    finally:
        stop.set()
        worker.join(timeout=10)
    return 0


if __name__ == "__main__":
    sys.exit(main())
