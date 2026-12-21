"""Runs INSIDE an isolated sandbox: starts a private copy of the shop and relays requests to it.

The sandbox has no network of its own (only a private loopback), so nothing can reach it over TCP and it
can reach nothing. The control plane talks to it over this process's stdin and stdout instead, one JSON
object per line:

    in : {"id": 7, "method": "POST", "route": "/checkout", "body": "<base64>"}
    out: {"id": 7, "status": 200, "body": "<base64>"}

The first line written is {"ready": true} (or {"ready": false, "error": "..."}). When stdin closes, the
services are stopped and the process exits. Standard library only.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PORTS = {"checkout": 18101, "inventory": 18102, "payments": 18103}
MAX_BODY = 256 * 1024
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_out_lock = threading.Lock()


def _emit(message: dict) -> None:
    with _out_lock:
        sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def _healthy(port: int, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with _OPENER.open(f"http://127.0.0.1:{port}/healthz", timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.05)
    return False


def _relay(message: dict) -> None:
    try:
        method, route = str(message["method"]), str(message["route"])
        body = base64.b64decode(message.get("body") or "")
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE") or not route.startswith("/") or len(body) > MAX_BODY:
            raise ValueError("bad request")
        request = urllib.request.Request(f"http://127.0.0.1:{PORTS['checkout']}{route}", data=body or None,
                                         method=method, headers={"Content-Type": "application/json"})
        try:
            with _OPENER.open(request, timeout=10) as resp:
                status, payload = resp.status, resp.read(MAX_BODY)
        except urllib.error.HTTPError as exc:
            status, payload = exc.code, exc.read(MAX_BODY)
    except Exception:  # noqa: BLE001 - whatever went wrong, the caller gets "no answer", never a hang
        status, payload = 0, b""
    _emit({"id": message.get("id"), "status": status, "body": base64.b64encode(payload).decode()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True)
    parser.add_argument("--release-dir", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--config", default="{}")
    args = parser.parse_args(argv)
    work = Path(args.work)
    (work / "config").mkdir(parents=True, exist_ok=True)
    (work / "config" / "checkout.json").write_text(json.dumps(json.loads(args.config)), encoding="utf-8")
    procs: list[subprocess.Popen] = []
    try:
        for service in ("inventory", "payments", "checkout"):
            cmd = [sys.executable, "-m", "demo.shop.service", "--name", service, "--port", str(PORTS[service]),
                   "--log-dir", str(work / "logs"), "--fault-file", str(work / "faults" / f"{service}.json")]
            if service == "checkout":
                cmd += ["--release", f"sandbox:{args.release}", "--release-dir", args.release_dir,
                        "--config-file", str(work / "config" / "checkout.json"),
                        "--inventory-url", f"http://127.0.0.1:{PORTS['inventory']}",
                        "--payments-url", f"http://127.0.0.1:{PORTS['payments']}"]
            procs.append(subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, env=dict(os.environ)))
        if not all(_healthy(port) for port in PORTS.values()):
            _emit({"ready": False, "error": "the services did not become healthy"})
            return 1
        _emit({"ready": True})
        with ThreadPoolExecutor(max_workers=8) as pool:
            for line in sys.stdin:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    pool.submit(_relay, message)
        return 0
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
