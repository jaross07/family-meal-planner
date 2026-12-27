#!/usr/bin/env python3
"""Write the backup / restore-drill status file that the series tracker shows.

Called by scripts/backup.sh, scripts/restore.sh --drill and the seedbox
backup scripts; not meant to be run by hand. Usage:

    write_backup_status.py STATUS_DIR KIND STATUS MESSAGE

KIND is "backup", "drill", "seedbox", "seedbox-drill", "audiobooks", "audiobooks-verify",
"b2-copy" (scripts/b2-copy.sh) or "deploy" (scripts/auto-deploy.sh, whose FMP_STAMP is the short commit); STATUS is "ok", "warning" or "failed".
Optional details come from environment variables (all may be unset):

    FMP_STARTED_AT        ISO-8601 UTC start time
    FMP_STAMP             backup folder date, YYYY-MM-DD (deploy: the commit)
    FMP_ALERTS            alert messages, one per line
    FMP_LOCAL_PATH, FMP_LOCAL_BYTES
    FMP_OFFSITE_DEST, FMP_OFFSITE_STATUS, FMP_OFFSITE_TOTAL_BYTES,
    FMP_OFFSITE_WARN_BYTES, FMP_OFFSITE_MAX_BYTES, FMP_OFFSITE_PRUNED (one per line)
    FMP_SEEDBOX_DATABASES, FMP_SEEDBOX_MEDIA_FILES, FMP_SEEDBOX_MEDIA_BYTES,
    FMP_SEEDBOX_BUCKET_BYTES, FMP_SEEDBOX_SNAPSHOT   (kind "seedbox" only)
    FMP_AUDIOBOOKS_FILES, FMP_AUDIOBOOKS_BYTES, FMP_AUDIOBOOKS_COPIED_FILES,
    FMP_AUDIOBOOKS_COPIED_BYTES, FMP_AUDIOBOOKS_DELETED_FILES,
    FMP_AUDIOBOOKS_COMPLETE (1 or 0)                  (kind "audiobooks" only)
    FMP_VERIFY_FILES, FMP_VERIFY_BYTES, FMP_VERIFY_DIFFERENCES ("audiobooks-verify" only)

Format: see docs/BACKUP.md, "Status files". The file is replaced atomically,
so a reader never sees half of it.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone


KINDS = ("backup", "drill", "seedbox", "seedbox-drill", "audiobooks", "audiobooks-verify", "b2-copy", "deploy")


def _int(name):
    v = os.environ.get(name, "").strip()
    return int(v) if v.isdigit() else None


def _lines(name):
    return [x for x in os.environ.get(name, "").splitlines() if x.strip()]


def main():
    status_dir, kind, status, message = sys.argv[1:5]
    if kind not in KINDS or status not in ("ok", "warning", "failed"):
        sys.exit(f"bad kind/status: {kind} {status}")

    path = os.path.join(status_dir, f"{kind}.json")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    last_success = None
    try:
        with open(path) as f:
            last_success = json.load(f).get("last_success_at")
    except (OSError, ValueError):
        pass
    if status != "failed":
        last_success = now

    doc = {
        "schema": 1,
        "kind": kind,
        "status": status,
        "message": message,
        "alerts": _lines("FMP_ALERTS"),
        "started_at": os.environ.get("FMP_STARTED_AT") or None,
        "finished_at": now,
        "last_success_at": last_success,
        "stamp": os.environ.get("FMP_STAMP") or None,
        "host": os.uname().nodename,
    }
    if kind in ("backup", "seedbox"):
        doc["local"] = {
            "path": os.environ.get("FMP_LOCAL_PATH") or None,
            "bytes": _int("FMP_LOCAL_BYTES"),
        }
    if kind in ("backup", "seedbox", "audiobooks", "b2-copy"):
        doc["offsite"] = {
            "dest": os.environ.get("FMP_OFFSITE_DEST") or None,
            "status": os.environ.get("FMP_OFFSITE_STATUS") or "disabled",
            "total_bytes": _int("FMP_OFFSITE_TOTAL_BYTES"),
            "warn_bytes": _int("FMP_OFFSITE_WARN_BYTES"),
            "max_bytes": _int("FMP_OFFSITE_MAX_BYTES"),
            "pruned_for_cap": _lines("FMP_OFFSITE_PRUNED"),
        }

    if kind == "seedbox":
        doc["seedbox"] = {
            "databases": _int("FMP_SEEDBOX_DATABASES"),
            "media_files": _int("FMP_SEEDBOX_MEDIA_FILES"),
            "media_bytes": _int("FMP_SEEDBOX_MEDIA_BYTES"),
            "bucket_bytes": _int("FMP_SEEDBOX_BUCKET_BYTES"),
            "snapshot": os.environ.get("FMP_SEEDBOX_SNAPSHOT") or None,
        }

    if kind == "audiobooks":
        complete = os.environ.get("FMP_AUDIOBOOKS_COMPLETE", "")
        doc["audiobooks"] = {
            "files": _int("FMP_AUDIOBOOKS_FILES"),
            "bytes": _int("FMP_AUDIOBOOKS_BYTES"),
            "copied_files": _int("FMP_AUDIOBOOKS_COPIED_FILES"),
            "copied_bytes": _int("FMP_AUDIOBOOKS_COPIED_BYTES"),
            "deleted_files": _int("FMP_AUDIOBOOKS_DELETED_FILES"),
            "complete": {"1": True, "0": False}.get(complete),
        }

    if kind == "audiobooks-verify":
        doc["verify"] = {
            "files": _int("FMP_VERIFY_FILES"),
            "bytes": _int("FMP_VERIFY_BYTES"),
            "differences": _int("FMP_VERIFY_DIFFERENCES"),
        }

    os.makedirs(status_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=status_dir, prefix=f".{kind}.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


if __name__ == "__main__":
    main()
