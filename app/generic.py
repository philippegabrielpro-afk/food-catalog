"""Editable simplified catalog, independent of immutable official Ciqual data.

The original mapped groups are seeded exactly once from the bundled defaults.
Subsequent searches and modifications use PostgreSQL, never overwrite edits
from that bundled CSV on application restart.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import Food, GenericFood, NutritionReference, now_utc

GENERIC_SOURCE = "FoodCatalogGeneric"
GENERIC_VERSION = "1"
GROUP_FILE = Path(__file__).parent / "data" / "generic-groups.csv"


@dataclass(frozen=True)
class GenericGroup:
    slug: str
    name: str
    codes: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    override: float | None = None


def generic_groups() -> list[GenericGroup]:
    """Bundled seed definitions, also retained for backwards-compatible tests."""
    with GROUP_FILE.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    groups = []
    used = set()
    for row in rows:
        slug = row["group_id"].strip()
        name = row["display_name"].strip()
        codes = tuple(code.strip() for code in row["ciqual_codes"].split("|"))
        if not slug or not name or len(codes) < 2 or any(not c for c in codes):
            raise ValueError(f"Invalid generic group: {slug}")
        if slug in used or any(code in used for code in codes):
            raise ValueError(f"Overlapping generic group: {slug}")
        used.add(slug)
        used.update(codes)
        groups.append(GenericGroup(slug, name, codes))
    return groups


def seed_generic_foods(db: Session) -> None:
    """Add missing initial groups, without ever altering existing/admin-edited rows."""
    existing = set(db.scalars(select(GenericFood.slug)).all())
    added = False
    for group in generic_groups():
        if group.slug not in existing:
            db.add(GenericFood(
                slug=group.slug, display_name=group.name, aliases=[],
                ciqual_codes=list(group.codes), carbs_override=None, active=True,
                created_at=now_utc(), updated_at=now_utc(),
            ))
            added = True
    if added:
        db.flush()


def managed_groups(db: Session, *, active_only: bool = True) -> list[GenericGroup]:
    seed_generic_foods(db)
    stmt = select(GenericFood)
    if active_only:
        stmt = stmt.where(GenericFood.active.is_(True))
    records = db.scalars(stmt.order_by(GenericFood.display_name, GenericFood.slug)).all()
    return [
        GenericGroup(row.slug, row.display_name, tuple(row.ciqual_codes or []),
                     tuple(row.aliases or []), row.carbs_override)
        for row in records
    ]


def materialize_group(db: Session, group: GenericGroup) -> dict:
    from .catalog import serialize_food

    # Custom foods do not pretend to be official Ciqual observations.
    if not group.codes:
        if group.override is None:
            raise ValueError(f"Custom generic food without carbs: {group.slug}")
        value = float(group.override)
        result = {
            "id": uuid5(NAMESPACE_URL, f"food-catalog/generic/{group.slug}"),
            "canonical_name": group.name,
            "display_name": group.name,
            "group_name": "Aliments génériques",
            "subgroup_name": None,
            "tags": [],
        }
        provenance = "Valeur renseignée par l'administrateur"
    else:
        refs = db.scalars(
            select(NutritionReference)
            .where(
                NutritionReference.source == "Ciqual",
                NutritionReference.external_code.in_(group.codes),
            )
            .order_by(NutritionReference.created_at.desc())
        ).all()
        by_code = {}
        for ref in refs:
            by_code.setdefault(ref.external_code, ref)
        if set(by_code) != set(group.codes):
            raise ValueError(f"Missing Ciqual sources for group {group.slug}")
        values = []
        for code in group.codes:
            ref = by_code[code]
            if ref.qualifier != "exact" or ref.carbs_per_100g is None:
                raise ValueError(f"Non-exact carbs for group {group.slug}: {code}")
            values.append(float(ref.carbs_per_100g))
        average = mean(values)
        if any(abs(v - average) > max(1.0, average * 0.1) for v in values):
            raise ValueError(f"Carbohydrate values diverge for group {group.slug}")
        representative = db.scalar(
            select(Food).where(Food.id == by_code[group.codes[0]].food_id)
            .options(selectinload(Food.aliases), selectinload(Food.tags), selectinload(Food.references))
        )
        if representative is None:
            raise ValueError(f"Missing representative for {group.slug}")
        result = serialize_food(representative)
        value = average if group.override is None else float(group.override)
        provenance = (
            "Estimation dérivée de Ciqual (Licence Ouverte 2.0)"
            if group.override is None else "Valeur renseignée par l'administrateur"
        )
    result["canonical_name"] = group.name
    result["display_name"] = group.name
    result["group_source_codes"] = list(group.codes)
    result["reference"] = {
        "source": GENERIC_SOURCE,
        "external_code": group.slug,
        "source_version": GENERIC_VERSION,
        "carbs_per_100g": round(value, 6),
        "raw_value": str(round(value, 6)),
        "qualifier": "exact",
        "source_url": None,
        "license_name": provenance,
    }
    result["aliases"] = [group.name, *group.aliases]
    result["match_score"] = None
    return result


def search_generic(db: Session, query: str, limit: int, matcher) -> list[dict]:
    from .catalog import list_search, normalize_text

    normalized = normalize_text(query)
    query_tokens = normalized.split()
    raw_query = query.strip().casefold()

    def relevant(name: str) -> bool:
        tokens = normalize_text(name).split()
        return any(candidate.startswith(term) for term in query_tokens for candidate in tokens)

    groups = managed_groups(db)
    broad_defaults = {"riz": "riz_blanc_cuit"}
    if raw_query in {"pâte", "pâtes", "pates", "pate"}:
        broad_defaults.update({"pate": "pates_cuites", "pates": "pates_cuites"})
    if normalized in broad_defaults:
        group = next((g for g in groups if g.slug == broad_defaults[normalized]), None)
        if group:
            item = materialize_group(db, group)
            item["match_score"] = round(matcher(normalized, SimpleNamespace(
                normalized_name=normalize_text(group.name), aliases=[], tags=[]
            )), 4)
            return [item][:limit]

    # Exclude the mapped official variants even after deactivation; a disabled
    # generic food must not quietly reappear as its individual mapped entries.
    excluded_codes = {code for group in managed_groups(db, active_only=False) for code in group.codes}
    curated = list_search(db, query, 180, scope="curated")
    ranked = []
    for item in curated:
        reference = item.get("reference") or {}
        if reference.get("source") == "Ciqual" and reference.get("external_code") in excluded_codes:
            continue
        if relevant(item.get("display_name") or item["canonical_name"]):
            ranked.append((float(item.get("match_score") or 0), 0, item))
    for group in groups:
        if group.slug == "pates_cuites" and raw_query.split()[0].strip(".,;:!?") in {"pâté", "pâtés"}:
            continue
        if not (relevant(group.name) or any(relevant(alias) for alias in group.aliases)):
            continue
        item = materialize_group(db, group)
        mock = SimpleNamespace(
            normalized_name=normalize_text(group.name),
            aliases=[SimpleNamespace(normalized_value=normalize_text(alias)) for alias in group.aliases],
            tags=[],
        )
        score = matcher(normalized, mock)
        item["match_score"] = round(score, 4)
        ranked.append((score, 1, item))
    # Prefer matching editable generics over similarly named curated Ciqual variants,
    # unless the caller explicitly requests scope=all.
    ranked.sort(key=lambda triple: (-triple[1], -triple[0],
                                    len(triple[2]["display_name"] or triple[2]["canonical_name"])))
    return [item for score, _, item in ranked if score > 0][:limit]


def get_generic_reference(db: Session, code: str, version: str | None = None) -> dict | None:
    if version is not None and version != GENERIC_VERSION:
        return None
    group = next((g for g in managed_groups(db) if g.slug == code), None)
    if group is None:
        return None
    return materialize_group(db, group)
