"""Removal list (backend/removals.py, backend/api/removals.py; December 20, 2026)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx

import backend.removals as removals_mod
from backend.db import open_db
from tests.test_login import ABSLogin, make_client, sign_in
from tests.test_phase1_5 import FakeABS, abs_settings, sync
from tests.test_session3 import rows, seed
from tests.test_session4 import M2M, make_settings

NOW_MS = int(time.time() * 1000)


class ABSWithLibrary(ABSLogin):
    """Sign-in mock plus the admin user list, per-user progress and item deletes."""

    def __init__(self) -> None:
        super().__init__()
        self.progress: dict[str, list[dict[str, Any]]] = {"usr-admin": [], "usr-kid": []}
        self.deleted: list[tuple[str, str | None]] = []
        self.delete_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/users":
            return httpx.Response(200, json={"users": [
                {"id": "usr-admin", "username": "Justin", "type": "root", "isActive": True},
                {"id": "usr-kid", "username": "Kid", "type": "user", "isActive": True}]})
        if path.startswith("/api/users/") and request.method == "GET":
            uid = path.rsplit("/", 1)[1]
            if uid in self.progress:
                name = "Justin" if uid == "usr-admin" else "Kid"
                return httpx.Response(200, json={"id": uid, "username": name, "type": "user", "isActive": True,
                                                 "mediaProgress": self.progress[uid]})
        if path.startswith("/api/items/") and request.method == "DELETE":
            self.deleted.append((path.rsplit("/", 1)[1], request.url.params.get("hard")))
            return httpx.Response(self.delete_status, json={})
        return super().__call__(request)


async def library(cfg: Any) -> dict[str, str]:
    """A three-book series on the server, with item sizes."""
    ids = await seed(cfg.db_path, "Ann Author", "The Saga", [
        {"title": "Book One", "sequence": "1", "asin": "B1"},
        {"title": "Book Two", "sequence": "2", "asin": "B2"},
        {"title": "Book Three", "sequence": "3", "asin": "B3"},
    ])
    async with open_db(cfg.db_path) as conn:
        for title in ("Book One", "Book Two", "Book Three"):
            cur = await conn.execute("SELECT abs_item_id FROM books WHERE id = ?", (ids[title],))
            item = (await cur.fetchone())["abs_item_id"]
            await conn.execute("INSERT INTO owned_items (abs_item_id, title, author_name, series_name, rel_path, "
                               "size_bytes) VALUES (?, ?, 'Ann Author', 'The Saga', ?, 500000000)",
                               (item, title, f"Ann Author/The Saga/{title}"))
            ids[f"item:{title}"] = item
        await conn.commit()
    removals_mod._last_progress_refresh = 0.0
    removals_mod._last_progress_failure = 0.0
    return ids


async def test_anyone_marks_everyone_sees_only_admins_decide(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await library(cfg)
    upstream = ABSWithLibrary()
    _, kid = await make_client(cfg, upstream)
    _, justin = await make_client(cfg, upstream)
    async with kid, justin:
        assert (await sign_in(kid, "kid", "pw-kid")).status_code == 200
        assert (await sign_in(justin, "Justin", "pw-justin")).status_code == 200

        resp = await kid.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"], "note": "done with it"})
        assert resp.status_code == 201
        req_id = resp.json()["id"]
        # One open mark per book.
        again = await justin.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"]})
        assert again.status_code == 409 and "Kid" in again.json()["detail"]

        listed = (await justin.get("/api/removals")).json()
        assert listed["open_count"] == 1 and listed["open_bytes"] == 500000000
        entry = listed["requests"][0]
        assert (entry["title"], entry["requested_by"], entry["note"], entry["mine"]) == ("Book One", "Kid", "done with it", False)
        assert entry["items"][0]["abs_link"] == f"https://abs.example/item/{ids['item:Book One']}"
        assert (await kid.get("/api/dashboard/stats")).json()["removals_open"] == 1

        # Someone else can still want it; the person who asked can't.
        assert (await justin.put(f"/api/removals/{req_id}/still-want", json={"wanted": True})).status_code == 200
        assert (await kid.put(f"/api/removals/{req_id}/still-want", json={"wanted": True})).status_code == 409
        entry = (await kid.get("/api/removals")).json()["requests"][0]
        assert [o["username"] for o in entry["still_wanted_by"]] == ["Justin"] and entry["warning"] and entry["mine"]

        # Only admins decide or delete.
        assert (await kid.post(f"/api/removals/{req_id}/decide", json={"decision": "kept"})).status_code == 403
        assert (await kid.post(f"/api/removals/{req_id}/delete", json={"abs_item_ids": ["x"]})).status_code == 403
        assert (await justin.post(f"/api/removals/{req_id}/decide", json={"decision": "kept"})).status_code == 200
        kept = (await kid.get("/api/removals")).json()
        assert kept["open_count"] == 0 and kept["requests"][0]["status"] == "kept"
        assert (await rows(cfg.db_path, "SELECT ownership_status FROM books WHERE id = ?", (ids["Book One"],)))[0][
            "ownership_status"] == "owned"


async def test_withdraw_own_mark_only(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await library(cfg)
    upstream = ABSWithLibrary()
    _, kid = await make_client(cfg, upstream)
    _, justin = await make_client(cfg, upstream)
    async with kid, justin:
        await sign_in(kid, "kid", "pw-kid")
        await sign_in(justin, "Justin", "pw-justin")
        req_id = (await justin.post("/api/removals", json={"kind": "book", "book_id": ids["Book Two"]})).json()["id"]
        assert (await kid.delete(f"/api/removals/{req_id}")).status_code == 403
        assert (await justin.delete(f"/api/removals/{req_id}")).status_code == 200
        assert (await justin.get("/api/removals")).json()["requests"] == []
        # A missing book can't be marked: it isn't on the server.
        async with open_db(cfg.db_path) as conn:
            await conn.execute("UPDATE books SET ownership_status = 'missing' WHERE id = ?", (ids["Book Three"],))
            await conn.commit()
        resp = await kid.post("/api/removals", json={"kind": "book", "book_id": ids["Book Three"]})
        assert resp.status_code == 409


async def test_listening_by_others_warns(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await library(cfg)
    upstream = ABSWithLibrary()
    # Justin is part way through book 2 of the series; Kid finished book 1 long ago.
    upstream.progress["usr-admin"] = [{"libraryItemId": ids["item:Book Two"], "progress": 0.45, "isFinished": False,
                                       "lastUpdate": NOW_MS - 86400000}]
    upstream.progress["usr-kid"] = [{"libraryItemId": ids["item:Book One"], "progress": 1, "isFinished": True,
                                     "lastUpdate": NOW_MS - 400 * 86400000}]
    _, kid = await make_client(cfg, upstream)
    async with kid:
        await sign_in(kid, "kid", "pw-kid")
        await kid.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"]})
        entry = (await kid.get("/api/removals")).json()["requests"][0]
        by_user = {(r["username"], r["title"]): r for r in entry["listening"]}
        assert by_user[("Kid", "Book One")]["is_finished"] and by_user[("Kid", "Book One")]["on_request"]
        justin = by_user[("Justin", "Book Two")]
        assert justin["in_progress"] and justin["recent"] and not justin["on_request"]
        assert entry["warning"]  # someone else is listening to the series


async def test_delete_series_from_server(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await library(cfg)
    upstream = ABSWithLibrary()
    _, justin = await make_client(cfg, upstream)
    async with justin:
        await sign_in(justin, "Justin", "pw-justin")
        req_id = (await justin.post("/api/removals", json={"kind": "series", "series_id": ids["series"]})).json()["id"]
        # A book of a series already on the list can't be marked on its own.
        assert (await justin.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"]})).status_code == 409
        entry = (await justin.get("/api/removals")).json()["requests"][0]
        assert [i["title"] for i in entry["items"]] == ["Book One", "Book Two", "Book Three"]
        assert entry["size_bytes"] == 1500000000

        # The confirm step must name exactly what will be deleted.
        resp = await justin.post(f"/api/removals/{req_id}/delete", json={"abs_item_ids": [ids["item:Book One"]]})
        assert resp.status_code == 409 and upstream.deleted == []

        items = [i["abs_item_id"] for i in entry["items"]]
        resp = await justin.post(f"/api/removals/{req_id}/delete", json={"abs_item_ids": items})
        assert resp.status_code == 200 and resp.json() == {"id": req_id, "deleted": 3, "failed": [], "status": "removed"}
        assert sorted(upstream.deleted) == sorted((i, "1") for i in items)

    books = await rows(cfg.db_path, "SELECT ownership_status, abs_item_id FROM books WHERE series_id = ?", (ids["series"],))
    assert books and all(b["ownership_status"] == "ignored" and b["abs_item_id"] is None for b in books)
    assert (await rows(cfg.db_path, "SELECT count(*) AS n FROM owned_items"))[0]["n"] == 0
    assert (await rows(cfg.db_path, "SELECT tracking_mode FROM series WHERE id = ?", (ids["series"],)))[0][
        "tracking_mode"] == "ignored"
    req = (await rows(cfg.db_path, "SELECT status, decided_by, items_json FROM removal_requests"))[0]
    assert req["status"] == "removed" and req["decided_by"] == "Justin" and "Book Two" in req["items_json"]


async def test_deleting_a_series_closes_a_marked_book_inside_it(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await library(cfg)
    _, client = await make_client(cfg, ABSWithLibrary())
    async with client:
        book_req = (await client.post("/api/removals", json={"kind": "book", "book_id": ids["Book Two"]},
                                      headers=M2M)).json()["id"]
        series_req = (await client.post("/api/removals", json={"kind": "series", "series_id": ids["series"]},
                                        headers=M2M)).json()["id"]
        listed = (await client.get("/api/removals", headers=M2M)).json()["requests"]
        items = [i["abs_item_id"] for i in next(r for r in listed if r["id"] == series_req)["items"]]
        resp = await client.post(f"/api/removals/{series_req}/delete", json={"abs_item_ids": items}, headers=M2M)
        assert resp.json()["status"] == "removed"
        listed = (await client.get("/api/removals", headers=M2M)).json()
    assert listed["open_count"] == 0
    statuses = {r["id"]: r["status"] for r in listed["requests"]}
    assert statuses == {book_req: "removed", series_req: "removed"}


async def test_list_does_not_wait_on_abs_again_after_a_failure(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    await library(cfg)
    upstream = ABSWithLibrary()
    calls: list[str] = []

    def down(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.startswith("/api/users"):
            return httpx.Response(502)
        return upstream(request)

    _, client = await make_client(cfg, down)  # type: ignore[arg-type]
    async with client:
        assert (await client.get("/api/removals", headers=M2M)).json()["listening_fresh"] is False
        assert (await client.get("/api/removals", headers=M2M)).json()["listening_fresh"] is False
    assert calls.count("/api/users") == 1


async def test_failed_delete_keeps_the_request_open(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await library(cfg)
    upstream = ABSWithLibrary()
    upstream.delete_status = 403
    _, client = await make_client(cfg, upstream)
    async with client:
        req_id = (await client.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"]},
                                    headers=M2M)).json()["id"]
        resp = await client.post(f"/api/removals/{req_id}/delete", json={"abs_item_ids": [ids["item:Book One"]]},
                                 headers=M2M)
        assert resp.json()["status"] == "open" and resp.json()["failed"][0]["title"] == "Book One"
    assert (await rows(cfg.db_path, "SELECT ownership_status FROM books WHERE id = ?", (ids["Book One"],)))[0][
        "ownership_status"] == "owned"


async def test_decide_removed_stops_tracking_the_series(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path)
    ids = await library(cfg)
    _, client = await make_client(cfg, ABSWithLibrary())
    async with client:
        req_id = (await client.post("/api/removals", json={"kind": "series", "series_id": ids["series"]},
                                    headers=M2M)).json()["id"]
        resp = await client.post(f"/api/removals/{req_id}/decide", json={"decision": "removed"}, headers=M2M)
        assert resp.status_code == 200
    assert (await rows(cfg.db_path, "SELECT tracking_mode FROM series"))[0]["tracking_mode"] == "ignored"


# -- the ABS sync notices deleted items -----------------------------------------------------------


async def test_sync_marks_removed_books_ignored_and_others_missing(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    fake.add("li1", "Keep Me", ("aut1", "Ann Author"), [("ser_a", "Saga", "1")], asin="K1")
    fake.add("li2", "Drop Me", ("aut1", "Ann Author"), [("ser_a", "Saga", "2")], asin="K2")
    fake.add("li3", "Lost Me", ("aut1", "Ann Author"), [("ser_a", "Saga", "3")], asin="K3")
    for n in range(4, 12):  # enough library left that two vanished items aren't a glitch
        fake.add(f"lx{n}", f"Other {n}", ("aut2", "Bob Writer"), [], asin=f"O{n}")
    await sync(cfg, fake)
    drop = (await rows(cfg.db_path, "SELECT id FROM books WHERE title = 'Drop Me'"))[0]["id"]
    async with open_db(cfg.db_path) as conn:
        await conn.execute("INSERT INTO removal_requests (id, kind, book_id, requested_by) VALUES ('r1', 'book', ?, 'Kid')",
                           (drop,))
        await conn.commit()

    fake.items = [i for i in fake.items if i["id"] not in ("li2", "li3")]
    await sync(cfg, fake)
    status = {r["title"]: (r["ownership_status"], r["abs_item_id"]) for r in await rows(
        cfg.db_path, "SELECT title, ownership_status, abs_item_id FROM books WHERE author_id = "
        "(SELECT id FROM authors WHERE name = 'Ann Author')")}
    assert status == {"Keep Me": ("owned", "li1"), "Drop Me": ("ignored", None), "Lost Me": ("missing", None)}
    req = (await rows(cfg.db_path, "SELECT status, decided_by FROM removal_requests"))[0]
    assert (req["status"], req["decided_by"]) == ("removed", "system")

    # Lost Me shows up again in ABS: owned again.
    fake.add("li3b", "Lost Me", ("aut1", "Ann Author"), [("ser_a", "Saga", "3")], asin="K3")
    await sync(cfg, fake)
    assert (await rows(cfg.db_path, "SELECT ownership_status FROM books WHERE title = 'Lost Me'"))[0][
        "ownership_status"] == "owned"


async def test_sync_leaves_books_alone_when_most_of_the_library_vanishes(tmp_path: Path) -> None:
    cfg = abs_settings(tmp_path)
    fake = FakeABS()
    for n in range(30):
        fake.add(f"li{n}", f"Book {n}", ("aut1", "Ann Author"), [], asin=f"A{n}")
    await sync(cfg, fake)
    fake.items = fake.items[:2]
    await sync(cfg, fake)
    owned = await rows(cfg.db_path, "SELECT count(*) AS n FROM books WHERE ownership_status = 'owned'")
    assert owned[0]["n"] == 30


async def test_signed_in_user_is_named_even_with_the_dev_proxy_secret(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path, LOGIN_REQUIRED=True)
    ids = await library(cfg)
    _, kid = await make_client(cfg, ABSWithLibrary())
    async with kid:
        await sign_in(kid, "kid", "pw-kid")
        resp = await kid.post("/api/removals", json={"kind": "book", "book_id": ids["Book One"]}, headers=M2M)
        assert resp.status_code == 201
        entry = (await kid.get("/api/removals", headers=M2M)).json()["requests"][0]
        assert entry["requested_by"] == "Kid" and entry["mine"]
        # Still a regular user: no admin decisions through the proxy.
        resp = await kid.post(f"/api/removals/{entry['id']}/decide", json={"decision": "kept"}, headers=M2M)
        assert resp.status_code == 403
