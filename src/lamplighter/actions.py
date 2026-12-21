"""The only place that changes the outside world.

Actions come from a fixed catalogue. Their parameters are taken from change
history and the service catalogue, never from model output. Every mutating call
carries an idempotency key, which makes retrying after a lost response safe.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Protocol

from .config import open_url, validate_url


class ActionError(Exception):
    """The control plane refused the request; retrying will not help."""


class Conflict(ActionError):
    """The world is not in the state the action expected (compare-and-set failed). Someone else changed
    it first, so the action was not applied."""


class TransientError(Exception):
    """The request may not have arrived or the control plane is busy; retry with the same key."""


_UNSET = object()  # "no expectation" for compare-and-set; None is a legitimate expected value


class Actuator(Protocol):
    """What Lamplighter needs from a deploy system.

    `deploy` and `set_config` are compare-and-set: when `expect` is given, the change is applied only if
    the current release (or value) still equals it, atomically on the platform's side, and `Conflict` is
    raised otherwise. A sandbox is an isolated copy of `service` and what it needs to answer requests;
    `sandbox_create` returns {"id", "url", "isolation"}.
    """

    def state(self) -> dict: ...
    def deploy(self, service: str, release: str, key: str, expect: Any = _UNSET) -> dict: ...
    def set_config(self, service: str, key_name: str, value: Any, key: str, expect: Any = _UNSET) -> dict: ...
    def restart(self, service: str, key: str) -> dict: ...
    def sandbox_create(self, releases: dict | None, config: dict | None, override_files: dict | None = None) -> dict: ...
    def sandbox_delete(self, sandbox_id: str) -> None: ...


class ControlPlaneClient:
    def __init__(self, base_url: str, token: str, allowed_hosts: frozenset[str], timeout_s: float = 30.0,
                 actor: str = "lamplighter") -> None:
        self._base = validate_url(base_url, allowed_hosts, "control plane URL")
        self._token = token
        self._timeout = timeout_s
        self._actor = actor

    def _request(self, method: str, path: str, body: dict | None = None, retries: int = 0) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        last: Exception | None = None
        for attempt in range(retries + 1):
            request = urllib.request.Request(self._base + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self._token}", "Content-Type": "application/json"})
            try:
                with open_url(request, self._timeout) as resp:
                    payload = json.loads(resp.read())
                    if not isinstance(payload, dict):
                        raise ActionError("control plane returned a non-object")
                    return payload
            except urllib.error.HTTPError as exc:
                detail = exc.read(2048).decode("utf-8", "replace")
                if exc.code >= 500:
                    last = TransientError(f"control plane {exc.code}: {detail}")
                elif exc.code == 409:
                    raise Conflict(f"control plane 409: {detail}") from None
                else:
                    raise ActionError(f"control plane {exc.code}: {detail}") from None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last = TransientError(f"control plane unreachable: {exc}")
            except json.JSONDecodeError:
                last = TransientError("control plane returned invalid JSON")
            if attempt < retries:
                time.sleep(min(2.0, 0.25 * 2 ** attempt))
        assert last is not None
        raise last

    def state(self) -> dict:
        return self._request("GET", "/state", retries=2)

    def deploy(self, service: str, release: str, key: str, expect: Any = _UNSET) -> dict:
        body = {"service": service, "release": release, "idempotency_key": key, "actor": self._actor}
        if expect is not _UNSET:
            body["expect"] = expect
        return self._request("POST", "/deploy", body, retries=2)

    def set_config(self, service: str, key_name: str, value: Any, key: str, expect: Any = _UNSET) -> dict:
        body = {"service": service, "key": key_name, "value": value, "idempotency_key": key, "actor": self._actor}
        if expect is not _UNSET:
            body["expect"] = expect
        return self._request("POST", "/config", body, retries=2)

    def restart(self, service: str, key: str) -> dict:
        return self._request("POST", "/restart", {"service": service, "idempotency_key": key,
                                                  "actor": self._actor}, retries=2)

    def sandbox_create(self, releases: dict | None, config: dict | None, override_files: dict | None = None) -> dict:
        sandbox = self._request("POST", "/sandbox", {"releases": releases or {}, "config": config or {},
                                                     "override_files": override_files or {}})
        sandbox.setdefault("url", sandbox.get("checkout_url"))
        return sandbox

    def sandbox_delete(self, sandbox_id: str) -> None:
        if not sandbox_id.isalnum():
            raise ActionError("invalid sandbox id")
        self._request("DELETE", f"/sandbox/{sandbox_id}")


def execute(actuator: Actuator, action: dict, key: str) -> dict:
    """Run one catalogue action (or an inverse). Unknown kinds are refused.

    Every state-changing action is compare-and-set on what the plan saw: a rollback only applies while the
    bad release is still the running one, and an undo only applies while our own change is still in place.
    The check and the change are one step on the platform, so a human change that lands in between is
    never overwritten."""
    kind = action.get("kind")
    if kind == "rollback_release":
        return actuator.deploy(action["service"], action["to"], key, expect=action["from"])
    if kind == "deploy":
        return actuator.deploy(action["service"], action["release"], key, expect=action.get("expect", _UNSET))
    if kind == "revert_config":
        return actuator.set_config(action["service"], action["key"], action["to"], key, expect=action["from"])
    if kind == "set_config":
        return actuator.set_config(action["service"], action["key"], action["value"], key,
                                   expect=action.get("expect", _UNSET))
    if kind == "restart":
        return actuator.restart(action["service"], key)
    raise ActionError(f"unknown action kind {kind!r}")


def precondition(actuator: Actuator, plan: dict) -> tuple[bool, str]:
    """The world must still look the way the diagnosis saw it. A plan made
    against an older state (someone already rolled back, changed the value
    again) is stale and must not run."""
    state = actuator.state()
    kind, service = plan["kind"], plan["service"]
    if kind == "rollback_release":
        current = state.get("releases", {}).get(service)
        return current == plan["from"], f"{service} is running {current}; the plan expects {plan['from']}"
    if kind == "revert_config":
        current = state.get("config", {}).get(service, {}).get(plan["key"])
        return current == plan["from"], f"{plan['key']} is {current}; the plan expects {plan['from']}"
    if kind == "restart":
        return True, "restart has no state precondition"
    return False, f"unknown action kind {kind!r}"


def undo_action(plan: dict) -> dict | None:
    """The inverse of a plan, pinned to the state our own action left behind."""
    inverse = plan.get("inverse")
    if not inverse:
        return None
    return {**inverse, "expect": plan["to"]}


def undo_precondition(actuator: Actuator, plan: dict) -> tuple[bool, str]:
    """An undo may only put back what this incident's own action changed. If the release or the value is
    no longer what the action set, someone has changed it since, and their change wins."""
    state = actuator.state()
    kind, service = plan["kind"], plan["service"]
    if kind == "rollback_release":
        current = state.get("releases", {}).get(service)
        return current == plan["to"], (f"{service} is running {current}, not the {plan['to']} this incident "
                                       f"rolled it back to")
    if kind == "revert_config":
        current = state.get("config", {}).get(service, {}).get(plan["key"])
        return current == plan["to"], (f"{plan['key']} is {current}, not the {plan['to']} this incident "
                                       f"set it back to")
    return False, f"{kind} has no undo"
