#!/usr/bin/env python3
"""Make consistent copies of the seedbox apps' SQLite databases.

Runs ON THE SEEDBOX, fed over ssh by scripts/seedbox-backup.sh:

    ssh HOST python3 - SNAP_DIR PATH... < seedbox_snapshot_dbs.py

Copying a live SQLite file (plus its -wal) with rsync can catch it halfway
through a write, so each database under the given PATHs (relative to $HOME)
is copied with SQLite's online backup API instead, into SNAP_DIR/<same path>
(SNAP_DIR is relative to $HOME too).
The apps keep running. rsync then picks up SNAP_DIR, and the caller deletes it.

Only the Python standard library is used (Whatbox has python3, maybe not the
sqlite3 command). Prints "path P" for each PATH that exists (the caller copies
only those), then "ok BYTES P" or "FAILED P: why" per database. Exits 1 if
any copy failed, after trying all of them.
"""
import os
import sqlite3
import sys

SUFFIXES = (".db", ".sqlite", ".sqlite3")
# Logs and caches: big, churn every night, and nobody restores them.
SKIP_NAMES = {"logs.db"}
SKIP_DIRS = {"cache", "Cache", "logs", "Logs", "log", "transcodes", "MediaCover",
             "node_modules", "Backups", "backups", "index-v2",
             "index-v0.14.0.db", "subtitles", "attachments", "keyframes"}


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def find_dbs(root):
    if os.path.isfile(root):
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(SUFFIXES) and name not in SKIP_NAMES:
                yield os.path.join(dirpath, name)


def snapshot(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".partial"
    if os.path.exists(tmp):
        os.remove(tmp)
    s = sqlite3.connect(src, timeout=60)
    try:
        d = sqlite3.connect(tmp)
        try:
            s.backup(d)  # one step: a consistent read of the whole db
            ok = d.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            d.close()
    finally:
        s.close()
    if ok != "ok":
        raise RuntimeError(f"quick_check said {ok!r}")
    os.replace(tmp, dst)


def main():
    if len(sys.argv) < 3:
        sys.exit("usage: seedbox_snapshot_dbs.py SNAP_DIR PATH...")
    home = os.path.expanduser("~")
    snap_dir = os.path.join(home, sys.argv[1])
    failed = 0
    for rel in sys.argv[2:]:
        root = os.path.join(home, rel)
        if not os.path.exists(root):
            continue
        print(f"path {rel}")
        for src in find_dbs(root):
            if not is_sqlite(src):
                continue
            rel_db = os.path.relpath(src, home)
            try:
                snapshot(src, os.path.join(snap_dir, rel_db))
                print(f"ok {os.path.getsize(src)} {rel_db}")
            except Exception as e:  # report every db, then fail once
                failed += 1
                print(f"FAILED {rel_db}: {e}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
