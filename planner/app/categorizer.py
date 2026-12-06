import asyncio
from collections import defaultdict
import json
import logging
import re

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import settings

logger = logging.getLogger("planner.categorizer")

MANUAL_ONLY_CATEGORIES = {"kid-friendly", "ingredients"}

LOOKUP_RULES: dict[str, tuple[str, list[str]]] = {
    "Poultry": (
        "both",
        ["chicken", "turkey", "duck", "cornish hen", "poultry"],
    ),
    "Beef": (
        "both",
        [
            "beef", "steak", "sirloin", "ribeye", "flank", "brisket",
            "chuck roast", "ground chuck", "meatball", "meatloaf", "corned beef",
        ],
    ),
    "Pork": (
        "both",
        [
            "pork", "bacon", "ham", "sausage", "chorizo", "prosciutto",
            "pancetta", "carnitas", "tenderloin", "pork chop", "spare ribs", "baby back ribs",
        ],
    ),
    "Seafood": (
        "both",
        [
            "salmon", "shrimp", "prawn", "tuna", "cod", "tilapia", "halibut",
            "trout", "crab", "lobster", "scallop", "clam", "mussel", "mahi", "catfish",
        ],
    ),
    "Pastas": (
        "both",
        [
            "pasta", "spaghetti", "penne", "fettuccine", "linguine", "rigatoni",
            "macaroni", "mac and cheese", "lasagna", "ravioli", "tortellini",
            "orzo", "gnocchi", "rotini", "farfalle", "ziti", "angel hair",
            "egg noodles", "ramen", "lo mein", "udon",
        ],
    ),
    "Desserts": (
        "title",
        [
            "cookie", "cookies", "cake", "cupcake", "cupcakes", "brownie", "brownies",
            "blondie", "pie", "tart", "cheesecake", "ice cream", "pudding",
            "cobbler", "crisp", "fudge", "truffle", "truffles", "frosting",
            "ganache", "shortcake", "tiramisu", "meringue", "mousse", "panna cotta",
        ],
    ),
    "Breakfasts": (
        "title",
        [
            "pancake", "pancakes", "waffle", "waffles", "omelet", "omelette",
            "french toast", "oatmeal", "granola", "hash brown", "hash browns",
            "frittata", "quiche", "breakfast", "cinnamon roll", "cinnamon rolls",
            "scone", "scones", "crepe", "crepes", "eggs benedict", "shakshuka",
        ],
    ),
    "Soups & Stews": (
        "title",
        [
            "soup", "stew", "chili", "chowder", "bisque", "gumbo",
            "minestrone", "pozole", "posole",
        ],
    ),
}

COMPILED_PATTERNS: dict[str, tuple[str, re.Pattern]] = {
    cat: (
        scope,
        re.compile(r"\b(?:" + "|".join(re.escape(k) for k in kws) + r")\b", re.IGNORECASE),
    )
    for cat, (scope, kws) in LOOKUP_RULES.items()
}


def apply_lookup_rules(recipe: dict) -> set[str]:
    title_text = recipe.get("name", "")
    full_text = title_text + "\n" + "\n".join(recipe.get("ingredients", []))
    matched: set[str] = set()
    for cat, (scope, pattern) in COMPILED_PATTERNS.items():
        haystack = title_text if scope == "title" else full_text
        if pattern.search(haystack):
            matched.add(cat)
    return matched


class _RecipeClassification(BaseModel):
    recipe_id: str
    categories: list[str] = Field(default_factory=list)


class _BatchClassificationResponse(BaseModel):
    results: list[_RecipeClassification]


async def _classify_batch_with_gemini(
    ai_client: genai.Client,
    batch_payload: list[dict],
    allowed_category_names: list[str],
) -> dict[str, list[str]]:
    prompt = (
        "You are finalizing Mealie recipe categories. Each recipe already has 'rule_matched_categories' from a keyword pass.\n"
        "For each recipe, return the COMPLETE list of applicable categories from Allowed Categories.\n"
        "Rules:\n"
        "- ONLY use exact strings from Allowed Categories.\n"
        "- Keep valid 'rule_matched_categories' unless clearly a false positive (e.g., 'chicken broth' in a vegetarian soup is not Poultry, or 'cream of tartar' is not Desserts).\n"
        "- Add dish-role categories that keyword rules don't cover: 'Main Courses', 'Side Dishes', 'Appetizers', 'Lunches', and 'Vegetarian' (only if completely meat/poultry/seafood-free).\n"
        "- Hearty entrees (including protein mains, pastas, hearty soups/stews) should include 'Main Courses'.\n"
        "- Salads, breads, biscuits, vegetables, potatoes, rice, and sauces/accompaniments should be 'Side Dishes'.\n"
        "- Sweet baked goods/treats should ONLY be 'Desserts' (not Main Courses or Side Dishes).\n\n"
        f"Allowed Categories: {json.dumps(allowed_category_names)}\n\n"
        f"Recipes:\n{json.dumps(batch_payload, ensure_ascii=False)}"
    )

    resp = await ai_client.aio.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_BatchClassificationResponse,
            temperature=0.1,
        ),
    )
    parsed = _BatchClassificationResponse.model_validate_json(resp.text)
    return {item.recipe_id: item.categories for item in parsed.results}


async def auto_categorize_recipes(candidates: list[dict]) -> dict[str, list[str]]:
    """
    Given a list of uncategorized recipe dicts ({'mealie_recipe_id', 'slug', 'name'}),
    classify them via hybrid rules + Gemini Flash, PATCH Mealie, and return
    {mealie_recipe_id: [assigned_category_names]}.
    """
    if not candidates:
        return {}

    headers = {
        "Authorization": f"Bearer {settings.mealie_service_token}",
        "Accept": "application/json",
    }

    async with httpx.AsyncClient(
        base_url=settings.mealie_internal_url.rstrip("/"),
        headers=headers,
        timeout=30.0,
    ) as client:
        cat_resp = await client.get("/api/organizers/categories", params={"perPage": 500})
        cat_resp.raise_for_status()
        all_cats = cat_resp.json().get("items", [])

        auto_cats = {
            c["name"].strip().lower(): c
            for c in all_cats
            if c.get("name") and c["name"].strip().lower() not in MANUAL_ONLY_CATEGORIES
        }
        allowed_names = sorted(c["name"] for c in auto_cats.values())
        if not allowed_names:
            return {}

        sem = asyncio.Semaphore(10)

        async def fetch_detail(item: dict) -> dict | None:
            slug = item.get("slug")
            if not slug:
                return None
            async with sem:
                resp = await client.get(f"/api/recipes/{slug}")
                if resp.status_code != 200:
                    return None
                data = resp.json()
                ingredients = [
                    ing.get("display") or ing.get("note") or (ing.get("food") or {}).get("name") or ""
                    for ing in (data.get("recipeIngredient") or [])
                ]
                return {
                    "id": str(data["id"]),
                    "slug": data["slug"],
                    "name": data.get("name", item.get("name", "")),
                    "ingredients": [i.strip() for i in ingredients if i.strip()][:20],
                }

        details = [d for d in await asyncio.gather(*(fetch_detail(c) for c in candidates)) if d]
        if not details:
            return {}

        rule_matches = {
            r["id"]: apply_lookup_rules(r) & set(allowed_names)
            for r in details
        }

        chosen_by_id: dict[str, list[str]] = {}
        if settings.gemini_api_key:
            try:
                ai_client = genai.Client(api_key=settings.gemini_api_key)
                batch_size = 50
                for i in range(0, len(details), batch_size):
                    batch = details[i : i + batch_size]
                    llm_input = [
                        {
                            "id": r["id"],
                            "name": r["name"],
                            "ingredients": r["ingredients"],
                            "rule_matched_categories": sorted(rule_matches[r["id"]]),
                        }
                        for r in batch
                    ]
                    ai_results = await _classify_batch_with_gemini(ai_client, llm_input, allowed_names)
                    for r in batch:
                        rid = r["id"]
                        chosen_by_id[rid] = ai_results.get(rid, sorted(rule_matches[rid]))
            except Exception as exc:
                logger.warning("Gemini auto-categorization fallback to lookup rules only: %s", exc)
                for r in details:
                    chosen_by_id[r["id"]] = sorted(rule_matches[r["id"]])
        else:
            for r in details:
                chosen_by_id[r["id"]] = sorted(rule_matches[r["id"]])

        assigned_names_by_id: dict[str, list[str]] = {}
        patch_tasks = []

        async def patch_recipe(slug: str, rid: str, cat_objs: list[dict], names: list[str]) -> None:
            async with sem:
                resp = await client.patch(
                    f"/api/recipes/{slug}",
                    json={"recipeCategory": cat_objs},
                )
                if resp.status_code < 400:
                    assigned_names_by_id[rid] = names
                else:
                    logger.warning("Failed to patch categories for %s: %s", slug, resp.status_code)

        for r in details:
            rid = r["id"]
            valid_objs: list[dict] = []
            valid_names: list[str] = []
            for cname in chosen_by_id.get(rid, []):
                cat_obj = auto_cats.get(cname.strip().lower())
                if cat_obj and cat_obj["name"] not in valid_names:
                    valid_objs.append(cat_obj)
                    valid_names.append(cat_obj["name"])
            if valid_objs:
                patch_tasks.append(patch_recipe(r["slug"], rid, valid_objs, valid_names))

        if patch_tasks:
            await asyncio.gather(*patch_tasks)
            logger.info("Auto-categorized %d new recipe(s) in Mealie", len(assigned_names_by_id))

        return assigned_names_by_id
