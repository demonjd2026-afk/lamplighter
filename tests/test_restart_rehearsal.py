"""Every action is rehearsed, restarts included: a fresh copy of the same release and configuration must
serve the requests that are failing, or the restart is refused."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from lamplighter import prove
from lamplighter.actions import ActionError
from tests.helpers import FakeActuator, settings

RESTART = {"kind": "restart", "service": "inventory", "inverse": None}
CASES = {"failing": [{"method": "POST", "route": "/checkout", "req": {"items": [{"sku": "SKU-1", "qty": 1}]}}],
         "golden": [{"method": "POST", "route": "/checkout", "req": {"items": [{"sku": "SKU-2", "qty": 1}]},
                     "status": 200, "resp": {"total_cents": 2950, "order_id": "x"}}]}


@pytest.fixture()
def fresh_copy():
    """A stand-in sandbox: answers every checkout with a fixed status."""
    state = {"status": 200}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            return

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = json.dumps({"total_cents": 2950, "order_id": "fresh"} if state["status"] == 200 else {"error": "x"}).encode()
            self.send_response(state["status"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    class Actuator(FakeActuator):
        def sandbox_create(self, releases, config, override_files=None):
            self.sandboxes += 1
            self.asked = (releases, config)
            return {"id": "sb", "url": f"http://127.0.0.1:{server.server_address[1]}", "isolation": "test"}

    yield state, Actuator()
    server.shutdown()
    server.server_close()


def test_restart_is_rehearsed_against_a_fresh_copy_of_the_current_state(fresh_copy, tmp_path):
    state, actuator = fresh_copy
    result = prove.preflight(RESTART, CASES, actuator, settings(tmp_path))
    assert result["applicable"] is True and result["passed"] is True and result["experiment"] == "fresh_instance"
    assert actuator.asked == ({}, {})                       # same release, same configuration: nothing changed
    assert result["fix"]["failing"] == {"total": 1, "passed": 1} and result["fix"]["golden"] == {"total": 1, "passed": 1}
    assert "fault is in the running instance" in result["note"]


def test_restart_is_refused_when_a_fresh_copy_fails_the_same_requests(fresh_copy, tmp_path):
    state, actuator = fresh_copy
    state["status"] = 500                                    # the fault is not in the running instance
    result = prove.preflight(RESTART, CASES, actuator, settings(tmp_path))
    assert result["passed"] is False and "a restart cannot be what fixes them" in result["note"]


def test_restart_without_a_captured_failing_request_cannot_be_rehearsed(fresh_copy, tmp_path):
    state, actuator = fresh_copy
    result = prove.preflight(RESTART, {"failing": [], "golden": CASES["golden"]}, actuator, settings(tmp_path))
    assert result["passed"] is False and actuator.sandboxes == 0


def test_a_platform_that_cannot_build_a_sandbox_fails_the_rehearsal_instead_of_crashing(tmp_path):
    class NoSandbox(FakeActuator):
        def sandbox_create(self, releases, config, override_files=None):
            raise ActionError("no rehearsal namespace is configured")

    for plan in (RESTART, {"kind": "rollback_release", "service": "checkout", "from": "v2", "to": "v1"}):
        result = prove.preflight(plan, CASES, NoSandbox(), settings(tmp_path))
        assert result["passed"] is False and "could not be rehearsed" in result["note"]
