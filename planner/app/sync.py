from datetime import datetime, timezone
import logging
from sqlalchemy.orm import Session

from app.auth import ensure_user_profile
from app.categorizer import auto_categorize_recipes
from app.mealie_client import fetch_group_user_ids, fetch_household_users, mealie_client
from app.models import RecipeCache, RecipeMeta, UserProfile

logger = logging.getLogger("planner.sync")


async def _deactivate_removed_people(db: Session, household_ids: set[str]) -> None:
    """Take people whose Mealie account is gone off the calendar. Someone in another household of the
    same Mealie group still has an account and stays."""
    missing = [
        p for p in db.query(UserProfile).filter(UserProfile.active.is_(True)).all()
        if p.mealie_user_id not in household_ids
    ]
    if not missing or not household_ids:
        return
    try:
        remaining = await fetch_group_user_ids()
    except Exception as exc:
        logger.warning("Couldn't check who was removed from Mealie: %s", exc)
        return
    if not household_ids <= remaining:
        logger.warning("Mealie's list of people looks incomplete; nobody was deactivated")
        return
    for profile in missing:
        if profile.mealie_user_id not in remaining:
            logger.info("%s is no longer in Mealie; deactivated", profile.display_name)
            profile.active = False
    db.commit()


async def sync_recipes_from_mealie(db: Session) -> dict:
    """Refresh recipe_cache, seed recipe_meta, auto-categorize new recipes, and sync household profiles."""
    household_users = await fetch_household_users()
    for member in household_users:
        ensure_user_profile(
            db=db,
            user_id=member["user_id"],
            username=member["username"],
            full_name=member["full_name"],
        )
    await _deactivate_removed_people(db, {member["user_id"] for member in household_users})

    fetched = await mealie_client.fetch_all_recipes()
    try:
        mealie_cats = await mealie_client.fetch_categories_with_recipes()
    except Exception:
        mealie_cats = []

    cats_by_recipe_id: dict[str, list[str]] = {}
    for cat in mealie_cats:
        cname = cat["name"]
        for rid in cat.get("recipe_ids", []):
            cats_by_recipe_id.setdefault(rid, []).append(cname)

    for item in fetched:
        merged = list(
            dict.fromkeys(
                [*(item.get("categories") or []), *cats_by_recipe_id.get(item["mealie_recipe_id"], [])]
            )
        )
        item["categories"] = merged

    # Auto-categorize newly added uncategorized recipes (never seen in RecipeCache yet)
    existing_ids = {
        row[0] for row in db.query(RecipeCache.mealie_recipe_id).all()
    }
    new_uncategorized = [
        item for item in fetched
        if not item["categories"] and item["mealie_recipe_id"] not in existing_ids
    ]
    if new_uncategorized:
        try:
            assigned_map = await auto_categorize_recipes(new_uncategorized)
            for item in fetched:
                newly_assigned = assigned_map.get(item["mealie_recipe_id"])
                if newly_assigned:
                    item["categories"] = newly_assigned
        except Exception as exc:
            logger.warning("Auto-categorization during sync skipped due to error: %s", exc)

    now = datetime.now(timezone.utc)
    seen_ids: set[str] = set()

    created_count = 0
    updated_count = 0

    for item in fetched:
        rid = item["mealie_recipe_id"]
        seen_ids.add(rid)

        cached = db.get(RecipeCache, rid)
        if cached is None:
            cached = RecipeCache(
                mealie_recipe_id=rid,
                slug=item["slug"],
                name=item["name"],
                tags=item["tags"],
                categories=item.get("categories", []),
                last_seen_at=now,
                active=True,
            )
            db.add(cached)
            created_count += 1
        else:
            cached.slug = item["slug"]
            cached.name = item["name"]
            cached.tags = item["tags"]
            cached.categories = item.get("categories", [])
            cached.last_seen_at = now
            cached.active = True
            updated_count += 1

        meta = db.get(RecipeMeta, rid)
        lower_tags = {t.lower() for t in item["tags"]}
        auto_leftover_yield = bool(lower_tags & {"leftovers", "make-extra", "batch-cook"})

        if meta is None:
            meta = RecipeMeta(
                mealie_recipe_id=rid,
                leftover_yield=auto_leftover_yield,
                prep_time_minutes=item["prep_time_minutes"],
            )
            db.add(meta)
        elif item["prep_time_minutes"] is not None:  # a time set only here stays
            meta.prep_time_minutes = item["prep_time_minutes"]

    deactivated_count = 0
    if seen_ids:
        stale_recipes = (
            db.query(RecipeCache)
            .filter(RecipeCache.active.is_(True), ~RecipeCache.mealie_recipe_id.in_(seen_ids))
            .all()
        )
    else:
        stale_recipes = db.query(RecipeCache).filter(RecipeCache.active.is_(True)).all()

    for stale in stale_recipes:
        stale.active = False
        deactivated_count += 1

    db.commit()
    return {
        "synced_total": len(seen_ids),
        "created": created_count,
        "updated": updated_count,
        "deactivated": deactivated_count,
        "synced_at": now.isoformat(),
    }
