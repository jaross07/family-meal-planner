"""The VM backup's status files (docs/BACKUP.md, "Status files", schema 1).

The nightly backup writes ``backup.json`` and the Sunday restore drill writes ``drill.json`` in
one folder, mounted read-only into the container (``/backup-status``). The tracker shows them in
its health bar and as an alert instead of push notifications.

Judging follows the writer's rules: red when a run failed, the backup is more than 36 hours old
(a missed night) or the drill more than 8 days old; amber when a run reported a warning; green
otherwise. A missing file means that job has not run yet; for the optional seedbox files
(docs/SEEDBOX_BACKUP.md) and the auto-deploy's deploy.json (docs/DEPLOY.md) it means that isn't
set up, and they are left out. The same goes for the audiobook backup's audiobooks.json and
audiobooks-verify.json (docs/AUDIOBOOK_BACKUP.md) and the second copy's b2-copy.json
(docs/B2_COPY.md).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAX_AGE = {
    "backup": timedelta(hours=36),
    "drill": timedelta(days=8),
    # The Whatbox seedbox backup (docs/SEEDBOX_BACKUP.md): same schema and rules, but optional,
    # so a missing file means "not set up" and is left out rather than shown.
    "seedbox": timedelta(hours=36),
    "seedbox-drill": timedelta(days=8),
    # The audiobook backup to Backblaze B2 (docs/AUDIOBOOK_BACKUP.md): nightly, plus a check on the
    # first Sunday of each month. Optional like the seedbox files.
    "audiobooks": timedelta(hours=36),
    "audiobooks-verify": timedelta(days=40),
    # The second copy of the VM and seedbox backups in Backblaze B2 (docs/B2_COPY.md). Optional too.
    "b2-copy": timedelta(hours=36),
    # scripts/auto-deploy.sh writes deploy.json only when it deploys or fails, so age means
    # nothing; a failure (red) is what matters. Optional: missing until auto-deploy is set up.
    "deploy": timedelta(days=36500),
}
OPTIONAL = ("seedbox", "seedbox-drill", "audiobooks", "audiobooks-verify", "b2-copy", "deploy")
MAX_FILE_BYTES = 64 * 1024
LEVELS = ("unknown", "green", "amber", "red")


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _text(value: Any, limit: int = 300) -> str | None:
    return str(value)[:limit] if value is not None else None


def judge(kind: str, data: dict[str, Any] | None, now: datetime, error: str | None = None) -> dict[str, Any]:
    """One status file -> what the UI shows. ``data`` None means the file doesn't exist."""
    if error is not None:
        return {"kind": kind, "level": "red", "message": error, "alerts": [], "present": True}
    if data is None:
        return {"kind": kind, "level": "unknown", "present": False,
                "message": f"The {kind} hasn't run yet.", "alerts": []}
    status = data.get("status")
    finished = _parse_ts(data.get("finished_at"))
    alerts = [_text(a) for a in data.get("alerts") or [] if a is not None][:20]
    if status == "failed":
        level = "red"
    elif finished is None or now - finished > MAX_AGE[kind]:
        level = "red"
        when = "never finished" if finished is None else f"last finished {finished:%Y-%m-%d %H:%M} UTC"
        alerts = [f"The {kind} is overdue ({when})."] + alerts
    elif status == "warning":
        level = "amber"
    elif status == "ok":
        level = "green"
    else:
        level = "red"
        alerts = [f"Unknown status {status!r} in {kind}.json."] + alerts
    out: dict[str, Any] = {
        "kind": kind,
        "present": True,
        "level": level,
        "status": _text(status, 20),
        "message": _text(data.get("message")),
        "alerts": alerts,
        "started_at": _text(data.get("started_at"), 40),
        "finished_at": _text(data.get("finished_at"), 40),
        "last_success_at": _text(data.get("last_success_at"), 40),
        "stamp": _text(data.get("stamp"), 20),
        "host": _text(data.get("host"), 100),
    }
    if isinstance(data.get("local"), dict):
        local = data["local"]
        out["local_bytes"] = local.get("bytes") if isinstance(local.get("bytes"), int) else None
    if isinstance(data.get("offsite"), dict):  # backup, seedbox, audiobooks and b2-copy
        offsite = data["offsite"]
        out["offsite"] = {k: offsite.get(k) for k in ("status", "total_bytes", "warn_bytes", "max_bytes")
                          if isinstance(offsite.get(k), (int, str))}
        pruned = offsite.get("pruned_for_cap")
        out["offsite"]["pruned_for_cap"] = [str(p)[:40] for p in pruned][:20] if isinstance(pruned, list) else []
    if kind == "seedbox" and isinstance(data.get("seedbox"), dict):
        box = data["seedbox"]
        out["seedbox"] = {k: box.get(k) for k in ("databases", "media_files", "media_bytes", "bucket_bytes")
                          if isinstance(box.get(k), int)}
    if kind == "audiobooks" and isinstance(data.get("audiobooks"), dict):
        books = data["audiobooks"]
        out["audiobooks"] = {k: books.get(k) for k in ("files", "bytes", "copied_files", "copied_bytes", "deleted_files")
                             if isinstance(books.get(k), int) and not isinstance(books.get(k), bool)}
        if isinstance(books.get("complete"), bool):
            out["audiobooks"]["complete"] = books["complete"]
    if kind == "audiobooks-verify" and isinstance(data.get("verify"), dict):
        check = data["verify"]
        out["verify"] = {k: check.get(k) for k in ("files", "bytes", "differences")
                         if isinstance(check.get(k), int) and not isinstance(check.get(k), bool)}
    return out


def _read(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, f"{path.name} is too large to be a status file."
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"{path.name} can't be read; the last run may have crashed while writing it."
    if not isinstance(data, dict):
        return None, f"{path.name} isn't a status file."
    if data.get("schema") != 1:
        return None, f"{path.name} has schema {data.get('schema')!r}; this tracker reads schema 1."
    return data, None


def vm_backup_status(status_dir: str, now: datetime | None = None) -> dict[str, Any]:
    """Both files judged, plus the worst level. ``configured`` False when no folder is set."""
    if not status_dir:
        return {"configured": False, "level": "unknown", **{k: None for k in MAX_AGE}}
    folder = Path(status_dir)
    now = now or datetime.now(timezone.utc)
    if not folder.is_dir():
        return {"configured": True, "level": "red", **{k: None for k in MAX_AGE},
                "error": "The backup status folder isn't mounted."}
    jobs: dict[str, Any] = {}
    for kind in MAX_AGE:
        data, error = _read(folder / f"{kind}.json")
        if kind in OPTIONAL and data is None and error is None:
            jobs[kind] = None  # not set up
            continue
        jobs[kind] = judge(kind, data, now, error)
    level = max((j["level"] for j in jobs.values() if j), key=LEVELS.index)
    return {"configured": True, "level": level, **jobs}
