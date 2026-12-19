"""Session 3 CLI verifier: run the matcher pipeline against the real library and summarize it.

Usage (from series-tracker/):
    python -m backend.verify_s3 --db scratch.db --abs --catalog 15   # ABS sync, then 15 series
    python -m backend.verify_s3 --db scratch.db --report              # buckets + review queue
    python -m backend.verify_s3 --db scratch.db --narrators --discover

Point --db at a scratch file to try it without touching the real tracker database.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from backend.catalog_sync import sync_catalog
from backend.config import get_settings
from backend.db import init_db, open_db
from backend.discovery import discover_new_series, scan_followed_narrators
from backend.sync_abs import sync_abs_library


async def report(db: Path) -> None:
    await init_db(db)
    async with open_db(db) as conn:
        async def q(sql: str) -> list:
            cursor = await conn.execute(sql)
            rows = await cursor.fetchall()
            await cursor.close()
            return list(rows)

        print("\n== Books by ownership / release status ==")
        for r in await q("SELECT ownership_status, release_status, count(*) n FROM books GROUP BY 1, 2 ORDER BY 1, 2"):
            print(f"  {r['ownership_status']:<18} {r['release_status']:<9} {r['n']}")
        print("\n== Missing view buckets ==")
        for r in await q("SELECT release_status, count(*) n FROM v_missing_books GROUP BY 1"):
            print(f"  {r['release_status']:<9} {r['n']}")
        print("\n== Match confidence ==")
        for r in await q("SELECT match_confidence, count(*) n FROM books GROUP BY 1"):
            print(f"  {r['match_confidence']:<13} {r['n']}")
        synced = await q("SELECT count(*) n, sum(audible_series_asin IS NOT NULL) a, sum(hardcover_series_id IS NOT NULL) h "
                         "FROM series WHERE last_synced_at IS NOT NULL")
        print(f"\n== Series synced: {synced[0]['n']} (Audible id {synced[0]['a']}, Hardcover id {synced[0]['h']})")
        print("\n== Sample missing (released) ==")
        for r in await q("SELECT author_name, series_title, sequence, title FROM v_missing_books "
                         "WHERE release_status = 'released' ORDER BY author_name, series_title, effective_sequence LIMIT 15"):
            print(f"  {r['author_name']} / {r['series_title']} #{r['sequence']}: {r['title']}")
        print("\n== Upcoming ==")
        for r in await q("SELECT release_date, author_name, series_title, sequence, title FROM v_missing_books "
                         "WHERE release_status = 'upcoming' ORDER BY release_date LIMIT 15"):
            print(f"  {r['release_date']} {r['author_name']} / {r['series_title']} #{r['sequence']}: {r['title']}")
        print("\n== Needs review ==")
        for r in await q("SELECT b.title, s.title AS series FROM books b LEFT JOIN series s ON s.id = b.series_id "
                         "WHERE b.match_confidence = 'needs_review' LIMIT 15"):
            print(f"  {r['series']}: {r['title']}")
        print("\n== Narrator changes flagged ==")
        for r in await q("SELECT b.title, s.title AS series FROM books b JOIN series s ON s.id = b.series_id "
                         "WHERE b.narrator_mismatch = 1 LIMIT 10"):
            print(f"  {r['series']}: {r['title']}")
        print("\n== Notifications ==")
        for r in await q("SELECT event_type, delivery_status, count(*) n FROM notifications_log GROUP BY 1, 2"):
            print(f"  {r['event_type']:<22} {r['delivery_status']:<10} {r['n']}")


async def main_async(args: argparse.Namespace) -> int:
    cfg = get_settings()
    db = Path(args.db) if args.db else cfg.db_path
    if args.abs:
        res = await sync_abs_library(db_path=db, settings=cfg)
        print(f"ABS sync: {res.items_processed} items, {res.series_processed} series in {res.duration_seconds:.1f}s")
    if args.catalog is not None:
        res = await sync_catalog(db_path=db, settings=cfg, limit=args.catalog or None,
                                 fetch_covers=not args.no_covers, with_deals=args.deals)
        print(f"Catalog sync: status={res.status} series={res.series_processed} failed={res.series_failed} "
              f"new_missing={res.new_missing} new_upcoming={res.new_upcoming} covers={res.covers_cached} "
              f"in {res.duration_seconds}s")
        print(f"  counts: {res.counts}")
        for err in res.errors[:10]:
            print(f"  error: {err}")
    if args.narrators:
        res = await scan_followed_narrators(db_path=db, settings=cfg)
        print(f"Narrator scan: {res}")
    if args.discover:
        res = await discover_new_series(db_path=db, settings=cfg)
        print(f"Series #1 discovery: {res}")
    if args.report or not any((args.abs, args.catalog is not None, args.narrators, args.discover)):
        await report(db)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Session 3 matcher pipeline")
    parser.add_argument("--db", help="SQLite file to use (default: SQLITE_DB_PATH)")
    parser.add_argument("--abs", action="store_true", help="Run the ABS library sync first")
    parser.add_argument("--catalog", type=int, nargs="?", const=0, help="Run the catalog sync (optional series limit)")
    parser.add_argument("--narrators", action="store_true", help="Scan followed narrators")
    parser.add_argument("--discover", action="store_true", help="Run new Series #1 discovery")
    parser.add_argument("--report", action="store_true", help="Print the summary report")
    parser.add_argument("--no-covers", action="store_true")
    parser.add_argument("--deals", action="store_true", help="Also capture Audible price / Plus (off by default)")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
