"""Star Force counts its four-book box sets as #1 to #25 and goes on with single books from #26."""

from __future__ import annotations

from pathlib import Path

from backend.catalog_sync import sync_catalog
from backend.db import open_db
from backend.matcher import boxes_are_volumes, title_box_range
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, router, rows, seed, settings

TITLES = {
    "1": "Star Force: Origin Series, Books 1-4 (Volume 1)", "2": "Star Force: Origin Series Box Set (5-8)",
    "5": "Star Force: Origin Series Box Set, Books 17-20", "9": "Star Force: Origin Series Box Set, Books 33-36",
    "10": "Star Force: Origin Series Box Set (37-40)", "19": "Star Force: Origin Series Box Set, 73-76",
    "33": "Star Force: Lost Destiny", "34": "Star Force: Evasion", "35": "Star Force",
}


def catalogue() -> FakeAudible:
    fake = FakeAudible()
    for num, title in TITLES.items():
        fake.add(product(f"SF{num}", title, num, series_asin="SF", series_title="Star Force Universe (Jyr)",
                         author="Aer-ki Jyr", publisher="Aer-ki Jyr"))
    fake.series["SF"] = ("Star Force Universe (Jyr)", [f"SF{n}" for n in TITLES])
    return fake


async def test_box_sets_numbered_as_volumes_cover_nothing_else(tmp_path: Path) -> None:
    cfg = settings(tmp_path)
    await seed(cfg.db_path, "Aer-ki Jyr", "Star Force Universe (Jyr)", [
        {"title": TITLES["1"], "sequence": "1", "asin": "SF1"},
        {"title": TITLES["9"], "sequence": "9", "asin": "SF9"}], audible_series_asin="SF")
    kw = dict(settings=cfg, transport=router(catalogue()), provider_kwargs=NO_LIMIT, today=TODAY, fetch_covers=False)
    await sync_catalog(**kw)

    async def state() -> dict[str, str]:
        return {r["asin"]: r["ownership_status"] for r in await rows(cfg.db_path, "SELECT * FROM books")}

    expected = {f"SF{n}": "owned" if n in ("1", "9") else "missing" for n in TITLES}
    assert await state() == expected
    assert len(await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")) == len(TITLES) - 2

    # What the first version of the rule stored: repaired by the next sync.
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET is_omnibus = 1, omnibus_start = 33, omnibus_end = 36 WHERE asin = 'SF9'")
        await conn.execute("UPDATE books SET is_omnibus = 1, omnibus_start = 2, omnibus_end = 2 WHERE asin = 'SF2'")
        await conn.execute("UPDATE books SET ownership_status = 'owned_via_omnibus', match_confidence = 'range' "
                           "WHERE asin IN ('SF33', 'SF34', 'SF35')")
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    await sync_catalog(**kw)
    assert await state() == expected
    assert len(await rows(cfg.db_path, "SELECT 1 FROM v_missing_books")) == len(TITLES) - 2


def test_boxes_are_volumes() -> None:
    assert boxes_are_volumes([(t, n) for n, t in TITLES.items()])
    assert not boxes_are_volumes([("Chrysalis, Books 1-3", "1"), ("Chrysalis Four", "4")])
    # A second box set in an ordinary series shares #2 with the real book 2.
    assert not boxes_are_volumes([("Saga: Books 4-6", "2"), ("Saga Two", "2"), ("Saga Four", "4")])
    assert not boxes_are_volumes([("Saga Box Set", "4-6"), ("Saga Two", "2")])
    assert title_box_range("Star Force: Origin Series Box Set (5-8)", 2) == (5, 8)
