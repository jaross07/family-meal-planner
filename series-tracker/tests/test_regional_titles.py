"""US titles by default: a UK-only listing at the same number is the US book under another title."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.catalog_sync import link_regional_titles, sync_catalog
from backend.db import open_db
from backend.providers.models import ProviderBook
from tests.test_session3 import NO_LIMIT, TODAY, FakeAudible, product, router, rows, seed, settings


US, UK = ["US", "CA"], ["GB", "IE", "AU"]


def pern(uk_first: bool = False) -> FakeAudible:
    fake = FakeAudible()
    kw: dict[str, Any] = dict(series_asin="PERN", series_title="Pern", author="Anne McCaffrey", publisher="P")
    fake.add(product("US13", "Dragonseye", "13", distribution_rights_region=US, **kw))
    fake.add(product("UK13", "Red Star Rising", "13", distribution_rights_region=UK, **kw))
    fake.add(product("UK14", "Only Sold Abroad", "14", distribution_rights_region=UK, **kw))
    fake.series["PERN"] = ("Pern", ["UK13", "US13", "UK14"] if uk_first else ["US13", "UK13", "UK14"])
    return fake


async def run(cfg: Any, fake: FakeAudible) -> None:
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE series SET next_sync_after = NULL")
        await conn.commit()
    await sync_catalog(settings=cfg, transport=router(fake), provider_kwargs=NO_LIMIT, today=TODAY, fetch_covers=False)


async def books(cfg: Any) -> list[tuple[str, str, str]]:
    return [(b["title"], b["ownership_status"], b["match_confidence"]) for b in
            await rows(cfg.db_path, "SELECT * FROM books ORDER BY sequence_num, title")]


async def test_uk_title_of_an_owned_us_book_is_not_asked_about(tmp_path: Path) -> None:
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    await seed(cfg.db_path, "Anne McCaffrey", "Pern", [{"title": "Dragonseye", "sequence": "13", "asin": "US13"}],
               audible_series_asin="PERN")
    fake = pern()
    await run(cfg, fake)
    await run(cfg, fake)
    assert await books(cfg) == [("Dragonseye", "owned", "exact"), ("Only Sold Abroad", "missing", "exact")]
    owned = (await rows(cfg.db_path, "SELECT alt_asins_json FROM books WHERE asin = 'US13'"))[0]
    assert json.loads(owned["alt_asins_json"]) == ["UK13"]


async def test_owning_the_uk_edition_counts_for_the_us_listing(tmp_path: Path) -> None:
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    await seed(cfg.db_path, "Anne McCaffrey", "Pern", [{"title": "Red Star Rising", "sequence": "13", "asin": "UK13"}],
               audible_series_asin="PERN")
    await run(cfg, pern())
    # The library's own title is never renamed.
    assert (await books(cfg))[0][:2] == ("Red Star Rising", "owned")
    assert len(await books(cfg)) == 2


async def test_a_missing_book_shows_the_us_title(tmp_path: Path) -> None:
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    await seed(cfg.db_path, "Anne McCaffrey", "Pern", [], audible_series_asin="PERN")
    await run(cfg, pern(uk_first=True))
    assert [b[0] for b in await books(cfg)] == ["Dragonseye", "Only Sold Abroad"]


async def test_rows_stored_before_the_rule_become_one_with_the_us_title(tmp_path: Path) -> None:
    """The live Katheryn Howard and Red Star Rising cases: UK row listed, US row waiting, or alone."""
    for us_waiting in (True, False):
        cfg = settings(tmp_path / str(us_waiting), AUDIBLE_REGIONS="us,uk")
        ids = await seed(cfg.db_path, "Anne McCaffrey", "Pern", [], audible_series_asin="PERN")
        async with open_db(cfg.db_path) as conn:
            sql = ("INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, asin, "
                   "source_provider, ownership_status, match_confidence) "
                   "VALUES (?, ?, ?, ?, lower(?), '13', 13, ?, 'audible', 'missing', ?)")
            await conn.execute(sql, ("uk", ids["series"], ids["author"], "Red Star Rising", "Red Star Rising", "UK13", "exact"))
            if us_waiting:
                await conn.execute(sql, ("us", ids["series"], ids["author"], "Dragonseye", "Dragonseye", "US13", "needs_review"))
            await conn.commit()
        await run(cfg, pern())
        got = await rows(cfg.db_path, "SELECT * FROM books WHERE sequence_num = 13")
        assert [(b["title"], b["asin"], json.loads(b["alt_asins_json"])) for b in got] == [("Dragonseye", "US13", ["UK13"])]
        assert got[0]["match_confidence"] != "needs_review"
        assert len(await rows(cfg.db_path, "SELECT 1 FROM v_missing_books WHERE sequence_num = 13")) == 1


async def test_an_ignored_uk_title_stays_ignored(tmp_path: Path) -> None:
    cfg = settings(tmp_path, AUDIBLE_REGIONS="us,uk")
    await seed(cfg.db_path, "Anne McCaffrey", "Pern", [{"title": "Dragonseye", "sequence": "13", "asin": "US13"}],
               audible_series_asin="PERN")
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num, "
                           "asin, source_provider, ownership_status) SELECT 'uk', id, author_id, 'Red Star Rising', "
                           "'red star rising', '13', 13, 'UK13', 'audible', 'ignored' FROM series")
        await conn.commit()
    await run(cfg, pern())
    assert ("Red Star Rising", "ignored", "exact") in await books(cfg)


def test_ambiguous_or_unnumbered_listings_are_left_alone() -> None:
    def book(title: str, sold: str, **kw: Any) -> ProviderBook:
        return ProviderBook(title=title, source_provider="audible", asin=title, region="us",
                            sale_countries={"us": US, "uk": UK, "?": None}[sold], **kw)

    def titles(*items: tuple[ProviderBook, str | None]) -> list[str]:
        return [b.title for b, _ in link_regional_titles(list(items), "us")]

    # Two US books at one number: the UK one only joins the US book whose title it shares.
    assert titles((book("One", "us"), "1"), (book("Two", "us"), "1"), (book("Drei", "uk"), "1")) == ["One", "Two", "Drei"]
    assert titles((book("One", "us"), "1"), (book("Two", "us"), "1"), (book("Two: UK", "uk"), "1")) == ["One", "Two"]
    assert titles((book("One", "us"), None), (book("Uno", "uk"), None)) == ["One", "Uno"]
    assert titles((book("One", "us"), "1"), (book("Uno", "uk", edition_type="dramatized"), "1")) == ["One", "Uno"]
    assert titles((book("One", "us"), "1"), (book("Books 1-3", "uk"), "1")) == ["One", "Books 1-3"]
    # A US placeholder that isn't on sale doesn't replace a real UK book.
    assert titles((book("One", "us", release_date="2200-01-01"), "1"), (book("Uno", "uk"), "1")) == ["One", "Uno"]
    # No sales rights on record: never guessed.
    assert titles((book("One", "us"), "1"), (book("Uno", "?"), "1")) == ["One", "Uno"]
    assert titles((book("One", "?"), "1"), (book("Uno", "uk"), "1")) == ["One", "Uno"]
    # Two US editions of one book are still one book.
    assert titles((book("One", "us"), "1"), (book("One: A Novel", "us"), "1"), (book("Uno", "uk"), "1")) == [
        "One", "One: A Novel"]


def test_batch_lookups_ask_for_sales_rights() -> None:
    from backend.providers.audible import BATCH_RESPONSE_GROUPS, parse_product

    assert "customer_rights" in BATCH_RESPONSE_GROUPS
    assert parse_product({"asin": "A", "title": "T", "distribution_rights_region": ["GB"]}, "us").sale_countries == ["GB"]
    assert parse_product({"asin": "A", "title": "T"}, "us").sale_countries is None
