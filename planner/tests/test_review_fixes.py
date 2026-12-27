"""Fixes from the December 27, 2026 code review: Undo, expired Mealie sign-ins, Plan Week, replacing a meal."""
from datetime import date
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.auth import SESSION_COOKIE_NAME
from app.mealie_client import MealieUnavailableError, mealie_client
from app.models import AttendanceChange, RecipeCache
from test_planner import _set_auth_cookie, client, db_session  # noqa: F401


def _put(client, day, user, status, **extra):
    resp = client.put("/api/attendance", json={"start_date": day, "mealie_user_id": user, "status": status, **extra})
    assert resp.status_code == 200, resp.text


def _status(client, day, user):
    items = client.get(f"/api/attendance?from={day}&to={day}").json()["items"]
    return next(i for i in items if i["mealie_user_id"] == user and i["meal_type"] == "dinner")["status"]


def _undo(client):
    return client.post("/api/attendance/undo").json()["reverted"]


def test_undo_goes_back_one_change_at_a_time(client, db_session):
    _set_auth_cookie(client, "u-justin")
    _put(client, "2026-12-01", "u-justin", "out")
    _put(client, "2026-12-02", "u-justin", "away")
    _put(client, "2026-12-01", "u-justin", "away")

    assert _undo(client) == 1  # the latest change, although it touched the oldest row
    assert (_status(client, "2026-12-01", "u-justin"), _status(client, "2026-12-02", "u-justin")) == ("out", "away")
    assert _undo(client) == 1
    assert (_status(client, "2026-12-01", "u-justin"), _status(client, "2026-12-02", "u-justin")) == ("out", "home")
    assert _undo(client) == 1
    assert _status(client, "2026-12-01", "u-justin") == "home"
    assert _undo(client) == 0
    assert db_session.query(AttendanceChange).count() == 0


def test_undo_reverts_the_whole_family_and_only_your_own_change(client):
    family = ("u-justin", "u-jenesa", "u-henley")
    _set_auth_cookie(client, "u-justin")
    _put(client, "2026-12-10", "u-henley", "out")
    for user in family:
        _put(client, "2026-12-10", user, "away", undo_group="ab" * 12)
    _set_auth_cookie(client, "u-jenesa")
    assert _undo(client) == 0  # someone else's change
    _put(client, "2026-12-10", "u-jenesa", "out")

    _set_auth_cookie(client, "u-justin")
    assert _undo(client) == 2
    # Henley's earlier status comes back, and Jenesa's newer choice is kept.
    assert [_status(client, "2026-12-10", user) for user in family] == ["home", "out", "out"]
    assert client.put("/api/attendance", json={"start_date": "2026-12-10", "mealie_user_id": "u-justin",
                                               "status": "out", "undo_group": "x:%"}).status_code == 422


def _mealie_answers(status):
    real = httpx.AsyncClient

    def make(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda request: httpx.Response(status, json={"detail": "no"}))
        return real(*args, **kwargs)

    return patch("app.mealie_client.httpx.AsyncClient", make)


CALLS = [
    ("GET", "/api/planned?from=2026-12-01&to=2026-12-02", None),
    ("GET", "/api/recommendations?date=2026-12-01", None),
    ("GET", "/api/week-preview?start_date=2026-12-01", None),
    ("POST", "/api/plan", {"date": "2026-12-01", "title": "Soup"}),
    ("DELETE", "/api/plan/5", None),
    ("POST", "/api/plan-week", {"items": [{"date": "2026-12-01", "mealie_recipe_id": "r"}]}),
]


@pytest.mark.parametrize(("method", "path", "body"), CALLS)
def test_an_expired_mealie_sign_in_asks_for_a_new_one(client, db_session, method, path, body):
    db_session.add(RecipeCache(mealie_recipe_id="r", slug="r", name="R", tags=[], categories=[]))
    db_session.commit()
    _set_auth_cookie(client, "u-justin")
    with _mealie_answers(401):
        resp = client.request(method, path, json=body)
    assert resp.status_code == 401 and "sign in again" in resp.json()["detail"]
    assert f'{SESSION_COOKIE_NAME}=""' in resp.headers["set-cookie"]
    # Not being allowed to do something doesn't sign anyone out.
    _set_auth_cookie(client, "u-justin")
    with _mealie_answers(403):
        resp = client.request(method, path, json=body)
    assert resp.status_code == 403 and "set-cookie" not in resp.headers


def test_a_rejected_service_token_does_not_sign_the_person_out(client):
    _set_auth_cookie(client, "u-justin")
    with _mealie_answers(401):
        resp = client.get("/api/shopping/mealplan-preview?from=2026-12-01&to=2026-12-02")
    assert resp.status_code == 503 and "set-cookie" not in resp.headers


def test_an_expired_sign_in_during_recipe_import(client):
    from app import ingest

    _set_auth_cookie(client, "u-justin")
    ingest._CATALOG_CACHE["expires_at"] = 0
    body = {"source_url": "https://x.example/r", "recipe": {"name": "Soup", "ingredients": [], "instructions": []}}
    with _mealie_answers(401):
        assert client.post("/api/ingest/commit", json=body).status_code == 401


def test_week_preview_shows_meals_already_planned(client, db_session):
    for rid in "abcdefghij":
        db_session.add(RecipeCache(mealie_recipe_id=rid, slug=rid, name=rid, tags=[], categories=[]))
    db_session.commit()
    _set_auth_cookie(client, "u-justin")
    planned = [
        {"id": "1", "date": date(2026, 12, 2), "entry_type": "dinner", "recipe_id": "b", "recipe_name": "b", "slug": "b"},
        {"id": "2", "date": date(2026, 12, 3), "entry_type": "lunch", "recipe_id": "c", "recipe_name": "c", "slug": "c"},
        {"id": "3", "date": date(2026, 12, 4), "entry_type": "dinner", "recipe_id": "", "recipe_name": "Pizza", "slug": ""},
    ]

    async def meals(start, end, user_token=None):
        return [m for m in planned if start <= m["date"] <= end]

    with patch.object(mealie_client, "get_planned_meals", meals):
        days = client.get("/api/week-preview?start_date=2026-12-01").json()["days"]
    assert {d["date"][-2:]: d["already_planned"] for d in days if d["already_planned"]} == {"02": ["b"], "04": ["Pizza"]}
    picks = [d["selected_recipe_id"] for d in days if not d["already_planned"]]
    assert len(set(picks)) == 5 and not {"b", "c"} & set(picks)  # nothing that is on the plan already


def test_a_half_sent_week_says_how_far_it_got(client):
    _set_auth_cookie(client, "u-justin")
    items = [{"date": f"2026-12-0{n}", "mealie_recipe_id": "r"} for n in (1, 2, 3)]
    with patch.object(mealie_client, "create_meal_plan_entry",
                      AsyncMock(side_effect=[{"id": 1}, MealieUnavailableError("busy")])):
        resp = client.post("/api/plan-week", json={"items": items})
    assert resp.status_code == 503 and "Added 1 of 3 meals" in resp.json()["detail"]


def test_a_penciled_in_meal_needs_its_title(client):
    """Replacing a meal sends the title like planning one does; without it the server refuses."""
    _set_auth_cookie(client, "u-justin")
    body = {"date": "2026-12-01", "meal_type": "dinner", "mealie_recipe_id": None}
    assert client.post("/api/plan", json=body).status_code == 422
    with patch.object(mealie_client, "create_meal_plan_entry", AsyncMock(return_value={"id": 1})) as create:
        assert client.post("/api/plan", json={**body, "title": "Eating out"}).status_code == 200
    assert create.await_args.kwargs["title"] == "Eating out"


@pytest.mark.parametrize(("method", "path", "body"), [CALLS[0], CALLS[2], CALLS[3]])
def test_other_refusals_from_mealie_are_explained(client, method, path, body):
    _set_auth_cookie(client, "u-justin")
    with _mealie_answers(404):
        resp = client.request(method, path, json=body)
    assert resp.status_code == 502 and resp.json()["detail"].startswith("Mealie refused this (error 404)")
    assert ("deleted" in resp.json()["detail"]) == (path == "/api/plan")
    assert "set-cookie" not in resp.headers


@pytest.mark.parametrize(("name", "category"), [
    ("Eggplant", "Produce"), ("Eggs", "Dairy & Eggs"), ("Graham crackers", "Pantry"), ("Ham", "Meat & Seafood"),
    ("Hamburger buns", "Bakery"), ("Peanut butter", "Pantry"), ("Unsalted butter", "Dairy & Eggs"),
    ("Garlic powder", "Pantry"), ("Garlic cloves", "Produce"), ("Chicken broth", "Pantry"),
    ("Chicken breasts", "Meat & Seafood"), ("Ice cream", "Frozen"), ("Frozen berries", "Frozen"),
    ("Strawberries", "Produce"), ("Peaches", "Produce"), ("Tomatoes", "Produce"), ("Shampoo", "Other"),
    ("Paper towels", "Other"), ("Rice", "Pantry"), ("", "Pantry"),
])
def test_shopping_category_guesses_use_whole_words(name, category):
    from app.shopping import guess_category, normalize_item_name

    assert guess_category(normalize_item_name(name)) == category
