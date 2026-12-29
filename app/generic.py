"""Validated generic food groups based on explicitly mapped Ciqual references.

A group is a new nutritional estimate, NEVER a Ciqual measurement. The
identity/version is separate so saved meals never silently change source.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .models import Food, NutritionReference

GENERIC_SOURCE = "FoodCatalogGeneric"
GENERIC_VERSION = "1"
GROUP_FILE = Path(__file__).parent / "data" / "generic-groups.csv"


@dataclass(frozen=True)
class GenericGroup:
    slug: str
    name: str
    codes: tuple[str, ...]


def generic_groups() -> list[GenericGroup]:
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


def materialize_group(db: Session, group: GenericGroup) -> dict:
    from .catalog import normalize_text, serialize_food

    # Source code lookup is pinned to official Ciqual, not to personal or
    # administrator-defined references.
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
    # Conservative guardrail: at most 10% or 1g/100g from the mean.
    if any(abs(value - average) > max(1.0, average * 0.1) for value in values):
        raise ValueError(f"Carbohydrate values diverge for group {group.slug}")
    representative = db.scalar(
        select(Food)
        .where(Food.id == by_code[group.codes[0]].food_id)
        .options(selectinload(Food.aliases), selectinload(Food.tags), selectinload(Food.references))
    )
    if representative is None:
        raise ValueError(f"Missing representative for {group.slug}")
    data = serialize_food(representative)
    data["canonical_name"] = group.name
    data["display_name"] = group.name
    data["group_source_codes"] = list(group.codes)
    data["reference"] = {
        "source": GENERIC_SOURCE,
        "external_code": group.slug,
        "source_version": GENERIC_VERSION,
        "carbs_per_100g": round(average, 6),
        "raw_value": str(round(average, 6)),
        "qualifier": "exact",
        "source_url": None,
        "license_name": "Estimation dérivée de Ciqual (Licence Ouverte 2.0)",
    }
    data["aliases"] = [group.name]
    data["match_score"] = None
    return data


def search_generic(db: Session, query: str, limit: int, matcher) -> list[dict]:
    from .catalog import list_search, normalize_text

    normalized = normalize_text(query)
    query_tokens = normalized.split()

    def relevant(name: str) -> bool:
        # Fuzzy scores alone are non-zero even for unrelated food names.
        # Require a matching token or prefix to avoid noisy suggestions.
        tokens = normalize_text(name).split()
        return any(
            candidate.startswith(term)
            for term in query_tokens for candidate in tokens
        )

    groups = generic_groups()
    # Broad, single-word searches must offer the ordinary food first rather
    # than all its preparations. Specific names remain searchable on demand.
    # This is deliberately explicit: auto-collapsing unrelated recipes can
    # conceal nutritionally important carbohydrate differences.
    broad_defaults = {"riz": "riz_blanc_cuit"}
    # Distinguish French pasta "pâte(s)" from meat "pâté": normalization
    # removes accents, so the raw word must be checked before alias routing.
    raw_query = query.strip().casefold()
    if raw_query in {"pâte", "pâtes", "pates", "pate"}:
        broad_defaults["pate"] = "pates_cuites"
        broad_defaults["pates"] = "pates_cuites"
    if normalized in broad_defaults:
        group = next(group for group in groups if group.slug == broad_defaults[normalized])
        item = materialize_group(db, group)
        item["match_score"] = round(matcher(normalized, SimpleNamespace(
            normalized_name=normalize_text(group.name), aliases=[], tags=[]
        )), 4)
        return [item][:limit]

    excluded_codes = {code for group in groups for code in group.codes}
    # All curated entries are kept, except those represented by a group.
    curated = list_search(db, query, 180, scope="curated")
    ranked = []
    for item in curated:
        reference = item.get("reference") or {}
        if reference.get("source") == "Ciqual" and reference.get("external_code") in excluded_codes:
            continue
        if relevant(item.get("display_name") or item["canonical_name"]):
            ranked.append((float(item.get("match_score") or 0), item))
    for group in groups:
        # Accents matter here: pâté (meat spread) is not pâte(s) (pasta).
        # Without this guard, the accent-insensitive fuzzy fallback can
        # still propose the cooked-pasta generic for an explicit "pâté".
        if group.slug == "pates_cuites" and raw_query.split()[0].strip(".,;:!?") in {"pâté", "pâtés"}:
            continue
        if not relevant(group.name):
            continue
        item = materialize_group(db, group)
        mock = SimpleNamespace(normalized_name=normalize_text(group.name), aliases=[], tags=[])
        score = matcher(normalized, mock)
        item["match_score"] = round(score, 4)
        ranked.append((score, item))
    ranked.sort(key=lambda pair: (-pair[0], len(pair[1]["display_name"] or pair[1]["canonical_name"])))
    return [item for score, item in ranked if score > 0][:limit]


def get_generic_reference(db: Session, code: str, version: str | None = None) -> dict | None:
    if version is not None and version != GENERIC_VERSION:
        return None
    group = next((g for g in generic_groups() if g.slug == code), None)
    if group is None:
        return None
    return materialize_group(db, group)
