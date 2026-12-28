"""scripts/backup.sh and scripts/restore.sh around failures: nothing half-finished is left behind or
mistaken for a backup. docker and rclone are stand-ins; the "remote" is a local folder."""
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DAY = "2026-12-18"

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("flock") and os.name == "posix"),
                                reason="needs bash and flock")

RCLONE = """#!/bin/bash
# rclone copy SRC DEST
[ "$1" = copy ] || exit 0
[ -e "$FAKE/RCLONE_CUT" ] && { cp "$2/mealie-db.sql.gz" "$3/"; exit 1; }
[ -e "$FAKE/RCLONE_KILL" ] && { cp "$2/mealie-db.sql.gz" "$3/"; kill -KILL $PPID; exit 1; }
cp "$2"/* "$3"/
"""

DOCKER = """#!/bin/bash
case "$*" in
  *pg_dump*) echo "-- PostgreSQL database dump complete" ;;
  *"tar czf"*)
    [ -e "$FAKE/TAR_FAIL" ] && exit 1
    [ -e "$FAKE/TERM" ] && { kill -TERM $PPID; exit 0; }
    out=$(printf '%s\\n' "$@" | sed -n 's/^\\(.*\\):\\/backup$/\\1/p')
    echo data | gzip > "$out/mealie-data.tar.gz" ;;
esac
"""


@pytest.fixture
def box(tmp_path: Path):
    fake = tmp_path / "bin"
    fake.mkdir()
    for name, text in (("rclone", RCLONE), ("docker", DOCKER)):
        (fake / name).write_text(text)
        (fake / name).chmod(0o755)
    backups, remote = tmp_path / "backups", tmp_path / "remote"
    backups.mkdir()
    (remote / DAY).mkdir(parents=True)
    body = b"not really gzip"
    (remote / DAY / "mealie-db.sql.gz").write_bytes(body)
    (remote / DAY / "SHA256SUMS").write_text(f"{hashlib.sha256(body).hexdigest()}  mealie-db.sql.gz\n")
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "FAKE": str(tmp_path), "HOME": str(tmp_path),
           "BACKUP_DIR": str(backups), "COMPOSE_DIR": str(tmp_path)}

    def run(script: str, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(REPO / "scripts" / script), *args], env={**env, **extra},
                              cwd=tmp_path, input="no\n", capture_output=True, text=True, timeout=60)

    def restore() -> subprocess.CompletedProcess[str]:
        return run("restore.sh", DAY, OFFSITE_DEST=str(remote))  # answers "no" at the final question

    def folders() -> list[str]:
        return sorted(p.name for p in backups.iterdir() if p.is_dir() and p.name != "status")

    return {"run": run, "restore": restore, "folders": folders, "backups": backups, "remote": remote, "tmp": tmp_path}


def test_restore_downloads_then_uses_the_checked_folder(box) -> None:
    r = box["restore"]()
    assert "OVERWRITES" in r.stdout and "aborted" in r.stdout, r.stdout + r.stderr
    assert box["folders"]() == [DAY]


@pytest.mark.parametrize("how", ["RCLONE_CUT", "RCLONE_KILL"])
def test_interrupted_download_is_never_taken_for_a_backup(box, how: str) -> None:
    (box["tmp"] / how).touch()
    assert box["restore"]().returncode != 0
    assert DAY not in box["folders"]()
    if how == "RCLONE_CUT":
        assert box["folders"]() == []
    (box["tmp"] / how).unlink()
    assert "OVERWRITES" in box["restore"]().stdout  # the next try downloads all of it
    assert DAY in box["folders"]()


def test_damaged_remote_copy_and_damaged_local_folder_are_refused(box) -> None:
    (box["remote"] / DAY / "mealie-db.sql.gz").write_bytes(b"flipped")
    r = box["restore"]()
    assert r.returncode == 1 and "off-site copy" in r.stdout and box["folders"]() == []
    shutil.copytree(box["remote"] / DAY, box["backups"] / DAY)
    r = box["restore"]()
    assert r.returncode == 1 and "Move it away" in r.stdout and box["folders"]() == [DAY]


def test_failed_drill_download_reports_to_the_tracker(box) -> None:
    (box["tmp"] / "RCLONE_CUT").touch()
    r = box["run"]("restore.sh", "--drill", DAY, OFFSITE_DEST=str(box["remote"]))
    assert r.returncode == 1
    assert "could not download" in (box["backups"] / "status" / "drill.json").read_text()


@pytest.mark.parametrize("how", ["TAR_FAIL", "TERM"])
def test_failed_backup_leaves_no_partial_folder(box, how: str) -> None:
    good = box["backups"] / "2026-12-17"
    good.mkdir()
    (box["tmp"] / how).touch()
    r = box["run"]("backup.sh", STAMP=DAY)
    assert r.returncode != 0
    assert box["folders"]() == ["2026-12-17"]


def test_backup_clears_what_killed_runs_left(box) -> None:
    (box["backups"] / "2026-12-10.partial").mkdir()
    fresh_download = box["backups"] / "2026-12-11.4242.partial"  # a restore may still be filling it
    fresh_download.mkdir()
    r = box["run"]("backup.sh", STAMP=DAY)
    assert r.returncode == 0, r.stdout + r.stderr
    assert box["folders"]() == ["2026-12-11.4242.partial", DAY]


def test_second_backup_leaves_the_running_ones_folder_alone(box) -> None:
    (box["backups"] / f"{DAY}.partial").mkdir()
    with open(box["backups"] / ".backup.lock", "w") as lock:
        subprocess.run(["flock", "-n", str(lock.fileno())], pass_fds=[lock.fileno()], check=True)
        r = box["run"]("backup.sh", STAMP=DAY)
    assert r.returncode == 1 and "already running" in r.stdout
    assert box["folders"]() == [f"{DAY}.partial"]
