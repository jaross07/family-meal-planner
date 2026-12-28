"""Fixes from the meal planner backlog, December 28, 2026: day marks, shopping and recipe imports, sync leftovers."""
from datetime import date
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from test_planner import _set_auth_cookie, client, db_session  # noqa: F401  (sets the app's environment)

from app import ingest  # noqa: I001
from app.mealie_client import MealieUnavailableError, mealie_client
from app.models import RecipeCache, RecipeMeta, ShoppingListItem, UserProfile
from app.sync import sync_recipes_from_mealie


def _mealie(handler):
    """Answers every request to Mealie with handler(request)."""
    real = httpx.AsyncClient

    def make(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch("httpx.AsyncClient", make)


# --- Day marks ---

def test_changing_one_mark_keeps_the_others(client):
    _set_auth_cookie(client, "u-justin")
    day = {"date": "2026-12-01", "meal_type": "dinner"}
    client.put("/api/context", json={**day, "eating_leftovers": True, "henleys_choice": True, "max_prep_time": 25})
    after = client.put("/api/context", json={**day, "is_planned": False}).json()
    assert (after["eating_leftovers"], after["henleys_choice"], after["max_prep_time"]) == (True, True, 25)
    assert after["is_planned"] is False
    after = client.put("/api/context", json={**day, "max_prep_time": None}).json()
    assert after["max_prep_time"] is None and after["eating_leftovers"] is True


@pytest.mark.parametrize(("meal", "planned"), [("dinner", True), ("lunch", False)])
def test_a_first_mark_leaves_the_meal_planned_as_by_default(client, meal, planned):
    _set_auth_cookie(client, "u-justin")
    body = {"date": "2026-12-01", "meal_type": meal, "eating_leftovers": True}
    assert client.put("/api/context", json=body).json()["is_planned"] is planned


# --- Importing planned meals into the shopping list ---

def test_a_meal_already_on_the_list_is_not_added_again_unnoticed(client, db_session):
    _set_auth_cookie(client, "u-justin")
    planned = [{"id": "1", "date": date(2026, 12, 1), "entry_type": "dinner", "recipe_id": "r", "recipe_name": "Soup",
                "slug": "soup"}]
    details = {"name": "Soup", "recipeIngredient": [{"food": {"name": "Onion"}, "quantity": 2}]}

    def quantity():
        db_session.expire_all()
        return db_session.query(ShoppingListItem).one().quantity

    def preview():
        return client.get("/api/shopping/mealplan-preview?from=2026-12-01&to=2026-12-02").json()["meals"]

    def add(meals):
        return client.post("/api/shopping/import-mealplan", json={"selections": meals})

    with patch.object(mealie_client, "get_planned_meals", AsyncMock(return_value=planned)), \
            patch.object(mealie_client, "fetch_recipe_details", AsyncMock(return_value=details)):
        before = preview()
        assert (before[0]["already_on_list"], before[0]["default_selected"]) == (False, True)
        assert add(before).status_code == 200
        # The same request again, as after a lost answer or from a second phone
        again = add(before)
        assert again.status_code == 409 and "Soup (Tue 12/01) is already on the list" in again.json()["detail"]
        assert quantity() == 2
        after = preview()
        assert (after[0]["already_on_list"], after[0]["default_selected"]) == (True, False)
        assert add(after).status_code == 200  # chosen in spite of the warning
        assert quantity() == 4


# --- Recipe import ---

RECIPE = {"name": "Soup", "instructions": ["Boil"], "ingredients": [{"original_text": "1 onion", "food": "onion"}]}


class FakeMealie:
    def __init__(self, **fail):
        self.fail, self.recipes = fail, {}

    def __call__(self, request):
        key = f"{request.method} {request.url.path}"
        if key in self.fail:
            failure = self.fail[key]
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure, json={"detail": "no"})
        if key == "POST /api/recipes":
            self.recipes["soup"] = {"id": "r1", "name": json.loads(request.content)["name"]}
            return httpx.Response(201, json="soup")
        if request.url.path == "/api/recipes/soup":
            if request.method == "PUT":
                self.recipes["soup"] = json.loads(request.content)
            if request.method == "DELETE":
                del self.recipes["soup"]
                return httpx.Response(200, json={})
            return httpx.Response(200, json=self.recipes["soup"])
        if request.method == "POST":
            return httpx.Response(201, json={"id": "f1", **json.loads(request.content)})
        return httpx.Response(200, json={"items": []})


def _import(client, mealie, sync=None):
    _set_auth_cookie(client, "u-justin")
    ingest._CATALOG_CACHE.update(expires_at=0, foods={}, units={})
    with _mealie(mealie), patch("app.main.sync_recipes_from_mealie", sync or AsyncMock()):
        return client.post("/api/ingest/commit", json={"source_url": "https://x.example/r", "recipe": RECIPE})


def test_a_recipe_import_fills_in_the_recipe(client):
    mealie = FakeMealie()
    resp = _import(client, mealie)
    assert resp.status_code == 201 and resp.json()["refreshed"] is True
    assert mealie.recipes["soup"]["recipeIngredient"][0]["food"]["name"] == "onion"


@pytest.mark.parametrize(("step", "failure", "status"), [
    ("POST /api/foods", 500, 502),
    ("GET /api/recipes/soup", 500, 502),
    ("PUT /api/recipes/soup", 422, 502),
    ("PUT /api/recipes/soup", httpx.ReadTimeout(""), 502),
    ("PUT /api/recipes/soup", 401, 401),
])
def test_a_failed_recipe_import_leaves_nothing_behind(client, step, failure, status):
    mealie = FakeMealie(**{step: failure})
    resp = _import(client, mealie)
    assert resp.status_code == status and not resp.json()["detail"].endswith(": ")
    assert mealie.recipes == {}


def test_a_failed_import_that_cannot_be_cleaned_up_says_so(client):
    mealie = FakeMealie(**{"PUT /api/recipes/soup": 500, "DELETE /api/recipes/soup": 500})
    resp = _import(client, mealie)
    assert resp.status_code == 502 and 'unfinished recipe "Soup"' in resp.json()["detail"]


def test_an_unanswered_create_says_to_look_in_mealie(client):
    resp = _import(client, FakeMealie(**{"POST /api/recipes": httpx.ReadTimeout("")}))
    assert resp.status_code == 502 and "Look for an unfinished copy" in resp.json()["detail"]


def test_a_failed_refresh_does_not_look_like_a_failed_import(client):
    resp = _import(client, FakeMealie(), sync=AsyncMock(side_effect=MealieUnavailableError("busy")))
    assert resp.status_code == 201 and resp.json()["refreshed"] is False


# --- Sync leftovers ---

def _sync(db, household, minutes=None, group=None):
    import asyncio

    recipe = {"mealie_recipe_id": "r", "slug": "r", "name": "R", "tags": [], "categories": ["Dinner"],
              "prep_time_minutes": minutes}
    users = [{"user_id": uid, "username": uid, "full_name": uid} for uid in household]
    group = AsyncMock(side_effect=group) if isinstance(group, Exception) else AsyncMock(return_value=group)
    with patch("app.sync.fetch_household_users", AsyncMock(return_value=users)), \
            patch("app.sync.fetch_group_user_ids", group), \
            patch.object(mealie_client, "fetch_all_recipes", AsyncMock(return_value=[recipe])), \
            patch.object(mealie_client, "fetch_categories_with_recipes", AsyncMock(return_value=[])):
        asyncio.run(sync_recipes_from_mealie(db))


def test_a_prep_time_changed_in_mealie_carries_over(db_session):
    everyone = ["u-justin", "u-jenesa", "u-henley"]
    for minutes, expected in ((30, 30), (45, 45), (None, 45)):
        _sync(db_session, everyone, minutes)
        assert db_session.get(RecipeMeta, "r").prep_time_minutes == expected
    assert db_session.get(RecipeCache, "r").active


@pytest.mark.parametrize(("household", "group", "active"), [
    (["u-justin", "u-jenesa"], {"u-justin", "u-jenesa"}, False),  # removed from Mealie
    (["u-justin", "u-jenesa"], {"u-justin", "u-jenesa", "u-henley"}, True),  # in another household
    (["u-justin", "u-jenesa"], RuntimeError("busy"), True),
    (["u-justin", "u-jenesa"], set(), True),  # an incomplete answer
    ([], set(), True),
])
def test_only_people_removed_from_mealie_leave_the_calendar(db_session, household, group, active):
    _sync(db_session, household, group=group)
    assert db_session.get(UserProfile, "u-henley").active is active
    assert db_session.get(UserProfile, "u-justin").active


def test_the_mealie_group_is_read_page_by_page():
    import asyncio

    from app.mealie_client import fetch_group_user_ids

    def answer(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"items": [{"id": f"u{page}"}], "total_pages": 2})

    with _mealie(answer):
        assert asyncio.run(fetch_group_user_ids()) == {"u1", "u2"}
