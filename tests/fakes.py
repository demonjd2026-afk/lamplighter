"""Local stand-ins for the Loki and Kubernetes HTTP APIs, used by the connector tests.

They implement the parts of each API the connectors use, with the response shapes the real APIs document:
Loki's GET /loki/api/v1/query_range (streams result, nanosecond timestamps, limit, direction=forward) and
the Kubernetes apps/v1 Deployment, ReplicaSet and v1 ConfigMap endpoints, including optimistic concurrency
(a PUT whose metadata.resourceVersion is stale is answered 409) and a small deployment controller (a new
pod template creates or reuses a ReplicaSet and bumps revisions). They are not a cluster: the connectors
have not been run against a live Kubernetes or Loki in this repository's tests.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class _Server:
    def __init__(self, handler) -> None:
        ThreadingHTTPServer.daemon_threads = True
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeLoki(_Server):
    def __init__(self) -> None:
        self.lines: list[tuple[int, dict, str]] = []       # (ts_ns, stream labels, line)
        self.queries: list[dict] = []
        self.fail = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                fake.queries.append({**params, "headers": dict(self.headers)})
                if fake.fail or parsed.path != "/loki/api/v1/query_range":
                    self.send_response(500 if fake.fail else 404)
                    self.end_headers()
                    return
                start, end, limit = int(params["start"]), int(params["end"]), int(params.get("limit", 100))
                wanted = dict(part.split("=") for part in params["query"].strip("{}").replace('"', "").split(","))
                hits = sorted((item for item in fake.lines if start <= item[0] < end
                               and all(item[1].get(k) == v for k, v in wanted.items())), key=lambda i: i[0])[:limit]
                streams: dict[str, dict] = {}
                for ts_ns, labels, line in hits:
                    entry = streams.setdefault(json.dumps(labels, sort_keys=True), {"stream": labels, "values": []})
                    entry["values"].append([str(ts_ns), line])
                body = json.dumps({"status": "success", "data": {"resultType": "streams",
                                                                 "result": list(streams.values())}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        super().__init__(Handler)

    def push(self, service: str, ts: float, record: dict | str, **labels: str) -> None:
        line = record if isinstance(record, str) else json.dumps(record)
        self.lines.append((int(ts * 1e9), {"service": service, **labels}, line))


def _stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class FakeKube(_Server):
    """Deployments, ReplicaSets and ConfigMaps in memory, with resourceVersion checks on PUT."""

    def __init__(self, clock=time.time) -> None:
        self.objects: dict[str, dict] = {}          # path -> object
        self.version = 100
        self.clock = clock
        self.requests: list[tuple[str, str]] = []
        self.before_put = None                        # hook(path): simulate someone else writing first
        self.rollout_ready = True                     # False: new pods never become available
        self.token = None
        self.lock = threading.RLock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a) -> None:
                return

            def _reply(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _status(self, code: int, reason: str, message: str) -> None:
                self._reply(code, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "message": message,
                                   "reason": reason, "code": code})

            def _handle(self, method: str) -> None:
                parsed = urlparse(self.path)
                fake.requests.append((method, parsed.path))
                if fake.token is not None and self.headers.get("Authorization") != f"Bearer {fake.token}":
                    return self._status(401, "Unauthorized", "Unauthorized")
                with fake.lock:
                    if method == "GET" and parsed.path.endswith("/replicasets"):
                        namespace = parsed.path.split("/")[5]
                        selector = dict(p.split("=") for p in parse_qs(parsed.query).get("labelSelector", [""])[0].split(",") if p)
                        items = [copy.deepcopy(o) for path, o in fake.objects.items()
                                 if path.startswith(f"/apis/apps/v1/namespaces/{namespace}/replicasets/")
                                 and all((o["metadata"].get("labels") or {}).get(k) == v for k, v in selector.items())]
                        return self._reply(200, {"kind": "ReplicaSetList", "apiVersion": "apps/v1", "items": items})
                    current = fake.objects.get(parsed.path)
                    if current is None:
                        return self._status(404, "NotFound", f"{parsed.path} not found")
                    if method == "GET":
                        return self._reply(200, copy.deepcopy(current))
                    if method == "PUT":
                        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                        if fake.before_put is not None:
                            hook, fake.before_put = fake.before_put, None
                            hook(parsed.path)
                            current = fake.objects[parsed.path]
                        if body["metadata"].get("resourceVersion") != current["metadata"]["resourceVersion"]:
                            return self._status(409, "Conflict", "the object has been modified; please apply your "
                                                                 "changes to the latest version and try again")
                        return self._reply(200, copy.deepcopy(fake._store(parsed.path, body, manager="lamplighter")))
                    return self._status(405, "MethodNotAllowed", "not supported by the fake")

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_PUT(self) -> None:  # noqa: N802
                self._handle("PUT")

        super().__init__(Handler)

    # ---- building the world ------------------------------------------------
    def _bump(self, obj: dict, manager: str) -> None:
        self.version += 1
        obj["metadata"]["resourceVersion"] = str(self.version)
        fields = [f for f in obj["metadata"].get("managedFields", []) if f.get("manager") != manager]
        fields.append({"manager": manager, "operation": "Update", "time": _stamp(self.clock())})
        obj["metadata"]["managedFields"] = fields

    def add_deployment(self, namespace: str, name: str, image: str, container: str = "app", replicas: int = 2) -> dict:
        path = f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"
        dep = {"apiVersion": "apps/v1", "kind": "Deployment",
               "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{namespace}-{name}", "generation": 1,
                            "annotations": {"deployment.kubernetes.io/revision": "0"}, "labels": {"app": name}},
               "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                        "template": {"metadata": {"labels": {"app": name}},
                                     "spec": {"containers": [{"name": container, "image": image}]}}},
               "status": {}}
        with self.lock:
            self.objects[path] = dep
            self._bump(dep, "kubectl")
            self._reconcile(dep)
        return dep

    def add_configmap(self, namespace: str, name: str, data: dict) -> dict:
        path = f"/api/v1/namespaces/{namespace}/configmaps/{name}"
        cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace},
              "data": dict(data)}
        with self.lock:
            self.objects[path] = cm
            self._bump(cm, "kubectl")
        return cm

    def deployment(self, namespace: str, name: str) -> dict:
        return self.objects[f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}"]

    def configmap(self, namespace: str, name: str) -> dict:
        return self.objects[f"/api/v1/namespaces/{namespace}/configmaps/{name}"]

    def image(self, namespace: str, name: str) -> str:
        return self.deployment(namespace, name)["spec"]["template"]["spec"]["containers"][0]["image"]

    # ---- what a person with kubectl would do ---------------------------------
    def human_set_image(self, namespace: str, name: str, image: str, manager: str = "kubectl-set") -> None:
        with self.lock:
            dep = copy.deepcopy(self.deployment(namespace, name))
            dep["spec"]["template"]["spec"]["containers"][0]["image"] = image
            self._store(f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}", dep, manager)

    def human_set_config(self, namespace: str, name: str, key: str, value: str, manager: str = "kubectl-edit") -> None:
        with self.lock:
            cm = copy.deepcopy(self.configmap(namespace, name))
            cm["data"][key] = value
            self._store(f"/api/v1/namespaces/{namespace}/configmaps/{name}", cm, manager)

    def touch_status(self, namespace: str, name: str) -> None:
        """What the deployment controller does all the time: a status write that moves resourceVersion."""
        with self.lock:
            dep = self.deployment(namespace, name)
            self.version += 1
            dep["metadata"]["resourceVersion"] = str(self.version)

    # ---- the controller ---------------------------------------------------------
    def _store(self, path: str, incoming: dict, manager: str) -> dict:
        current = self.objects[path]
        if incoming.get("kind") == "Deployment":
            changed = incoming["spec"] != current["spec"]
            incoming["status"] = current.get("status", {})
            incoming["metadata"]["generation"] = current["metadata"]["generation"] + (1 if changed else 0)
            self.objects[path] = incoming
            self._bump(incoming, manager)
            if changed:
                self._reconcile(incoming)
        else:
            self.objects[path] = incoming
            self._bump(incoming, manager)
        return self.objects[path]

    def _reconcile(self, dep: dict) -> None:
        namespace, name = dep["metadata"]["namespace"], dep["metadata"]["name"]
        template = copy.deepcopy(dep["spec"]["template"])
        digest = hashlib.sha1(json.dumps(template, sort_keys=True).encode()).hexdigest()[:10]
        path = f"/apis/apps/v1/namespaces/{namespace}/replicasets/{name}-{digest}"
        revision = str(int(dep["metadata"]["annotations"]["deployment.kubernetes.io/revision"]) + 1)
        dep["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = revision
        replica_set = self.objects.get(path)
        if replica_set is None:        # a template seen before reuses its ReplicaSet and keeps its birthday
            template.setdefault("metadata", {}).setdefault("labels", {})["pod-template-hash"] = digest
            replica_set = {"apiVersion": "apps/v1", "kind": "ReplicaSet",
                           "metadata": {"name": f"{name}-{digest}", "namespace": namespace,
                                        "labels": {**dep["spec"]["selector"]["matchLabels"], "pod-template-hash": digest},
                                        "creationTimestamp": _stamp(self.clock()), "annotations": {},
                                        "ownerReferences": [{"kind": "Deployment", "name": name,
                                                             "uid": dep["metadata"]["uid"]}]},
                           "spec": {"template": template}}
            self.objects[path] = replica_set
        replica_set["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = revision
        wanted = dep["spec"].get("replicas", 1)
        ready = wanted if self.rollout_ready else 0
        dep["status"] = {"observedGeneration": dep["metadata"]["generation"], "replicas": wanted,
                         "updatedReplicas": wanted, "availableReplicas": ready,
                         "conditions": [{"type": "Progressing", "status": "True",
                                         "reason": "NewReplicaSetAvailable" if ready else "ReplicaSetUpdated"}]}
