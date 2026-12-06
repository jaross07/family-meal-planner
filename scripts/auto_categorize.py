import asyncio
from collections import defaultdict
import json
import re
import sys

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

sys.path.insert(0, "/app")
from app.config import settings
from app.database import SessionLocal
from app.sync import sync_recipes_from_mealie

MANUAL_ONLY_CATEGORIES = {"kid-friendly", "ingredients"}

# Deterministic word-boundary keyword rules
# Scope: "both" checks title + ingredients; "title" checks title only (avoids false positives like "1 egg" or "brown sugar")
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


class RecipeClassification(BaseModel):
    recipe_id: str
    categories: list[str] = Field(default_factory=list)


class BatchClassificationResponse(BaseModel):
    results: list[RecipeClassification]


async def fetch_uncategorized_details(
    client: httpx.AsyncClient,
) -> tuple[list[dict], list[dict]]:
    cat_resp = await client.get("/api/organizers/categories", params={"perPage": 500})
    cat_resp.raise_for_status()
    all_cats = cat_resp.json().get("items", [])

    rec_resp = await client.get("/api/recipes", params={"perPage": 1000})
    rec_resp.raise_for_status()
    summaries = rec_resp.json().get("items", [])

    uncategorized_slugs = [
        r["slug"]
        for r in summaries
        if not (r.get("recipeCategory") or [])
    ]
    print(f"Total recipes in Mealie: {len(summaries)} | Uncategorized: {len(uncategorized_slugs)}")

    sem = asyncio.Semaphore(12)

    async def get_detail(slug: str) -> dict | None:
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
                "id": data["id"],
                "slug": data["slug"],
                "name": data.get("name", ""),
                "description": (data.get("description") or "")[:200],
                "ingredients": [i.strip() for i in ingredients if i.strip()][:20],
            }

    details = await asyncio.gather(*(get_detail(s) for s in uncategorized_slugs))
    return all_cats, [d for d in details if d is not None]


async def classify_batch_with_gemini(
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
            response_schema=BatchClassificationResponse,
            temperature=0.1,
        ),
    )
    parsed = BatchClassificationResponse.model_validate_json(resp.text)
    return {item.recipe_id: item.categories for item in parsed.results}


async def main(apply_changes: bool) -> None:
    headers = {
        "Authorization": f"Bearer {settings.mealie_service_token}",
        "Accept": "application/json",
    }

    async with httpx.AsyncClient(
        base_url=settings.mealie_internal_url,
        headers=headers,
        timeout=30.0,
    ) as client:
        all_cats, recipes = await fetch_uncategorized_details(client)
        if not recipes:
            print("No uncategorized recipes found!")
            return

        auto_cats = {
            c["name"].strip().lower(): c
            for c in all_cats
            if c.get("name") and c["name"].strip().lower() not in MANUAL_ONLY_CATEGORIES
        }
        allowed_names = sorted(c["name"] for c in auto_cats.values())
        print(f"Eligible categories ({len(allowed_names)}): {', '.join(allowed_names)}\n")

        # Pass 1: Deterministic keyword lookup
        rule_matches: dict[str, set[str]] = {}
        for r in recipes:
            rule_matches[r["id"]] = apply_lookup_rules(r) & set(allowed_names)

        print(
            f"Pass 1 (Lookup rules) matched at least 1 category on "
            f"{sum(1 for v in rule_matches.values() if v)}/{len(recipes)} recipes."
        )

        # Pass 2: Gemini Flash batch refinement for Main Courses, Side Dishes, Vegetarian, etc.
        ai_client = genai.Client(api_key=settings.gemini_api_key)
        recipe_ids_by_cat: dict[str, set[str]] = defaultdict(set)

        batch_size = 50
        for i in range(0, len(recipes), batch_size):
            batch = recipes[i : i + batch_size]
            llm_input = [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "ingredients": r["ingredients"],
                    "rule_matched_categories": sorted(rule_matches[r["id"]]),
                }
                for r in batch
            ]
            print(f"Pass 2 (Gemini Flash) batch {i // batch_size + 1}/{(len(recipes) + batch_size - 1) // batch_size}...")
            ai_results = await classify_batch_with_gemini(ai_client, llm_input, allowed_names)

            for r in batch:
                rid = r["id"]
                chosen_names = ai_results.get(rid, sorted(rule_matches[rid]))
                valid = []
                for cname in chosen_names:
                    cat_obj = auto_cats.get(cname.strip().lower())
                    if cat_obj:
                        recipe_ids_by_cat[cat_obj["name"]].add(rid)
                        valid.append(cat_obj["name"])
                print(f"  - {r['name']} -> {sorted(valid) or ['(none)']}")

        print("\nSummary by category:")
        for cname in allowed_names:
            print(f"  {cname}: {len(recipe_ids_by_cat[cname])} recipes")

        if not apply_changes:
            print("\nDRY RUN complete. Re-run with --apply to write categories to Mealie.")
            return

        print("\nApplying categories to Mealie via per-recipe PATCH...")
        slug_by_id = {r["id"]: r["slug"] for r in recipes}
        cats_by_recipe: dict[str, list[dict]] = defaultdict(list)
        for cname, rids in recipe_ids_by_cat.items():
            cat_obj = auto_cats[cname.lower()]
            for rid in rids:
                cats_by_recipe[rid].append(cat_obj)

        patch_sem = asyncio.Semaphore(10)

        async def patch_one(rid: str, cat_objs: list[dict]) -> None:
            async with patch_sem:
                resp = await client.patch(
                    f"/api/recipes/{slug_by_id[rid]}",
                    json={"recipeCategory": cat_objs},
                )
                if resp.status_code >= 400:
                    print(f"  ! Error on {slug_by_id[rid]}: {resp.status_code} {resp.text}")
                    resp.raise_for_status()

        await asyncio.gather(*(patch_one(rid, c_objs) for rid, c_objs in cats_by_recipe.items()))
        print(f"  ✓ Updated categories on {len(cats_by_recipe)} recipes")

    db = SessionLocal()
    try:
        sync_res = await sync_recipes_from_mealie(db)
        print(f"\nPlanner cache synced ({sync_res['synced_total']} active recipes).")
    finally:
        db.close()


if __name__ == "__main__":
    apply_flag = "--apply" in sys.argv
    asyncio.run(main(apply_flag))
