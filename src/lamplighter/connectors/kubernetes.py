"""Kubernetes: the platform Lamplighter acts on, and where its change feed comes from.

Two classes, both speaking plain HTTPS to the Kubernetes API with a service-account token:

KubernetesActuator   the Actuator interface over apps/v1 Deployments and v1 ConfigMaps
  release            the image tag of the service's container ("registry/checkout:1.8.3" -> "1.8.3")
  deploy             put back the pod template of an earlier ReplicaSet that ran that release, the same
                     thing `kubectl rollout undo --to-revision` does. It never invents an image name: a
                     release that has not run in this Deployment before cannot be deployed from here.
  set_config         change one key of the service's ConfigMap, then restart the Deployment so pods read it
  restart            stamp the pod template, as `kubectl rollout restart` does
  compare-and-set    every write is a read, a check of the expected release or value, and a PUT that
                     carries the object's resourceVersion. The API server refuses the PUT if anything
                     changed in between, so a human change that lands mid-flight is never overwritten.
  idempotency        the action key is written to an annotation with the change; a retry that finds its
                     own key applies nothing and just waits for the rollout again.
  rehearsal          a standing copy of the stack in a separate "rehearsal" namespace that the operator
                     provides (same Deployments, dependencies stubbed, its own NetworkPolicy). A sandbox
                     syncs it to the release and configuration under test and restarts it. Without one,
                     nothing can be rehearsed, so nothing is acted on.

ChangeJournal        the change feed (deploys, config changes, restarts)
  Kubernetes keeps no history of ConfigMap values and reuses ReplicaSets on rollback, so the journal
  watches the Deployments and ConfigMaps of the catalogue's services, compares them with what it saw
  last, and records each difference as a change event with the old and the new value. It is persisted,
  so events survive a restart of Lamplighter. Changes made while Lamplighter was not running are seen
  as one change, timed by the object's managedFields.

The catalogue maps a service to its objects (defaults: a Deployment named like the service, its first
container, no ConfigMap):

    "checkout": {"managed": true, "has_releases": true, "has_config": true, "restart_safe": true,
                 "kubernetes": {"deployment": "checkout", "container": "app", "configmap": "checkout-config"}}
"""
from __future__ import annotations

import copy
import json
import logging
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..actions import _UNSET, ActionError, Conflict, TransientError
from ..config import LOOPBACK_HOSTS, validate_url

log = logging.getLogger("lamplighter.kubernetes")

ACTION_ANNOTATION = "lamplighter.dev/last-action"
ACTOR_ANNOTATION = "lamplighter.dev/last-actor"
RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
CONFIG_ANNOTATION = "lamplighter.dev/config-revision"
REHEARSAL_ANNOTATION = "lamplighter.dev/rehearsal"
REVISION_ANNOTATION = "deployment.kubernetes.io/revision"
ACTOR = "lamplighter"
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
INT_RE = re.compile(r"^-?(0|[1-9]\d*)$")
IN_CLUSTER = "/var/run/secrets/kubernetes.io/serviceaccount"


class _NotFound(ActionError):
    pass


class _WriteConflict(Exception):
    """HTTP 409 on a write: the object changed since it was read."""


def image_tag(image: str) -> str:
    """The release name of an image: its tag, or its digest when it is pinned by digest."""
    if "@" in image:
        return image.split("@", 1)[1]
    name = image.rsplit("/", 1)[-1]
    return name.rsplit(":", 1)[1] if ":" in name else "latest"


def parse_value(text: Any) -> Any:
    """ConfigMap values are strings. Plain integers are compared and reported as numbers."""
    return int(text) if isinstance(text, str) and INT_RE.match(text) else text


def format_value(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ActionError("a ConfigMap value must be a string or an integer")
    return str(value)


def _epoch(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class KubeClient:
    """A minimal Kubernetes API client: JSON over HTTPS, bearer token from a file, the cluster's CA."""

    def __init__(self, api_url: str, token_file: Path | None = None, ca_file: Path | None = None,
                 allowed_hosts: frozenset[str] = LOOPBACK_HOSTS, timeout_s: float = 15.0) -> None:
        host = urlparse(api_url).hostname or ""
        self._base = validate_url(api_url, allowed_hosts | {host}, "Kubernetes API URL")
        self._token_file, self._timeout = token_file, timeout_s
        handlers: list[Any] = []
        if host in LOOPBACK_HOSTS:
            handlers.append(urllib.request.ProxyHandler({}))
        if self._base.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(
                cafile=str(ca_file) if ca_file else None)))
        self._opener = urllib.request.build_opener(*handlers)

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Accept": "application/json"}
        if self._token_file is not None:
            try:   # read every time: projected service-account tokens are rotated on disk
                headers["Authorization"] = "Bearer " + Path(self._token_file).read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise TransientError(f"cannot read the service-account token: {exc.__class__.__name__}") from None
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        request = urllib.request.Request(self._base + path, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=self._timeout) as resp:
                payload = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read(1024).decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("message", detail)
            except (json.JSONDecodeError, AttributeError):
                pass
            if exc.code == 409:
                raise _WriteConflict(detail) from None
            if exc.code == 404:
                raise _NotFound(f"Kubernetes 404: {str(detail)[:200]}") from None
            if exc.code in (408, 429) or exc.code >= 500:
                raise TransientError(f"Kubernetes {exc.code}: {str(detail)[:200]}") from None
            raise ActionError(f"Kubernetes {exc.code}: {str(detail)[:200]}") from None
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise TransientError(f"Kubernetes API unreachable: {exc.__class__.__name__}") from None
        except json.JSONDecodeError:
            raise TransientError("Kubernetes API returned invalid JSON") from None
        if not isinstance(payload, dict):
            raise TransientError("Kubernetes API returned a non-object")
        return payload


class _Objects:
    """Shared lookups: which Deployment, container and ConfigMap belong to a catalogue service."""

    def __init__(self, client: KubeClient, namespace: str, catalog: Callable[[], dict]) -> None:
        if not NAME_RE.match(namespace):
            raise ActionError("invalid Kubernetes namespace")
        self.client, self.namespace, self._catalog = client, namespace, catalog

    def services(self) -> dict[str, dict]:
        """Catalogue services this platform manages, with their Kubernetes object names resolved."""
        out = {}
        for name, meta in self._catalog().get("services", {}).items():
            if not isinstance(meta, dict) or not meta.get("managed"):
                continue
            mapping = meta.get("kubernetes") if isinstance(meta.get("kubernetes"), dict) else {}
            deployment, configmap = mapping.get("deployment", name), mapping.get("configmap")
            if not NAME_RE.match(str(deployment)) or (configmap is not None and not NAME_RE.match(str(configmap))):
                continue
            out[name] = {**meta, "deployment": deployment, "container": mapping.get("container"),
                         "configmap": configmap if meta.get("has_config") else None}
        return out

    def service(self, name: str) -> dict:
        meta = self.services().get(name)
        if meta is None:
            raise ActionError(f"{name} is not a managed service in the catalogue")
        return meta

    def deployment_path(self, name: str, namespace: str | None = None) -> str:
        return f"/apis/apps/v1/namespaces/{namespace or self.namespace}/deployments/{name}"

    def configmap_path(self, name: str, namespace: str | None = None) -> str:
        return f"/api/v1/namespaces/{namespace or self.namespace}/configmaps/{name}"

    @staticmethod
    def container(template: dict, wanted: str | None) -> dict:
        containers = (template.get("spec") or {}).get("containers") or []
        for container in containers:
            if wanted is None or container.get("name") == wanted:
                return container
        raise ActionError("the Deployment has no such container")

    def release_of(self, deployment: dict, meta: dict) -> str:
        return image_tag(self.container(deployment["spec"]["template"], meta["container"]).get("image", ""))

    def replicasets(self, deployment: dict, namespace: str | None = None) -> list[dict]:
        """ReplicaSets owned by this Deployment, oldest revision first."""
        labels = ((deployment["spec"].get("selector") or {}).get("matchLabels")) or {}
        selector = urllib.parse.quote(",".join(f"{k}={v}" for k, v in sorted(labels.items())))
        listing = self.client.request("GET", f"/apis/apps/v1/namespaces/{namespace or self.namespace}/replicasets"
                                             f"?labelSelector={selector}")
        uid = deployment["metadata"].get("uid")
        owned = [rs for rs in listing.get("items") or []
                 if any(ref.get("uid") == uid for ref in rs["metadata"].get("ownerReferences") or [])]

        def revision(rs: dict) -> int:
            try:
                return int((rs["metadata"].get("annotations") or {}).get(REVISION_ANNOTATION, "0"))
            except ValueError:
                return 0

        return sorted(owned, key=revision)


class KubernetesActuator:
    def __init__(self, client: KubeClient, namespace: str, catalog: Callable[[], dict],
                 rehearsal_namespace: str = "", rehearsal_url: str = "", rollout_timeout_s: float = 300.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self._k = _Objects(client, namespace, catalog)
        if rehearsal_namespace and (not NAME_RE.match(rehearsal_namespace) or rehearsal_namespace == namespace):
            raise ActionError("the rehearsal namespace must be a valid name and differ from the live namespace")
        self._rehearsal_ns, self._rehearsal_url = rehearsal_namespace, rehearsal_url.rstrip("/")
        self._rollout_timeout, self._clock, self._sleep = rollout_timeout_s, clock, sleep
        self._sandbox_lock = threading.Lock()
        self._sandbox_id: str | None = None

    # ---- reading ------------------------------------------------------------
    def state(self) -> dict:
        releases: dict[str, str] = {}
        config: dict[str, dict] = {}
        for name, meta in self._k.services().items():
            try:
                if meta.get("has_releases"):
                    releases[name] = self._k.release_of(self._k.client.request("GET", self._k.deployment_path(
                        meta["deployment"])), meta)
                if meta["configmap"]:
                    data = self._k.client.request("GET", self._k.configmap_path(meta["configmap"])).get("data") or {}
                    config[name] = {key: parse_value(value) for key, value in data.items()}
            except _NotFound:
                continue
        rehearsal = (f"Kubernetes rehearsal namespace {self._rehearsal_ns!r}: a standing copy of the stack, synced to "
                     "the release and configuration under test; its network isolation is that namespace's "
                     "NetworkPolicy" if self._rehearsal_ns else "none: no rehearsal namespace is configured")
        return {"releases": releases, "config": config,
                "sandbox_isolation": {"mode": "kubernetes-namespace" if self._rehearsal_ns else "none",
                                      "isolated": bool(self._rehearsal_ns), "runs_patches": False,
                                      "description": rehearsal}}

    # ---- writing --------------------------------------------------------------
    def _write(self, path: str, key: str, check: Callable[[dict], None], change: Callable[[dict], None]) -> tuple[dict, bool]:
        """Read, check, change, PUT with the resourceVersion that was read. Returns (object, applied).

        A 409 means the object changed after the read. Often that is only the controller updating status,
        so read again and repeat the check: if the expectation still holds the write is retried, and if
        it no longer holds `check` raises Conflict and nothing is written."""
        for _ in range(8):
            obj = self._k.client.request("GET", path)
            annotations = obj["metadata"].setdefault("annotations", {})
            if annotations.get(ACTION_ANNOTATION) == key:
                return obj, False                      # an earlier attempt with this key already applied it
            check(obj)
            change(obj)
            annotations[ACTION_ANNOTATION], annotations[ACTOR_ANNOTATION] = key, ACTOR
            try:
                return self._k.client.request("PUT", path, obj), True
            except _WriteConflict:
                continue
        raise TransientError("the object kept changing while it was being written")

    def _rolled_out(self, name: str, namespace: str | None = None) -> bool:
        """Wait until every replica runs the current template and is available."""
        deadline = self._clock() + self._rollout_timeout
        while True:
            dep = self._k.client.request("GET", self._k.deployment_path(name, namespace))
            status, wanted = dep.get("status") or {}, dep["spec"].get("replicas", 1)
            if (status.get("observedGeneration", 0) >= dep["metadata"].get("generation", 0)
                    and status.get("updatedReplicas", 0) == wanted and status.get("replicas", 0) == wanted
                    and status.get("availableReplicas", 0) == wanted):
                return True
            stuck = any(c.get("type") == "Progressing" and c.get("reason") == "ProgressDeadlineExceeded"
                        for c in status.get("conditions") or [])
            if stuck or self._clock() >= deadline:
                return False
            self._sleep(1.0)

    def _template_for(self, deployment: dict, meta: dict, release: str) -> dict:
        """The pod template of the newest ReplicaSet of this Deployment that ran `release`."""
        for rs in reversed(self._k.replicasets(deployment)):
            template = rs["spec"]["template"]
            if image_tag(self._k.container(template, meta["container"]).get("image", "")) == release:
                template = copy.deepcopy(template)
                (template.get("metadata", {}).get("labels") or {}).pop("pod-template-hash", None)
                return template
        raise ActionError(f"no earlier revision of {meta['deployment']} ran release {release}; refusing to invent one")

    def deploy(self, service: str, release: str, key: str, expect: Any = _UNSET) -> dict:
        meta = self._k.service(service)
        if not meta.get("has_releases"):
            raise ActionError(f"{service} has no releases")
        seen: dict[str, Any] = {}

        def check(dep: dict) -> None:
            seen["from"] = self._k.release_of(dep, meta)
            if expect is not _UNSET and seen["from"] != expect:
                raise Conflict(f"{service} is running {seen['from']}, not {expect}")

        def change(dep: dict) -> None:
            dep["spec"]["template"] = self._template_for(dep, meta, release)

        self._write(self._k.deployment_path(meta["deployment"]), key, check, change)
        stamp = self._clock()
        ok = self._rolled_out(meta["deployment"])
        return {"ok": ok, "change": {"ts": stamp, "kind": "deploy", "service": service, "from": seen.get("from"),
                                     "to": release, "actor": ACTOR}}

    def set_config(self, service: str, key_name: str, value: Any, key: str, expect: Any = _UNSET) -> dict:
        meta = self._k.service(service)
        if not meta["configmap"]:
            raise ActionError(f"{service} has no ConfigMap in the catalogue")
        seen: dict[str, Any] = {}

        def check(cm: dict) -> None:
            data = cm.get("data") or {}
            if key_name not in data:
                raise ActionError(f"{key_name} is not a key of {meta['configmap']}")
            seen["from"] = parse_value(data[key_name])
            if expect is not _UNSET and seen["from"] != expect:
                raise Conflict(f"{key_name} is {seen['from']}, not {expect}")

        def change(cm: dict) -> None:
            cm["data"][key_name] = format_value(value)

        self._write(self._k.configmap_path(meta["configmap"]), key, check, change)
        stamp = self._clock()
        ok = True
        if meta.get("kubernetes", {}).get("config_reload", "restart") == "restart":
            # pods read the ConfigMap at start; roll them so the value takes effect (idempotent by the same key)
            def stamp_template(dep: dict) -> None:
                dep["spec"]["template"].setdefault("metadata", {}).setdefault("annotations", {})[CONFIG_ANNOTATION] = key

            self._write(self._k.deployment_path(meta["deployment"]), key, lambda _dep: None, stamp_template)
            ok = self._rolled_out(meta["deployment"])
        return {"ok": ok, "change": {"ts": stamp, "kind": "config", "service": service, "key": key_name,
                                     "from": seen.get("from"), "to": value, "actor": ACTOR}}

    def restart(self, service: str, key: str) -> dict:
        meta = self._k.service(service)
        if not meta.get("restart_safe"):
            raise ActionError(f"{service} is not marked restart_safe")
        when = datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def change(dep: dict) -> None:
            dep["spec"]["template"].setdefault("metadata", {}).setdefault("annotations", {})[RESTART_ANNOTATION] = when

        self._write(self._k.deployment_path(meta["deployment"]), key, lambda _dep: None, change)
        stamp = self._clock()
        ok = self._rolled_out(meta["deployment"])
        return {"ok": ok, "change": {"ts": stamp, "kind": "restart", "service": service, "actor": ACTOR}}

    # ---- rehearsal ------------------------------------------------------------
    def sandbox_create(self, releases: dict | None, config: dict | None, override_files: dict | None = None) -> dict:
        if override_files:
            raise ActionError("patch rehearsal is not supported on Kubernetes: a patch is source code and this "
                              "connector only runs images that were already built and deployed")
        if not self._rehearsal_ns or not self._rehearsal_url:
            raise ActionError("no rehearsal namespace is configured, so nothing can be rehearsed")
        if not self._sandbox_lock.acquire(blocking=False):
            raise TransientError("the rehearsal namespace is in use by another rehearsal")
        stamp = uuid.uuid4().hex[:12]
        try:
            services = self._k.services()
            for name, meta in services.items():
                live = self._k.client.request("GET", self._k.deployment_path(meta["deployment"]))
                image = None
                if meta.get("has_releases"):
                    wanted = (releases or {}).get(name) or self._k.release_of(live, meta)
                    template = (live["spec"]["template"] if self._k.release_of(live, meta) == wanted
                                else self._template_for(live, meta, wanted))
                    image = self._k.container(template, meta["container"])["image"]
                if meta["configmap"]:
                    data = dict(self._k.client.request("GET", self._k.configmap_path(meta["configmap"])).get("data") or {})
                    for key_name, value in (config or {}).items():
                        if key_name in data:
                            data[key_name] = format_value(value)
                    self._sync(self._k.configmap_path(meta["configmap"], self._rehearsal_ns),
                               lambda cm, data=data: cm.__setitem__("data", data))

                def retarget(dep: dict, image: str | None = image, meta: dict = meta) -> None:
                    template = dep["spec"]["template"]
                    if image is not None:
                        self._k.container(template, meta["container"])["image"] = image
                    template.setdefault("metadata", {}).setdefault("annotations", {})[REHEARSAL_ANNOTATION] = stamp

                self._sync(self._k.deployment_path(meta["deployment"], self._rehearsal_ns), retarget)
            if not all(self._rolled_out(meta["deployment"], self._rehearsal_ns) for meta in services.values()):
                raise ActionError("the rehearsal stack did not become ready")
        except _NotFound as exc:
            self._sandbox_lock.release()
            raise ActionError(f"the rehearsal namespace is missing an object of the live stack: {exc}") from None
        except BaseException:
            self._sandbox_lock.release()
            raise
        self._sandbox_id = stamp
        return {"id": stamp, "url": self._rehearsal_url, "isolated": True,
                "isolation": self.state()["sandbox_isolation"]["description"]}

    def _sync(self, path: str, change: Callable[[dict], None]) -> None:
        for _ in range(8):
            obj = self._k.client.request("GET", path)
            change(obj)
            try:
                self._k.client.request("PUT", path, obj)
                return
            except _WriteConflict:
                continue
        raise TransientError("the rehearsal object kept changing while it was being written")

    def sandbox_delete(self, sandbox_id: str) -> None:
        if self._sandbox_id is not None and sandbox_id == self._sandbox_id:
            self._sandbox_id = None
            self._sandbox_lock.release()


class ChangeJournal:
    """changes() of the TelemetrySource interface, built by watching Deployments and ConfigMaps."""

    MAX_EVENTS = 1000

    def __init__(self, client: KubeClient, namespace: str, catalog: Callable[[], dict], path: Path,
                 interval_s: float = 5.0, clock: Callable[[], float] = time.time) -> None:
        self._k = _Objects(client, namespace, catalog)
        self._path, self._interval, self._clock = Path(path), interval_s, clock
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"seq": 0, "seen": {}, "events": [], "observed_at": 0.0}
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("events"), list):
                self._state.update(loaded)
        except (OSError, json.JSONDecodeError):
            pass
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.errors = 0

    # The journal has to see a change when it happens, not when an incident opens, so it polls on its own.
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="k8s-change-journal")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                self._observe()
            self._stop.wait(self._interval)

    def changes(self, start: float, end: float) -> list[dict]:
        with self._lock:
            if self._clock() - self._state["observed_at"] >= self._interval:
                self._observe()
            return [dict(e) for e in self._state["events"] if start <= e["ts"] < end]

    # ---- observation -----------------------------------------------------------
    @staticmethod
    def _last_writer(obj: dict) -> tuple[float | None, str]:
        """When the object's spec or data was last written, and by which field manager."""
        latest, who = None, "unknown"
        for entry in obj["metadata"].get("managedFields") or []:
            if entry.get("subresource"):       # status updates by controllers are not changes
                continue
            stamp = _epoch(entry.get("time"))
            if stamp is not None and (latest is None or stamp > latest):
                latest, who = stamp, str(entry.get("manager", "unknown"))[:64]
        return latest, who

    def _event(self, now: float, previous_at: float, obj: dict, acted: bool, **fields: Any) -> None:
        written, manager = self._last_writer(obj)
        # trust the object's own timestamp when it falls after the previous look; otherwise use now
        ts = written if written is not None and previous_at - 1.0 <= written <= now + 1.0 else now
        self._state["seq"] += 1
        cause = (obj["metadata"].get("annotations") or {}).get("kubernetes.io/change-cause")
        self._state["events"].append({"id": f"k8s-{self._state['seq']:05d}", "ts": ts,
                                      "actor": ACTOR if acted else (str(cause)[:64] if cause else manager), **fields})

    def _observe(self) -> None:
        now, previous_at = self._clock(), self._state["observed_at"]
        seen = self._state["seen"]
        try:
            for name, meta in self._k.services().items():
                try:
                    dep = self._k.client.request("GET", self._k.deployment_path(meta["deployment"]))
                except _NotFound:
                    continue
                annotations = dep["metadata"].get("annotations") or {}
                template_annotations = (dep["spec"]["template"].get("metadata") or {}).get("annotations") or {}
                current = {"release": self._k.release_of(dep, meta) if meta.get("has_releases") else None,
                           "restarted": template_annotations.get(RESTART_ANNOTATION),
                           "action": annotations.get(ACTION_ANNOTATION)}
                before = seen.get(f"deployment/{name}")
                if before is None:
                    self._backfill(name, meta, dep, current, now)
                else:
                    acted = current["action"] != before.get("action")
                    if current["release"] != before.get("release") and current["release"] is not None:
                        self._event(now, previous_at, dep, acted, kind="deploy", service=name, key=None,
                                    **{"from": before.get("release"), "to": current["release"]})
                    elif current["restarted"] != before.get("restarted"):
                        self._event(now, previous_at, dep, acted, kind="restart", service=name, key=None,
                                    **{"from": None, "to": None})
                seen[f"deployment/{name}"] = current
                if not meta["configmap"]:
                    continue
                try:
                    cm = self._k.client.request("GET", self._k.configmap_path(meta["configmap"]))
                except _NotFound:
                    continue
                data = {key: parse_value(value) for key, value in (cm.get("data") or {}).items()}
                action = (cm["metadata"].get("annotations") or {}).get(ACTION_ANNOTATION)
                before = seen.get(f"configmap/{name}")
                if before is not None:
                    acted = action != before.get("action")
                    for key_name in sorted(set(data) | set(before["data"])):
                        if data.get(key_name) != before["data"].get(key_name):
                            self._event(now, previous_at, cm, acted, kind="config", service=name, key=key_name,
                                        **{"from": before["data"].get(key_name), "to": data.get(key_name)})
                seen[f"configmap/{name}"] = {"data": data, "action": action}
        except (ActionError, TransientError) as exc:
            self.errors += 1
            log.warning("change journal could not read the cluster: %s", exc)
            return
        self._state["observed_at"] = now
        self._state["events"] = self._state["events"][-self.MAX_EVENTS:]
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("change journal could not be saved: %s", exc.__class__.__name__)

    def _backfill(self, name: str, meta: dict, dep: dict, current: dict, now: float) -> None:
        """First sight of a Deployment: recover its most recent rollout from ReplicaSet history, so a deploy
        made shortly before Lamplighter started is still a suspect."""
        if not meta.get("has_releases"):
            return
        history = self._k.replicasets(dep)
        if len(history) < 2:
            return
        newest, previous = history[-1], history[-2]
        old = image_tag(self._k.container(previous["spec"]["template"], meta["container"]).get("image", ""))
        if old == current["release"]:
            return
        created = _epoch(newest["metadata"].get("creationTimestamp"))
        is_latest_created = created is not None and all(
            (_epoch(rs["metadata"].get("creationTimestamp")) or 0) <= created for rs in history)
        written, _ = self._last_writer(dep)
        ts = created if is_latest_created else written      # a reused ReplicaSet (a rollback) keeps its old birthday
        if ts is None or ts > now:
            return
        acted = (dep["metadata"].get("annotations") or {}).get(ACTOR_ANNOTATION) == ACTOR
        self._state["seq"] += 1
        cause = (dep["metadata"].get("annotations") or {}).get("kubernetes.io/change-cause")
        self._state["events"].append({"id": f"k8s-{self._state['seq']:05d}", "ts": ts, "kind": "deploy",
                                      "service": name, "key": None, "from": old, "to": current["release"],
                                      "actor": ACTOR if acted else (str(cause)[:64] if cause else self._last_writer(dep)[1])})
