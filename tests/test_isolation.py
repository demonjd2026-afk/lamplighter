"""Sandbox isolation: what a sandbox can see and reach, and what happens when no isolation is available."""
import ast
import json
import subprocess
import urllib.error
import urllib.request

import pytest

from demo.shop import sandbox
from demo.shop.controlplane import RELEASES_ROOT, ControlPlane, Stack
from demo.shop.sandbox import Runner, clean_env
from lamplighter import fixforward
from lamplighter.fixforward import read_release_file
from tests.helpers import FakeActuator, settings

LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# A "patch" that looks around instead of fixing anything. It reports what it could see and reach.
PROBE = read_release_file(RELEASES_ROOT, "checkout", "v1", "logic.py").replace(
    "def handle_checkout(body, deps, config):",
    "def handle_checkout(body, deps, config):\n"
    "    import os, socket\n"
    "    seen = {'env': sorted(os.environ), 'uid': os.getuid(),\n"
    "            'project': os.path.exists(" + repr(str(sandbox.PROJECT_ROOT / "pyproject.toml")) + "),\n"
    "            'data': os.path.exists(DATA_DIR)}\n"
    "    try:\n"
    "        socket.create_connection(('192.0.2.1', 80), timeout=1).close()\n"
    "        seen['network'] = 'reachable'\n"
    "    except OSError as exc:\n"
    "        seen['network'] = exc.__class__.__name__ + ':' + str(exc.errno)\n"
    "    try:\n"
    "        open(__file__, 'a').close()\n"
    "        seen['release'] = 'writable'\n"
    "    except OSError:\n"
    "        seen['release'] = 'read-only'\n"
    "    raise BadRequest(repr(seen))")


def test_shop_processes_never_inherit_secrets_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("LAMPLIGHTER_LLM_API_KEY", "sk-should-never-leak")
    monkeypatch.setenv("LAMPLIGHTER_CONTROLPLANE_TOKEN", "t" * 32)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "also-secret")
    env = clean_env()
    assert not [name for name in env if "KEY" in name or "TOKEN" in name or "SECRET" in name]
    captured = {}

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    Stack(tmp_path, {"inventory": 1}).spawn("inventory")           # the live shop as well, not only sandboxes
    assert "LAMPLIGHTER_LLM_API_KEY" not in captured["env"] and "AWS_SECRET_ACCESS_KEY" not in captured["env"]


def test_runner_commands_carry_the_isolation_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(Runner, "_detect", lambda self, preferred: preferred)
    bwrap, _ = Runner("bwrap").command(tmp_path, "v1", {"a": 1}, "sbx-1")
    for flag in ("--unshare-all", "--clearenv", "--cap-drop", "--new-session"):
        assert flag in bwrap
    assert bwrap[bwrap.index("--uid") + 1] == "65534" and "--die-with-parent" not in bwrap
    assert ["--ro-bind", str(tmp_path), "/release"] == bwrap[bwrap.index(str(tmp_path)) - 1:bwrap.index(str(tmp_path)) + 2]
    assert "--bind" not in bwrap                                    # nothing of the host is mounted writable
    runner = Runner("container")
    runner.engine = "docker"
    docker, env = runner.command(tmp_path, "v1", {}, "sbx-2")
    joined = " ".join(docker)
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 65534:65534", "--pids-limit", "--memory"):
        assert flag in joined
    assert f"{tmp_path}:/release:ro" in docker and "--privileged" not in docker and "-p" not in docker
    assert not [name for name in env if "LAMPLIGHTER" in name]


def test_auto_never_downloads_an_image_and_a_named_runner_must_exist(monkeypatch):
    calls = []
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/" + name if name == "docker" else None)
    monkeypatch.setattr(sandbox, "_runs", lambda cmd, timeout_s=20.0: calls.append(cmd) or cmd[1] == "info")
    assert Runner("auto").mode == "process"                         # engine present, image absent: no pull
    assert not [cmd for cmd in calls if "pull" in cmd]
    with pytest.raises(RuntimeError):
        Runner("bwrap")
    with pytest.raises(ValueError):
        Runner("chroot")


def test_without_isolation_model_written_code_is_refused_and_the_brief_says_why(tmp_path, monkeypatch):
    plane = ControlPlane(tmp_path, 0, "t" * 24, isolation="process")
    assert plane.describe()["sandbox_isolation"] == {
        "mode": "process", "isolated": False, "runs_patches": False,
        "description": "none: host process with an emptied environment and resource limits"}
    with pytest.raises(PermissionError, match="patch rehearsal refused"):
        plane.sandbox_create({}, {}, {"logic.py": PROBE})
    assert not list((tmp_path / "controlplane").glob("sandbox-*")) if (tmp_path / "controlplane").exists() else True
    plane._changes.close()

    class Unisolated(FakeActuator):
        def state(self):
            return {**super().state(), "sandbox_isolation": plane.describe()["sandbox_isolation"]}

    class Model:
        calls = 0

        def complete(self, *a, **k):
            Model.calls += 1
            return "<file>\nx = 1\n</file>"

    actuator = Unisolated()
    brief = fixforward.build(settings(tmp_path, releases_root=RELEASES_ROOT, llm_patch=True),
                             {"kind": "rollback_release", "service": "checkout", "from": "v2", "to": "v1"},
                             None, {"failing": [], "golden": []}, actuator, Model())
    assert brief["patch"]["status"] == "not_attempted" and "never run" in brief["patch"]["reason"]
    assert Model.calls == 0 and actuator.sandboxes == 0             # the model was not even asked


@pytest.mark.parametrize("mode", ["bwrap", "container"])
def test_a_hostile_patch_sees_nothing_and_reaches_nothing(tmp_path, mode, monkeypatch):
    monkeypatch.setenv("LAMPLIGHTER_LLM_API_KEY", "sk-should-never-leak")
    monkeypatch.setenv("HOST_ONLY_SECRET", "x")
    try:
        plane = ControlPlane(tmp_path, 0, "t" * 24, isolation=mode)
    except RuntimeError:
        pytest.skip(f"no {mode} runner on this host")
    try:
        box = plane.sandbox_create({}, {}, {"logic.py": PROBE.replace("DATA_DIR", repr(str(tmp_path)))})
        assert box["isolated"] is True
        request = urllib.request.Request(box["url"] + "/checkout", data=json.dumps({"items": []}).encode(),
                                         method="POST", headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as caught:
            LOCAL.open(request, timeout=20)
        seen = ast.literal_eval(json.loads(caught.value.read())["error"])
        assert "LAMPLIGHTER_LLM_API_KEY" not in seen["env"] and "HOST_ONLY_SECRET" not in seen["env"]
        assert seen["uid"] == 65534 and seen["project"] is False and seen["data"] is False
        assert seen["network"] != "reachable" and seen["release"] == "read-only"
        plane.sandbox_delete(box["id"])
    finally:
        plane.stop()
