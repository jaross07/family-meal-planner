"""Usenet availability and send to SABnzbd (backend/availability.py; Phase 2, December 21, 2026)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

from backend.availability import (
    BookRef,
    build_query,
    fallback_query,
    main_title,
    RULES_VERSION,
    SWEEP_MARKER,
    looks_incomplete,
    match_releases,
    sweep_candidates,
    score_release,
    sweep_usenet,
)
from backend.db import open_db
from backend.health import run_health_checks
from backend.normalize import normalize_text
from backend.providers.prowlarr import Release, strip_api_key
from backend.providers.sabnzbd import job_name
from tests.test_login import ABSLogin, make_client, sign_in
from tests.test_session3 import rows, seed
from tests.test_session4 import M2M, make_settings

PROWLARR = "https://prowlarr.example"
SAB = "https://sab.example"
NZB = b'<?xml version="1.0"?><nzb xmlns="http://www.newzbin.com/DTD/2003/nzb"><file/></nzb>'


def usenet_settings(tmp_path: Path, **extra: Any) -> Any:
    values = dict(PROWLARR_URL=PROWLARR, PROWLARR_API_KEY="prowl-key", SABNZBD_URL=SAB,
                  SABNZBD_API_KEY="sab-key", SABNZBD_CATEGORY="audiobooks")
    return make_settings(tmp_path, **{**values, **extra})


def release(title: str, guid: str | None = None, protocol: str = "usenet", grabs: int = 5) -> dict[str, Any]:
    guid = guid or f"guid-{uuid.uuid4()}"
    return {"guid": guid, "title": title, "indexer": "NZBGeek", "indexerId": 7, "size": 412_000_000,
            "publishDate": "2026-11-01T00:00:00Z", "grabs": grabs, "protocol": protocol,
            "infoUrl": f"https://indexer.example/details/{guid}",
            "downloadUrl": f"{PROWLARR}/7/download?apikey=prowl-key&link=abc&file={guid}",
            "categories": [{"id": 3030, "name": "Audio/Audiobook"}]}


class Usenet(ABSLogin):
    """Sign-in mock plus Prowlarr and SABnzbd."""

    def __init__(self) -> None:
        super().__init__()
        self.results: dict[str, list[dict[str, Any]]] = {}
        self.searches: list[dict[str, list[str]]] = []
        self.search_status = 200
        self.downloads: list[str] = []
        self.nzb = NZB
        self.sab_added: list[httpx.Request] = []
        self.sab_answer: dict[str, Any] = {"status": True, "nzo_ids": ["SABnzbd_nzo_1"]}
        self.sab_cats = ["*", "audiobooks", "tv"]
        self.redirect_to_indexer = False
        self.sab_times_out = False
        self.indexer_requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "indexer.example":
            self.indexer_requests.append(request)
            return httpx.Response(200, content=self.nzb)
        if url.host == "prowlarr.example":
            assert request.headers.get("X-Api-Key") == "prowl-key" or url.path.endswith("/download")
            if url.path == "/api/v1/search":
                params = parse_qs(url.query.decode())
                self.searches.append(params)
                if self.search_status != 200:
                    return httpx.Response(self.search_status, text="indexer limit reached")
                return httpx.Response(200, json=self.results.get(params["query"][0], []))
            if url.path == "/api/v1/system/status":
                return httpx.Response(200, json={"version": "2.0.0"})
            if url.path == "/api/v1/indexer":
                return httpx.Response(200, json=[{"id": 7, "enable": True, "protocol": "usenet"},
                                                 {"id": 8, "enable": False, "protocol": "usenet"},
                                                 {"id": 9, "enable": True, "protocol": "torrent"}])
            if url.path.endswith("/download"):
                self.downloads.append(str(url))
                if self.redirect_to_indexer:
                    return httpx.Response(302, headers={"Location": "https://indexer.example/getnzb/abc"})
                return httpx.Response(200, content=self.nzb)
        if url.host == "sab.example" and url.path == "/api":
            params = dict(url.params)
            assert params["apikey"] == "sab-key"
            if params["mode"] == "get_cats":
                return httpx.Response(200, json={"categories": self.sab_cats})
            if params["mode"] == "addfile":
                self.sab_added.append(request)
                if self.sab_times_out:
                    raise httpx.ReadTimeout("no answer", request=request)
                return httpx.Response(200, json=self.sab_answer)
        return super().__call__(request)


async def wanted_library(cfg: Any) -> dict[str, str]:
    """Cradle: book 1 owned, books 2 and 3 missing (released)."""
    ids = await seed(cfg.db_path, "Will Wight", "Cradle", [{"title": "Unsouled", "sequence": "1", "asin": "C1"}])
    async with open_db(cfg.db_path) as conn:
        for seq, title in (("2", "Soulsmith"), ("3", "Blackflame")):
            book_id = str(uuid.uuid4())
            ids[title] = book_id
            await conn.execute(
                """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                       asin, source_provider, ownership_status, release_status, release_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'audible', 'missing', 'released', '2017-01-01')""",
                (book_id, ids["series"], ids["author"], title, normalize_text(title), seq, float(seq),
                 "B01SOULSM1" if title == "Soulsmith" else None))
        await conn.commit()
    return ids


# -- matching -----------------------------------------------------------------------------------


def test_release_matching_rules() -> None:
    book = BookRef("b", "Soulsmith", "Will Wight", "Cradle")
    assert score_release(book, "Will Wight - Cradle 02 - Soulsmith (2016) [M4B]") is not None
    assert score_release(book, "Will.Wight.Soulsmith.Unabridged.MP3") is not None
    assert score_release(book, "Cradle 2 - Soulsmith") is not None  # series name stands in for the author
    assert score_release(book, "Soulsmith") is None  # neither author nor series

    # The surname alone isn't the author: here it is the narrator, Michael Beck (live, 2026-12-26).
    beck = BookRef("r", "The Reckoning", "J. L. Beck", None)
    assert score_release(beck, "John.Grisham-The.Reckoning.Michael.Beck-PoF") is None
    assert score_release(beck, "J.L.Beck-The.Reckoning") is not None
    assert score_release(BookRef("q", "Loyalists", "Brian J. Nordon", "Quest Academy", sequence=6),
                         "Brian.J.Nordon-Quest.Academy.6-Loyalists") is not None
    # Translations are left out.
    envy = BookRef("e", "King of Envy", "Ana Huang", "Kings of Sin", sequence=5)
    assert score_release(envy, "Ana Huang - King of Envy (Kings of Sin 5) Ungekuerzt") is None
    assert score_release(envy, "Ana Huang - King of Envy (Kings of Sin 5) Unabridged") is not None
    assert score_release(envy, "Ana Huang - King of Envy [German]") is None
    assert score_release(envy, "Ana Huang - King of Envy - German Edition") is None
    # A language name that is a name: the author's, or a narrator's in the middle of the name.
    searcher = BookRef("t", "The Searcher", "Tana French", None)
    assert score_release(searcher, "Tana French - The Searcher [m4b]") is not None
    assert score_release(envy, "Ana Huang - King of Envy - read by Dawn French - m4b") is not None
    assert score_release(envy, "Ana.Huang-King.of.Envy.Dawn.French") is not None  # narrator last

    # From the review of 2026-12-27.
    zahn = BookRef("z", "Star Wars: Heir to the Empire", "Timothy Zahn", "Star Wars: Legends", sequence=1)
    assert score_release(zahn, "Timothy Zahn - Star Wars - Dark Force Rising [m4b]") is None
    assert score_release(zahn, "Timothy Zahn - Star Wars - Heir to the Empire [m4b]") is not None
    thrawn = BookRef("z", "Star Wars: Heir to the Empire", "Timothy Zahn", "The Thrawn Trilogy", sequence=1)
    assert score_release(thrawn, "Timothy Zahn - Star Wars - Dark Force Rising [m4b]") is None
    hunter = BookRef("p", "The Primal Hunter 9: A LitRPG Adventure", "Zogarth", "The Primal Hunter", sequence=9)
    assert score_release(hunter, "Zogarth - The Primal Hunter 09 [m4b]") is not None
    hwfwm = BookRef("h", "He Who Fights with Monsters, Book 2", "Shirtaloon", "He Who Fights with Monsters", sequence=2)
    assert score_release(hwfwm, "Shirtaloon - He Who Fights with Monsters 2 [m4b]") is not None
    assert score_release(hwfwm, "Shirtaloon - He Who Fights with Monsters 3 [m4b]") is None
    assert score_release(BookRef("u", "Unsouled: Cradle, Book 1", "Will Wight", "Cradle", sequence=1),
                         "Will Wight - Unsouled (Unabridged) 64 kbps") is not None
    assert score_release(BookRef("l", "Elantris", "Brandon Sanderson", None), "[Audiobook] Sanderson - Elantris") is not None
    assert score_release(BookRef("s", "Soulsmith", "Will Wight", "Cradle", sequence=2),
                         "Will Wight - Cradle 2 - Soulsmith (Graphic Audio)") is None  # a dramatization
    assert score_release(BookRef("t", "The Book Thief", "Markus Zusak", None), "Markus Zusak - Thief") is None

    # One file of a post, or a single track, is not the book (live, 2026-12-27).
    voyager = BookRef("v", "Voyager", "Diana Gabaldon", "Outlander", sequence=3)
    posts = [Release("t", 'Series - yEnc "Diana Gabaldon - (Outlander 3) Voyager - D26.09-20.mp3"', "x", 1, 10_623_340, None, 1, None, None, "usenet", []),
             Release("p", 'Diana Gabaldon (Outlander 03)"Voyager.par2"', "x", 1, 67_402_400, None, 1, None, None, "usenet", []),
             Release("w", "Diana Gabaldon - Outlander 03 - Voyager [m4b]", "x", 1, 1_500_000_000, None, 1, None, None, "usenet", []),
             Release("s", "Diana Gabaldon - Outlander 03 - Voyager sample", "x", 1, 9_000_000, None, 1, None, None, "usenet", [])]
    assert [r.guid for r, _ in match_releases(voyager, posts)] == ["w"]

    # Far too small for the book's length: still listed, but last and flagged.
    assert looks_incomplete(74_000_000, 2700) and not looks_incomplete(900_000_000, 2700)
    assert not looks_incomplete(74_000_000, None) and not looks_incomplete(None, 2700)
    echo = BookRef("o", "An Echo in the Bone", "Diana Gabaldon", "Outlander", sequence=7, runtime_minutes=2700)
    pair = [Release("small", "Diana Gabaldon - Outlander 07 - An Echo in the Bone", "x", 1, 74_000_000, None, 50, None, None, "usenet", []),
            Release("full", "Diana Gabaldon - Outlander 07 - An Echo in the Bone", "x", 1, 1_400_000_000, None, 1, None, None, "usenet", [])]
    ranked = match_releases(echo, pair)
    assert [r.guid for r, _ in ranked] == ["full", "small"] and ranked[0][1] - ranked[1][1] >= 0.29
    assert score_release(book, "Will Wight - Unsouled") is None  # another book
    assert score_release(book, "Will Wight - Soulsmith (epub)") is None  # ebook
    assert score_release(book, "Will Wight - Soulsmith (Abridged)") is None
    assert score_release(book, "Will Wight - Soulsmith [GraphicAudio Dramatized]") is None  # other edition

    drama = BookRef("d", "Soulsmith", "Will Wight", "Cradle", "dramatized")
    plain, dramatized = score_release(drama, "Will Wight - Soulsmith"), score_release(drama, "Will Wight - Soulsmith GraphicAudio")
    assert plain is not None and dramatized is not None and dramatized > plain

    vol = BookRef("v", "The Wandering Inn, Volume 2", "Pirateaba", "The Wandering Inn")
    assert score_release(vol, "Pirateaba - The Wandering Inn Volume 2 [m4b]") is not None
    assert score_release(vol, "Pirateaba - The Wandering Inn Volume 3 [m4b]") is None
    carl = BookRef("c", "Carl's Doomsday Scenario", "Matt Dinniman", "Dungeon Crawler Carl")
    assert score_release(carl, "Matt Dinniman - Dungeon Crawler Carl 2 - Carls Doomsday Scenario") is not None

    # A book named after its series: the number in the release name must be its own.
    dcc = BookRef("d1", "Dungeon Crawler Carl", "Matt Dinniman", "Dungeon Crawler Carl", sequence=1.0)
    assert score_release(dcc, "Matt Dinniman - Dungeon Crawler Carl 01 [m4b]") is not None
    assert score_release(dcc, "Matt Dinniman - Dungeon Crawler Carl [m4b]") is not None
    assert score_release(dcc, "Matt Dinniman - Dungeon Crawler Carl 5 - The Butcher's Masquerade") is None
    assert score_release(dcc, "Matt Dinniman - Dungeon Crawler Carl (2020) 64kbps") is not None  # year, bitrate
    soul2 = BookRef("s2", "Soulsmith", "Will Wight", "Cradle", sequence=2.0)
    assert score_release(soul2, "Will Wight - Cradle Book 02 - Soulsmith") is not None
    assert score_release(soul2, "Will Wight - Cradle Book 5 - Soulsmith Omnibus Sampler") is None

    # Apostrophes: release names usually drop them.
    flame = BookRef("f", "Memory's Flame", "Will Wight", "Elder Empire")
    assert score_release(flame, "Will Wight - Memorys Flame [m4b]") is not None
    assert score_release(flame, "Will Wight - Memory's Flame") is not None
    assert build_query("Archmage's Ire", "Some Author") == "author archmages ire"
    # A "Volume N" subtitle is the book's position even without a sequence.
    vol6 = BookRef("t6", "Threads of Destiny: Volume 6", "Some Author", "Threads of Destiny")
    assert score_release(vol6, "Some Author - Threads of Destiny Volume 6 [m4b]") is not None
    assert score_release(vol6, "Some Author - Threads of Destiny Volume 2 [m4b]") is None
    assert score_release(vol6, "Some Author - Threads of Destiny 2") is None

    assert main_title("Roverpowered, Book 1: Ruff Start", "Roverpowered") == "Ruff Start"
    assert main_title("Mana Mirror: The First Gate", "Mana Mirror") == "The First Gate"
    assert main_title("The Primal Hunter 9: A LitRPG Adventure", "The Primal Hunter") == "The Primal Hunter 9"
    assert main_title("Heretical Oaths: Volume 1", "Heretical Oaths") == "Heretical Oaths"
    assert main_title("The Handmaid's Tale: Special Edition", "The Handmaid's Tale") == "The Handmaid's Tale"
    assert main_title("Dungeon Crawler Carl: A LitRPG/Gamelit Adventure", "Dungeon Crawler Carl") == "Dungeon Crawler Carl"
    assert main_title("Cradle, Book 3: Blackflame", "Cradle") == "Blackflame"
    fw2 = BookRef("fw2", "Fourth Wing (Part 2 of 2) (Dramatized Adaptation)", "Rebecca Yarros", "The Empyrean",
                  "dramatized", sequence=1.0)
    right = score_release(fw2, "Rebecca Yarros - Fourth Wing (Part 2 of 2) [Dramatized Adaptation] m4b")
    whole = score_release(fw2, "Rebecca Yarros - Fourth Wing [GraphicAudio] m4b")
    assert right is not None and whole is not None and right > whole
    assert score_release(fw2, "Rebecca Yarros - Fourth Wing (Part 1 of 2) [Dramatized Adaptation] m4b") is None
    yo = BookRef("yo", "Super Powereds: Year One (2 of 3) [Dramatized Adaptation]", "Drew Hayes", "Super Powereds",
                 "dramatized", sequence=1.0)
    assert score_release(yo, "Drew Hayes - Super Powereds Year One 2 of 3 GraphicAudio") is not None
    assert score_release(yo, "Drew Hayes - Super Powereds Year One 1 of 3 GraphicAudio") is None
    assert main_title("Forbidden Desires: The Complete Series", "Forbidden Desires") == "Forbidden Desires"
    assert main_title("Super Powereds: Year One (2 of 3) [Dramatized Adaptation]", "Super Powereds") == "Year One"
    assert fallback_query("Couriers Outbound", "The Wandering Inn") == "the wandering inn couriers outbound"
    assert fallback_query("Dungeon Crawler Carl", "Dungeon Crawler Carl") is None
    inn = BookRef("i", "Couriers Outbound", "pirateaba", "The Wandering Inn", sequence=19.0)
    assert score_release(inn, "The.Wandering.Inn.Book.19-Couriers.Outbound") is not None

    assert main_title("Unsouled: Cradle, Book 1") == "Unsouled"
    assert main_title("Magician: Apprentice") == "Magician: Apprentice"  # short main part keeps its subtitle
    assert main_title("Crex: A Sci-fi Alien Abduction Romance", "Captured by Aliens") == "Crex"  # tagline goes
    assert main_title("Yce: A Sci-fi Alien Abduction Romance") == "Yce"
    assert main_title("Soulsmith: Cradle") == "Soulsmith: Cradle"
    assert main_title("Soulsmith: Cradle", "Cradle") == "Soulsmith"
    assert main_title("Iron Prince: A Progression Fantasy") == "Iron Prince"
    assert main_title("Iron Flame (Dramatized Adaptation)") == "Iron Flame"
    assert build_query("Unsouled: Cradle, Book 1", "Will Wight") == "wight unsouled"
    assert build_query("Book", "J.R.R. Tolkien Jr.") == "tolkien book"

    rels = [Release("a", "Will Wight - Soulsmith", "x", 1, 400_000_000, "2025-01-01", 1, None, None, "usenet", []),
            Release("b", "Will Wight - Cradle 2 - Soulsmith [m4b]", "x", 1, 400_000_000, "2025-01-01", 9, None, None, "usenet", []),
            Release("a", "Will Wight - Soulsmith", "y", 1, 400_000_000, "2025-01-01", 1, None, None, "usenet", []),
            Release("c", "Something else", "x", 1, 400_000_000, None, 1, None, None, "usenet", [])]
    assert [r.guid for r, _ in match_releases(book, rels)] == ["b", "a"]

    # Books (7000) is searched too, but only a release whose name says it's audio is kept from it.
    books = [Release("e", "Will Wight - Soulsmith", "x", 1, 400_000_000, None, 1, None, None, "usenet", [7000, 7020]),
             Release("f", "Will Wight - Soulsmith (Unabridged)", "x", 1, 400_000_000, None, 1, None, None, "usenet", [7000]),
             Release("g", "Will Wight - Soulsmith", "x", 1, 400_000_000, None, 1, None, None, "usenet", [7000, 3030]),
             Release("h", "Will Wight - Soulsmith", "x", 1, 400_000_000, None, 1, None, None, "usenet", [100042])]
    assert sorted(r.guid for r, _ in match_releases(book, books)) == ["f", "g", "h"]

    assert strip_api_key(f"{PROWLARR}/7/download?apikey=k&link=abc") == f"{PROWLARR}/7/download?link=abc"

    # The seedbox organizer reads "[ASIN]" from the download folder's name; a bad ASIN is left out.
    assert job_name("Will Wight - Soulsmith", "b01soulsm1") == "Will Wight - Soulsmith [B01SOULSM1]"
    assert job_name("A.G. Wilde - Crex: A Romance", None) == "A.G. Wilde - Crex A Romance"
    assert job_name("Will Wight - Soulsmith", "C1") == "Will Wight - Soulsmith"
    assert job_name("x" * 200, "B01SOULSM1").endswith("x [B01SOULSM1]") and len(job_name("x" * 200, "B01SOULSM1")) == 150


# -- on-demand check and send -------------------------------------------------------------------


async def test_check_and_send_admins_only(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await wanted_library(cfg)
    upstream = Usenet()
    upstream.results["wight soulsmith"] = [
        release("Will Wight - Cradle 02 - Soulsmith [M4B]", "g-good", grabs=40),
        release("Will Wight - Soulsmith (epub)", "g-ebook"),
        release("Will Wight - Soulsmith", "g-torrent", protocol="torrent"),
    ]
    _, kid = await make_client(cfg, upstream)
    _, justin = await make_client(cfg, upstream)
    async with kid, justin:
        assert (await sign_in(kid, "kid", "pw-kid")).status_code == 200
        assert (await sign_in(justin, "Justin", "pw-justin")).status_code == 200

        status = (await kid.get("/api/availability/status")).json()["usenet"]
        assert status["search_configured"] and status["send_configured"] and not status["can_send"]
        assert status["wanted"] == 2 and status["checked"] == 0
        assert (await justin.get("/api/availability/status")).json()["usenet"]["can_send"]

        # Anyone signed in can check a book now.
        resp = await kid.post(f"/api/books/{ids['Soulsmith']}/usenet/search")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["checks"]["usenet"]["status"] == "found" and body["checks"]["usenet"]["result_count"] == 2
        assert [h["guid"] for h in body["hits"]] == ["g-good"]
        assert "download_url" not in body["hits"][0]
        params = upstream.searches[0]
        assert params["indexerIds"] == ["7"]  # by id: Prowlarr 2.7 finds nothing for -2
        assert params["categories"] == ["3030", "7000"]  # Audiobook and Books
        stored = await rows(cfg.db_path, "SELECT download_url FROM availability_hits")
        assert "apikey" not in stored[0]["download_url"]

        missing = {b["id"]: b for b in (await kid.get("/api/books/missing")).json()}
        assert missing[ids["Soulsmith"]]["usenet_matches"] == 1 and missing[ids["Blackflame"]]["usenet_matches"] is None
        only = (await kid.get("/api/books/missing", params={"usenet_only": "true"})).json()
        assert [b["id"] for b in only] == [ids["Soulsmith"]]

        # Only admins send.
        resp = await kid.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g-good"})
        assert resp.status_code == 403 and not upstream.sab_added
        resp = await justin.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g-nope"})
        assert resp.status_code == 404
        resp = await justin.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g-good"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["marked_acquiring"] and resp.json()["client_job_id"] == "SABnzbd_nzo_1"
        # A book that reached the library can't be sent.
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE books SET ownership_status = 'owned' WHERE id = ?", (ids["Soulsmith"],))
            await conn.commit()
        resp = await justin.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g-good"})
        assert resp.status_code == 409 and "already in the library" in resp.json()["detail"]
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE books SET ownership_status = 'pending_ingest' WHERE id = ?", (ids["Soulsmith"],))
            await conn.commit()
        # A second click on the same release doesn't queue it twice.
        resp = await justin.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g-good"})
        assert resp.status_code == 409 and "already sent" in resp.json()["detail"] and len(upstream.sab_added) == 1

    assert "apikey=prowl-key" in upstream.downloads[0]
    sent = upstream.sab_added[0]
    assert sent.url.params["cat"] == "audiobooks" and sent.url.params["nzbname"] == "Will Wight - Soulsmith [B01SOULSM1]"
    assert NZB in sent.content and b'filename="Will Wight - Soulsmith [B01SOULSM1].nzb"' in sent.content
    book = (await rows(cfg.db_path, "SELECT ownership_status FROM books WHERE id = ?", (ids["Soulsmith"],)))[0]
    assert book["ownership_status"] == "pending_ingest"
    sends = await rows(cfg.db_path, "SELECT status, sent_by, client_job_id FROM availability_sends")
    assert sends == [{"status": "sent", "sent_by": "Justin", "client_job_id": "SABnzbd_nzo_1"}]
    audit = await rows(cfg.db_path, "SELECT field, actor FROM override_audit WHERE entity_id = ? ORDER BY id",
                       (ids["Soulsmith"],))
    assert [a["field"] for a in audit] == ["usenet_send", "ownership_status"]


async def test_failed_sends_are_recorded_and_the_key_never_leaks(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Usenet()
    upstream.results["wight soulsmith"] = [release("Will Wight - Soulsmith", "g1")]
    upstream.sab_answer = {"status": False, "error": "API Key Incorrect"}
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.post(f"/api/books/{ids['Soulsmith']}/usenet/search", headers=M2M)).status_code == 200
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g1"}, headers=M2M)
        assert resp.status_code == 502 and "API Key Incorrect" in resp.json()["detail"]
        assert "sab-key" not in resp.text

        upstream.sab_answer = {"status": True, "nzo_ids": ["n2"]}
        upstream.nzb = b"<html>Daily download limit reached</html>"
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g1"}, headers=M2M)
        assert resp.status_code == 502 and "NZB" in resp.json()["detail"]
        assert "prowl-key" not in resp.text

        avail = (await client.get(f"/api/books/{ids['Soulsmith']}/availability", headers=M2M)).json()
        assert [s["status"] for s in avail["sends"]] == ["failed", "failed"]

        # Prowlarr redirecting to the indexer: the Prowlarr key must not follow.
        upstream.nzb = NZB
        upstream.redirect_to_indexer = True
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g1"}, headers=M2M)
        assert resp.status_code == 200, resp.text
        leaked = upstream.indexer_requests[0]
        assert "prowl-key" not in str(leaked.url) and "x-api-key" not in leaked.headers
    assert len(upstream.sab_added) == 2  # the refused one and the one that worked; the bad NZB never got there


async def test_send_without_an_answer_counts_as_sent(tmp_path: Path) -> None:
    """SABnzbd took the upload but didn't answer: the job may be queued, so a second press must not
    download it twice (review, 2026-12-27)."""
    cfg = usenet_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Usenet()
    upstream.results["wight soulsmith"] = [release("Will Wight - Soulsmith", "g1")]
    upstream.sab_times_out = True
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.post(f"/api/books/{ids['Soulsmith']}/usenet/search", headers=M2M)).status_code == 200
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g1"}, headers=M2M)
        assert resp.status_code == 200 and "look in SABnzbd" in resp.json()["warning"]
        again = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "g1"}, headers=M2M)
        assert again.status_code == 409
    assert len(upstream.sab_added) == 1


async def test_whole_book_for_one_part_is_sent_without_the_parts_asin(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path)
    ids = await wanted_library(cfg)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE books SET title = 'Soulsmith (Part 2 of 2)', normalized_title = 'soulsmith part 2 of 2' "
                           "WHERE id = ?", (ids["Soulsmith"],))
        await conn.commit()
    upstream = Usenet()
    upstream.results["wight soulsmith"] = [release("Will Wight - Soulsmith [m4b]", "whole")]
    _, client = await make_client(cfg, upstream)
    async with client:
        assert (await client.post(f"/api/books/{ids['Soulsmith']}/usenet/search", headers=M2M)).status_code == 200
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/send", json={"guid": "whole"}, headers=M2M)
        assert resp.status_code == 200, resp.text
    assert "B01SOULSM1" not in upstream.sab_added[0].url.params["nzbname"]


async def test_not_configured(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await wanted_library(cfg)
    _, client = await make_client(cfg, Usenet())
    async with client:
        status = (await client.get("/api/availability/status", headers=M2M)).json()["usenet"]
        assert not status["search_configured"] and not status["can_send"]
        resp = await client.post(f"/api/books/{ids['Soulsmith']}/usenet/search", headers=M2M)
        assert resp.status_code == 503
    assert (await sweep_usenet(cfg.db_path, cfg)).skipped


# -- nightly sweep ------------------------------------------------------------------------------


async def _due(cfg: Any) -> list[BookRef]:
    async with open_db(cfg.db_path) as conn:
        return await sweep_candidates(conn, "usenet", cfg.USENET_RECHECK_DAYS, 10, rules_version=RULES_VERSION)


async def test_sweep_order_limit_and_recheck(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path, USENET_SWEEP_PER_NIGHT=1)
    ids = await wanted_library(cfg)
    upstream = Usenet()
    upstream.results["wight blackflame"] = [release("Will Wight - Cradle 3 - Blackflame", "g-bf")]
    transport = httpx.MockTransport(upstream)
    sleeps: list[float] = []

    async def no_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async with open_db(cfg.db_path) as conn:  # Soulsmith was checked yesterday
        await conn.execute("INSERT INTO availability_checks (book_id, source, checked_at, status, rules_version) "
                           "VALUES (?, 'usenet', datetime('now', '-1 day'), 'none', ?)", (ids["Soulsmith"], RULES_VERSION))
        await conn.commit()
    first = await sweep_usenet(cfg.db_path, cfg, transport=transport, sleep=no_sleep)
    assert not (Path(cfg.db_path).parent / SWEEP_MARKER).exists()  # removed when the sweep ends
    assert first.searched == 1 and first.found == 1 and first.found_titles == ["Blackflame"]
    assert [s["query"] for s in upstream.searches] == [["wight blackflame"]]

    # Both checked within USENET_RECHECK_DAYS: nothing to do.
    cfg2 = cfg.model_copy(update={"USENET_SWEEP_PER_NIGHT": 10})
    assert (await sweep_usenet(cfg2.db_path, cfg2, transport=transport, sleep=no_sleep)).searched == 0

    # A search from older matching rules is due again at once, found or not (a wrong match may stand).
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE availability_checks SET rules_version = 0")
        await conn.commit()
        due = await sweep_candidates(conn, "usenet", 7, 10, rules_version=RULES_VERSION)
        assert [b.title for b in due] == ["Blackflame", "Soulsmith"]  # an old find goes first
        # ...even ahead of a book never searched (2026-12-28: 15 old finds waited behind ~450 new ones).
        saved = await (await conn.execute("SELECT * FROM availability_checks WHERE book_id = ?", (ids["Soulsmith"],))).fetchone()
        await conn.execute("DELETE FROM availability_checks WHERE book_id = ?", (ids["Soulsmith"],))
        due = await sweep_candidates(conn, "usenet", 7, 10, rules_version=RULES_VERSION)
        assert [b.title for b in due] == ["Blackflame", "Soulsmith"]
        await conn.execute(f"INSERT INTO availability_checks ({', '.join(saved.keys())}) VALUES ({', '.join('?' * len(saved))})",
                           tuple(saved))
        # A stricter rule (no widening since version 1) rechecks only the find.
        await conn.execute("UPDATE availability_checks SET rules_version = 1")
        due = await sweep_candidates(conn, "usenet", 7, 10, rules_version=RULES_VERSION)
        assert [b.title for b in due] == ["Blackflame"]
        assert await sweep_candidates(conn, "usenet", 7, 10) == []  # MyAnonamouse: no rules recheck
        await conn.execute("UPDATE availability_checks SET rules_version = ?", (RULES_VERSION,))
        await conn.commit()

    # A week later both are due again; oldest first, spaced out.
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE availability_checks SET checked_at = datetime(checked_at, '-8 days')")
        await conn.commit()
    upstream.searches.clear()
    ebook = {**release("Will Wight - Soulsmith", "g-ebook"), "categories": [{"id": 7020, "name": "Books/EBook"}]}
    upstream.results["wight soulsmith"] = [ebook]
    again = await sweep_usenet(cfg2.db_path, cfg2, transport=transport, sleep=no_sleep)
    # Soulsmith finds only an ebook by author (from Books), so it is tried once more by series.
    assert [s["query"][0] for s in upstream.searches] == ["wight soulsmith", "cradle soulsmith", "wight blackflame"]
    assert again.searched == 2 and len(sleeps) == 1

    # A library sync removes a book while the sweep is on its way: the sweep goes on.
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE availability_checks SET checked_at = datetime(checked_at, '-8 days')")
        await conn.commit()
    order = await _due(cfg2)
    assert len(order) == 2
    gone = order[1].id  # removed after the first search, before its own

    async def delete_next(seconds: float) -> None:
        async with open_db(cfg.db_path) as other:
            await other.execute("DELETE FROM availability_checks WHERE book_id = ?", (gone,))
            await other.execute("DELETE FROM availability_hits WHERE book_id = ?", (gone,))
            await other.execute("DELETE FROM books WHERE id = ?", (gone,))
            await other.commit()

    last = await sweep_usenet(cfg2.db_path, cfg2, transport=transport, sleep=delete_next)
    assert last.errors == 0 and last.searched == 1


async def test_sweep_stops_on_repeated_errors_and_keeps_old_hits(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path)
    ids = await wanted_library(cfg)
    upstream = Usenet()
    upstream.results["wight soulsmith"] = [release("Will Wight - Soulsmith", "g1")]
    transport = httpx.MockTransport(upstream)

    async def no_sleep(_: float) -> None:
        return None

    await sweep_usenet(cfg.db_path, cfg, transport=transport, sleep=no_sleep)
    async with open_db(cfg.db_path) as conn:
        await conn.execute("UPDATE availability_checks SET checked_at = datetime(checked_at, '-8 days')")
        # a third wanted book, so three errors in a row stop the sweep before it
        await conn.execute(
            """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                   source_provider, ownership_status, release_status, release_date)
               VALUES ('b4', ?, ?, 'Skysworn', 'skysworn', '4', 4, 'audible', 'missing', 'released', '2017-06-01')""",
            (ids["series"], ids["author"]))
        await conn.execute(
            """INSERT INTO books (id, series_id, author_id, title, normalized_title, sequence, sequence_num,
                   source_provider, ownership_status, release_status, release_date)
               VALUES ('b5', ?, ?, 'Ghostwater', 'ghostwater', '5', 5, 'audible', 'missing', 'released', '2018-01-01')""",
            (ids["series"], ids["author"]))
        await conn.commit()
    upstream.search_status = 429
    order = [b.title for b in await _candidates(cfg)]
    result = await sweep_usenet(cfg.db_path, cfg.model_copy(update={"PROWLARR_URL": PROWLARR}),
                                transport=httpx.MockTransport(upstream), sleep=no_sleep)
    assert result.errors == 3 and result.searched == 3 and result.stopped_early
    # Failed checks stay due: the next night starts with them, not a week later.
    after = [b.title for b in await _candidates(cfg)]
    assert len(order) == 4 and sorted(after[:3]) == sorted(order[:3]) and after[3] == order[3]
    soul = (await rows(cfg.db_path, "SELECT status, match_count FROM availability_checks WHERE book_id = ?",
                       (ids["Soulsmith"],)))[0]
    assert soul == {"status": "error", "match_count": 1}
    assert len(await rows(cfg.db_path, "SELECT * FROM availability_hits WHERE book_id = ?", (ids["Soulsmith"],))) == 1
    upstream.search_status = 200
    again = await sweep_usenet(cfg.db_path, cfg, transport=httpx.MockTransport(upstream), sleep=no_sleep)
    assert again.searched == 4 and again.errors == 0


async def _candidates(cfg: Any) -> list[Any]:
    from backend.availability import sweep_candidates

    async with open_db(cfg.db_path) as conn:
        return await sweep_candidates(conn, "usenet", cfg.USENET_RECHECK_DAYS, 50)


async def test_health_probes_prowlarr_and_sabnzbd(tmp_path: Path) -> None:
    cfg = usenet_settings(tmp_path, SABNZBD_CATEGORY="books")
    upstream = Usenet()
    results = {r.provider_name: r for r in await run_health_checks(
        db_path=cfg.db_path, settings=cfg, transport=httpx.MockTransport(upstream), persist=False)}
    assert results["prowlarr"].status == "healthy" and results["prowlarr"].details["usenet_indexers"] == 1
    assert results["sabnzbd"].status == "broken" and "books" in (results["sabnzbd"].error_message or "")
    assert "sab-key" not in (results["sabnzbd"].error_message or "")
