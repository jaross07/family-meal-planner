#!/usr/bin/env python3
"""Write the backup / restore-drill status file that the series tracker shows.

Called by scripts/backup.sh and scripts/restore.sh --drill; not meant to be
run by hand. Usage:

    write_backup_status.py STATUS_DIR KIND STATUS MESSAGE

KIND is "backup" or "drill"; STATUS is "ok", "warning" or "failed".
Optional details come from environment variables (all may be unset):

    FMP_STARTED_AT        ISO-8601 UTC start time
    FMP_STAMP             backup folder date, YYYY-MM-DD
    FMP_ALERTS            alert messages, one per line
    FMP_LOCAL_PATH, FMP_LOCAL_BYTES
    FMP_OFFSITE_DEST, FMP_OFFSITE_STATUS, FMP_OFFSITE_TOTAL_BYTES,
    FMP_OFFSITE_WARN_BYTES, FMP_OFFSITE_MAX_BYTES, FMP_OFFSITE_PRUNED (one per line)

Format: see docs/BACKUP.md, "Status files". The file is replaced atomically,
so a reader never sees half of it.
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone


def _int(name):
    v = os.environ.get(name, "").strip()
    return int(v) if v.isdigit() else None


def _lines(name):
    return [x for x in os.environ.get(name, "").splitlines() if x.strip()]


def main():
    status_dir, kind, status, message = sys.argv[1:5]
    if kind not in ("backup", "drill") or status not in ("ok", "warning", "failed"):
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
    if kind == "backup":
        doc["local"] = {
            "path": os.environ.get("FMP_LOCAL_PATH") or None,
            "bytes": _int("FMP_LOCAL_BYTES"),
        }
        doc["offsite"] = {
            "dest": os.environ.get("FMP_OFFSITE_DEST") or None,
            "status": os.environ.get("FMP_OFFSITE_STATUS") or "disabled",
            "total_bytes": _int("FMP_OFFSITE_TOTAL_BYTES"),
            "warn_bytes": _int("FMP_OFFSITE_WARN_BYTES"),
            "max_bytes": _int("FMP_OFFSITE_MAX_BYTES"),
            "pruned_for_cap": _lines("FMP_OFFSITE_PRUNED"),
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
