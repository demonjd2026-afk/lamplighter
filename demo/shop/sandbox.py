"""Isolation for sandbox stacks.

A sandbox runs a copy of the shop to rehearse a fix. Some of what it runs is a release the operator
shipped; some of it can be a patch written by a language model. Either way it must not be able to touch
the host, so the stack runs behind one of these runners, best first:

  bwrap      Linux namespaces through bubblewrap: its own user, PID, mount, IPC and network namespace.
             No network at all, a filesystem that contains only the Python runtime, the shop's code and
             the release (all read-only) and a private scratch tmpfs, an empty environment, no
             capabilities.
  container  The same idea through a container engine (docker or podman): --network none, read-only
             root, every capability dropped, no-new-privileges, non-root user, memory, CPU and PID limits.
  process    A plain child process with an emptied environment and resource limits. This is NOT
             isolation. It exists so the demo runs anywhere, it is reported as "none", and model-written
             code is refused in this mode unless SHOP_ALLOW_UNISOLATED_PATCHES=1.

An isolated sandbox has no network, so the control plane cannot reach it over TCP. It talks to the
sandbox over the runner's stdin and stdout (see sandbox_entry.py) and offers a small loopback HTTP
endpoint on the host that forwards to that pipe; replays are sent there.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_IMAGE = "python:3.12-alpine"
MODES = ("auto", "bwrap", "container", "process")
DESCRIPTIONS = {
    "bwrap": "bubblewrap namespaces: no network, read-only filesystem, empty environment, no capabilities",
    "container": "container: no network, read-only root, all capabilities dropped, non-root, resource limits",
    "process": "none: host process with an emptied environment and resource limits",
}
MEMORY_BYTES = 512 * 1024 * 1024
START_TIMEOUT_S = 40.0
MAX_BODY = 256 * 1024


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a shop process: nothing inherited except what an interpreter needs to start.
    API keys, tokens and everything else in the parent's environment stay out of it."""
    keep = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "LD_LIBRARY_PATH")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    env.update({"PYTHONPATH": str(PROJECT_ROOT), "PYTHONDONTWRITEBYTECODE": "1"})
    env.update(extra or {})
    return env


def limit_resources() -> None:
    """preexec hook (POSIX): cap address space, file size and open files of the child and its children."""
    try:
        import resource
    except ImportError:  # not POSIX
        return
    for name, value in (("RLIMIT_AS", 4 * MEMORY_BYTES), ("RLIMIT_FSIZE", 64 * 1024 * 1024), ("RLIMIT_NOFILE", 1024),
                        ("RLIMIT_CORE", 0)):
        limit = getattr(resource, name, None)
        if limit is None:
            continue
        try:
            _soft, hard = resource.getrlimit(limit)
            wanted = value if hard == resource.RLIM_INFINITY else min(value, hard)
            resource.setrlimit(limit, (wanted, hard if name != "RLIMIT_CORE" else wanted))
        except (ValueError, OSError):
            continue


def _runs(cmd: list[str], timeout_s: float = 20.0) -> bool:
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout_s, env=clean_env()).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _system_binds() -> list[str]:
    """Read-only view of the Python runtime and the system libraries it loads; nothing else of the host."""
    args: list[str] = []
    seen: set[str] = set()
    for path in ("/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc/ld.so.cache", "/etc/alternatives",
                 sys.base_prefix, sys.prefix):
        real = os.path.realpath(path)
        if not os.path.exists(real):
            continue
        if os.path.islink(path) and not os.path.isabs(os.readlink(path)) and path.count("/") == 1:
            args += ["--symlink", os.readlink(path), path]      # /lib -> usr/lib on merged-usr systems
            continue
        if any(real == s or real.startswith(s + "/") for s in seen):
            continue
        seen.add(real)
        args += ["--ro-bind", real, real]
        if real != path and not os.path.islink(path):
            args += ["--ro-bind", real, path]
    return args


class Runner:
    """Picks an isolation mode once, then builds the command that starts a sandbox in it."""

    def __init__(self, preferred: str = "auto", image: str | None = None) -> None:
        if preferred not in MODES:
            raise ValueError(f"sandbox isolation must be one of {MODES}")
        self.image = image or os.environ.get("SHOP_SANDBOX_IMAGE", DEFAULT_IMAGE)
        self.engine: str | None = None
        self.mode = self._detect(preferred)

    def _bwrap_ok(self) -> bool:
        if sys.platform != "linux" or shutil.which("bwrap") is None:
            return False
        return _runs(self._bwrap_prefix() + [sys.executable, "-c", "import json, http.server"])

    def _container_ok(self, pull: bool) -> bool:
        """An engine that answers and has the image. The image is only pulled when the container runner
        was asked for by name; "auto" never downloads anything."""
        for engine in ("docker", "podman"):
            if shutil.which(engine) is None or not _runs([engine, "info"]):
                continue
            if _runs([engine, "image", "inspect", self.image]) or (pull and _runs([engine, "pull", "-q", self.image], 180.0)):
                self.engine = engine
                return True
        return False

    def _detect(self, preferred: str) -> str:
        if preferred == "process":
            return "process"
        if preferred in ("auto", "bwrap") and self._bwrap_ok():
            return "bwrap"
        if preferred in ("auto", "container") and self._container_ok(pull=preferred == "container"):
            return "container"
        if preferred == "auto":
            return "process"
        raise RuntimeError(f"sandbox isolation {preferred!r} was requested but is not available on this host")

    @property
    def isolated(self) -> bool:
        return self.mode != "process"

    @property
    def description(self) -> str:
        return DESCRIPTIONS[self.mode]

    def _bwrap_prefix(self) -> list[str]:
        # No --die-with-parent: that is tied to the THREAD that started the sandbox, and sandboxes are started
        # from short-lived request threads. Lifetime is tied to the pipe instead: when the control plane closes
        # it or dies, the entry point sees end of input and exits, and the PID namespace goes with it.
        return (["bwrap", "--unshare-all", "--new-session", "--clearenv",
                 "--uid", "65534", "--gid", "65534", "--cap-drop", "ALL", "--hostname", "sandbox"]
                + _system_binds() + ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/work",
                                     "--dir", "/app", "--chdir", "/work"])

    def command(self, release_dir: Path, release: str, config: dict, name: str) -> tuple[list[str], dict[str, str]]:
        """(argv, environment) that starts sandbox_entry for this release inside the isolation."""
        entry = ["-m", "demo.shop.sandbox_entry", "--release", release, "--config", json.dumps(config)]
        if self.mode == "bwrap":
            cmd = (self._bwrap_prefix()
                   + ["--ro-bind", str(PROJECT_ROOT / "demo"), "/app/demo", "--ro-bind", str(release_dir), "/release",
                      "--setenv", "PYTHONPATH", "/app", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
                      "--setenv", "PATH", "/usr/bin:/bin",
                      sys.executable] + entry + ["--release-dir", "/release", "--work", "/work"])
            return cmd, clean_env()
        if self.mode == "container":
            cmd = [self.engine or "docker", "run", "--rm", "-i", "--name", name, "--network", "none", "--read-only",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "128",
                   "--memory", str(MEMORY_BYTES), "--cpus", "1", "--user", "65534:65534",
                   "--tmpfs", "/work:rw,size=64m,mode=1777", "--tmpfs", "/tmp:rw,size=16m,mode=1777",
                   "-v", f"{PROJECT_ROOT / 'demo'}:/app/demo:ro", "-v", f"{release_dir}:/release:ro",
                   "-e", "PYTHONPATH=/app", "-e", "PYTHONDONTWRITEBYTECODE=1", "-w", "/work",
                   self.image, "python"] + entry + ["--release-dir", "/release", "--work", "/work"]
            env = clean_env()
            for name_ in ("HOME", "DOCKER_HOST", "DOCKER_CONFIG", "XDG_RUNTIME_DIR"):   # the engine's client needs these
                if name_ in os.environ:
                    env[name_] = os.environ[name_]
            return cmd, env
        raise RuntimeError("the process runner does not use an isolated command")


class IsolatedStack:
    """One sandbox behind a Runner. Same surface as the plain Stack: url(), stop_all()."""

    def __init__(self, runner: Runner, release_dir: Path, release: str, config: dict, root: Path) -> None:
        self._runner, self._release_dir, self._release, self._config, self._root = runner, release_dir, release, config, root
        self._name = f"lamplighter-sbx-{uuid.uuid4().hex[:12]}"
        self._proc: subprocess.Popen | None = None
        self._server: ThreadingHTTPServer | None = None
        self._pending: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()
        self._next_id = 0
        self._port = 0

    def start(self) -> bool:
        if self._runner.mode == "container":            # the container's user must be able to read the release
            for path in [self._release_dir, *self._release_dir.rglob("*")]:
                path.chmod(0o755 if path.is_dir() else 0o644)
            self._root.chmod(0o755)
        cmd, env = self._runner.command(self._release_dir, self._release, self._config, self._name)
        with open(self._root / "sandbox.stderr", "ab") as errors:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, env=env,
                                          cwd="/", start_new_session=True,
                                          preexec_fn=limit_resources if self._runner.mode == "bwrap" else None)
        first: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, args=(first,), daemon=True).start()
        try:
            ready = first.get(timeout=START_TIMEOUT_S)
        except queue.Empty:
            ready = {"ready": False}
        if not ready.get("ready"):
            self.stop_all()
            return False
        self._serve()
        return True

    def _read(self, first: queue.Queue) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        announced = False
        for raw in self._proc.stdout:
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if not announced:
                announced = True
                first.put(message)
                continue
            with self._lock:
                waiter = self._pending.pop(message.get("id"), None)
            if waiter is not None:
                waiter.put(message)
        if not announced:
            first.put({"ready": False})
        with self._lock:                                  # the sandbox is gone: release everyone still waiting
            for waiter in self._pending.values():
                waiter.put({"status": 0, "body": ""})
            self._pending.clear()

    def _call(self, method: str, route: str, body: bytes) -> tuple[int, bytes]:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return 0, b""
        waiter: queue.Queue = queue.Queue()
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = waiter
            try:
                proc.stdin.write((json.dumps({"id": request_id, "method": method, "route": route,
                                              "body": base64.b64encode(body).decode()}) + "\n").encode())
                proc.stdin.flush()
            except (OSError, ValueError):
                self._pending.pop(request_id, None)
                return 0, b""
        try:
            reply = waiter.get(timeout=15)
        except queue.Empty:
            with self._lock:
                self._pending.pop(request_id, None)
            return 0, b""
        try:
            return int(reply.get("status", 0)), base64.b64decode(reply.get("body") or "")
        except (ValueError, TypeError):
            return 0, b""

    def _serve(self) -> None:
        stack = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY:
                    self.send_error(413)
                    return
                status, payload = stack._call(self.command, self.path, self.rfile.read(length) if length else b"")
                if status == 0:
                    status, payload = 502, b'{"error":"sandbox did not answer"}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _forward  # noqa: N815

        ThreadingHTTPServer.daemon_threads = True
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def url(self, _service: str = "checkout") -> str:
        return f"http://127.0.0.1:{self._port}"

    def stop_all(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()                        # the entry point stops its services on end of input
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if self._runner.mode == "container":
                _runs([self._runner.engine or "docker", "kill", self._name], 10.0)
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if proc.stdout is not None:
            proc.stdout.close()
