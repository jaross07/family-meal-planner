"""Session 6: deploy. The auto-deploy script, its status file, and how the tracker shows it."""

from __future__ import annotations

import json
import os
import time
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.vm_backup_status import vm_backup_status

REPO = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)

needs_git = pytest.mark.skipif(shutil.which("git") is None or os.name == "nt", reason="needs git and bash")


def _status(folder: Path, kind: str, **over: object) -> None:
    doc = {"schema": 1, "kind": kind, "status": "ok", "message": "fine", "alerts": [],
           "finished_at": "2026-12-20T17:00:00Z", "stamp": "abc123"}
    doc.update(over)
    (folder / f"{kind}.json").write_text(json.dumps(doc), encoding="utf-8")


def test_deploy_status_is_optional_and_never_overdue(tmp_path: Path) -> None:
    _status(tmp_path, "backup")
    _status(tmp_path, "drill")
    out = vm_backup_status(str(tmp_path), NOW)
    assert out["deploy"] is None and out["level"] == "green"  # not set up: hidden

    _status(tmp_path, "deploy", finished_at="2026-01-01T00:00:00Z")  # months ago is fine
    out = vm_backup_status(str(tmp_path), NOW)
    assert out["deploy"]["level"] == "green" and out["deploy"]["stamp"] == "abc123"

    _status(tmp_path, "deploy", status="failed", message="docker compose up failed")
    out = vm_backup_status(str(tmp_path), NOW)
    assert out["deploy"]["level"] == "red" and out["level"] == "red"


def test_status_writer_accepts_deploy(tmp_path: Path) -> None:
    env = {**os.environ, "FMP_STAMP": "0123456789ab"}
    subprocess.run(["python3", str(REPO / "scripts/write_backup_status.py"), str(tmp_path), "deploy", "ok", "Deployed"],
                   check=True, env=env)
    doc = json.loads((tmp_path / "deploy.json").read_text())
    assert doc["kind"] == "deploy" and doc["stamp"] == "0123456789ab" and doc["last_success_at"]
    assert vm_backup_status(str(tmp_path), NOW)["deploy"]["level"] == "green"


# -- scripts/auto-deploy.sh against a local "GitHub" and a fake docker ---------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def deploy_env(tmp_path: Path):
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    vm = tmp_path / "vm"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "scripts").mkdir()
    for name in ("auto-deploy.sh", "write_backup_status.py"):
        shutil.copy(REPO / "scripts" / name, seed / "scripts" / name)
    (seed / "README").write_text("v1\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "first")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-q", "origin", "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(vm)], check=True)

    calls = tmp_path / "docker-calls"
    # Fake docker: records its arguments; fails when DOCKER_FAIL exists.
    (bin_dir / "docker").write_text(
        f'#!/bin/sh\necho "$@" >> "{calls}"\n[ -e "{tmp_path}/DOCKER_FAIL" ] && exit 1\nexit 0\n')
    (bin_dir / "systemctl").write_text("#!/bin/sh\nexit 0\n")  # no backup running
    for f in bin_dir.iterdir():
        f.chmod(0o755)

    state = tmp_path / "state"
    status = tmp_path / "status"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "AUTO_DEPLOY_STATE_DIR": str(state),
           "STATUS_DIR": str(status), "AUTO_DEPLOY_QUIET_FROM": "0", "AUTO_DEPLOY_QUIET_UNTIL": "0",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(vm / "scripts/auto-deploy.sh"), *args], cwd=tmp_path, env=env,
                              capture_output=True, text=True)

    def push(text: str) -> str:
        (seed / "README").write_text(text)
        _git(seed, "commit", "-q", "-am", text.strip())
        _git(seed, "push", "-q", "origin", "main")
        return _git(seed, "rev-parse", "HEAD")

    def builds() -> int:
        return calls.read_text().count("up -d --build") if calls.exists() else 0

    def deploy_json() -> dict:
        return json.loads((status / "deploy.json").read_text())

    return {"run": run, "push": push, "builds": builds, "vm": vm, "tmp": tmp_path, "deploy_json": deploy_json,
            "state": state}


@needs_git
def test_auto_deploy_builds_once_per_change(deploy_env) -> None:
    d = deploy_env
    r = d["run"]()
    assert r.returncode == 0, r.stderr
    assert d["builds"]() == 1 and d["deploy_json"]()["status"] == "ok"  # first run deploys what's there

    assert d["run"]().returncode == 0 and d["builds"]() == 1  # nothing new: no build

    new = d["push"]("v2\n")
    r = d["run"]()
    assert r.returncode == 0, r.stderr
    assert d["builds"]() == 2
    assert _git(d["vm"], "rev-parse", "HEAD") == new
    assert d["deploy_json"]()["stamp"] == new[:12] and "v2" in d["deploy_json"]()["message"]


@needs_git
def test_auto_deploy_failed_build_is_reported_and_not_retried(deploy_env) -> None:
    d = deploy_env
    assert d["run"]().returncode == 0
    d["push"]("v2\n")
    (d["tmp"] / "DOCKER_FAIL").touch()
    assert d["run"]().returncode == 1
    assert d["deploy_json"]()["status"] == "failed" and d["builds"]() == 2
    assert d["run"]().returncode == 0 and d["builds"]() == 2  # same commit: not rebuilt every run

    (d["tmp"] / "DOCKER_FAIL").unlink()
    assert d["run"]("--force").returncode == 0 and d["builds"]() == 3
    assert d["deploy_json"]()["status"] == "ok"

    (d["tmp"] / "DOCKER_FAIL").touch()
    d["push"]("v3\n")
    assert d["run"]().returncode == 1
    (d["tmp"] / "DOCKER_FAIL").unlink()
    d["push"]("v4 fix\n")  # a new commit is tried again without --force
    assert d["run"]().returncode == 0 and d["deploy_json"]()["status"] == "ok"


@needs_git
def test_auto_deploy_refuses_local_edits_and_other_branches(deploy_env) -> None:
    d = deploy_env
    assert d["run"]().returncode == 0
    d["push"]("v2\n")
    (d["vm"] / "README").write_text("edited on the VM\n")
    r = d["run"]()
    assert r.returncode == 1 and "local edits" in d["deploy_json"]()["message"]
    assert (d["vm"] / "README").read_text() == "edited on the VM\n" and d["builds"]() == 1

    _git(d["vm"], "checkout", "-q", "--", "README")
    _git(d["vm"], "switch", "-q", "-c", "experiment")
    assert d["run"]().returncode == 1 and "not main" in d["deploy_json"]()["message"]


@needs_git
def test_auto_deploy_skips_backup_window(deploy_env) -> None:
    d = deploy_env
    env_window = {"AUTO_DEPLOY_QUIET_FROM": "0", "AUTO_DEPLOY_QUIET_UNTIL": "24"}
    r = subprocess.run(["bash", str(d["vm"] / "scripts/auto-deploy.sh")], cwd=d["tmp"],
                       env={**os.environ, **env_window, "PATH": f"{d['tmp'] / 'bin'}:{os.environ['PATH']}",
                            "AUTO_DEPLOY_STATE_DIR": str(d["state"])},
                       capture_output=True, text=True)
    assert r.returncode == 0 and "backup window" in r.stdout and d["builds"]() == 0


@needs_git
def test_auto_deploy_waits_for_a_running_tracker_job(deploy_env) -> None:
    d = deploy_env
    assert d["run"]().returncode == 0 and d["builds"]() == 1
    data = d["vm"] / "series-tracker" / "data"
    data.mkdir(parents=True)
    marker = data / "catalog-sync.running"
    marker.write_text("x\n")
    d["push"]("v2\n")
    r = d["run"]()
    assert r.returncode == 0 and "(catalog-sync)" in r.stdout and d["builds"]() == 1
    old = time.time() - 40 * 60  # a leftover from a crash: ignored
    os.utime(marker, (old, old))
    assert d["run"]().returncode == 0 and d["builds"]() == 2


@needs_git
def test_auto_deploy_clears_red_once_the_vm_is_fixed(deploy_env) -> None:
    d = deploy_env
    assert d["run"]().returncode == 0
    (d["vm"] / "README").write_text("edited on the VM\n")
    assert d["run"]().returncode == 1 and d["deploy_json"]()["status"] == "failed"
    _git(d["vm"], "checkout", "-q", "--", "README")
    assert d["run"]().returncode == 0
    assert d["deploy_json"]()["status"] == "ok" and "Up to date" in d["deploy_json"]()["message"]
    assert d["builds"]() == 1  # nothing new, so no rebuild


@needs_git
def test_auto_deploy_tolerates_short_github_outages(deploy_env) -> None:
    d = deploy_env
    assert d["run"]().returncode == 0
    origin = d["tmp"] / "origin.git"
    origin.rename(d["tmp"] / "away.git")
    for _ in range(7):
        assert d["run"]().returncode == 0
    assert d["deploy_json"]()["status"] == "ok"  # a blip isn't an alert
    assert d["run"]().returncode == 1 and "8 times" in d["deploy_json"]()["message"]
    (d["tmp"] / "away.git").rename(origin)
    assert d["run"]().returncode == 0 and d["deploy_json"]()["status"] == "ok"
