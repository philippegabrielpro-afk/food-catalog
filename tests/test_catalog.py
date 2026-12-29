from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.importer as importer_module
from app.catalog import list_search
from app.database import Base
from app.importer import ImportVersionConflict, apply_curated_catalog, import_ciqual
from app.models import Food, NutritionReference


def test_ciqual_import_search_versioning_and_idempotency(tmp_path: Path, monkeypatch):
    source = tmp_path / "ciqual.csv"
    source.write_text(
        "ciqual_code,name_fr,group_name_fr,subgroup_name_fr,carbs_raw,carbs_g_100g,carbs_qualifier\n"
        '9125,"Riz basmati, cuit, sans sel ajouté",céréales,riz,"32,9",32.9,exact\n'
        '9999,"Riz complet, cuit",céréales,riz,"25,8",25.8,exact\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(importer_module, "CIQUAL_VERSION", "test-2025")
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        first = import_ciqual(db, source)
        second = import_ciqual(db, source)
        assert first == {
            "source": "Ciqual",
            "source_version": "test-2025",
            "rows": 2,
            "foods_created": 2,
            "foods_updated": 0,
            "duplicate": False,
        }
        assert second["duplicate"] is True

        matches = list_search(db, "riz basmati cuit", 5)
        assert matches[0]["canonical_name"] == "Riz basmati, cuit, sans sel ajouté"
        assert matches[0]["reference"]["source"] == "Ciqual"
        assert matches[0]["reference"]["carbs_per_100g"] == 32.9
        assert matches[0]["reference"]["source_version"] == "test-2025"

        curated = tmp_path / "curated.csv"
        curated.write_text(
            "ciqual_code,priority,aliases\n"
            '9999,100,"riz brun|riz complet quotidien"\n'
            '9125,80,"riz basmati cuit"\n',
            encoding="utf-8",
        )
        applied = apply_curated_catalog(db, curated)
        assert applied == {"rows": 2, "matched": 2, "missing": 0}
        assert db.get(Food, matches[0]["id"]).search_priority == 80
        curated_match = list_search(db, "riz brun", 5)
        assert curated_match[0]["canonical_name"] == "Riz complet, cuit"

        # Reapplying is non-destructive and must not duplicate curated aliases.
        applied_again = apply_curated_catalog(db, curated)
        assert applied_again == applied
        completed = db.scalar(
            select(Food).where(Food.canonical_name == "Riz complet, cuit")
        )
        assert len([alias for alias in completed.aliases if alias.kind == "curated"]) == 2

        food = db.get(Food, matches[0]["id"])
        for reference in food.references:
            reference.preferred = False
        food.references.append(
            NutritionReference(
                source="manual",
                external_code=f"manual:{food.id}",
                source_version="1",
                carbs_per_100g=31.5,
                raw_value="31.5",
                qualifier="exact",
                preferred=True,
            )
        )
        db.commit()

        monkeypatch.setattr(importer_module, "CIQUAL_VERSION", "test-2026")
        upgraded = import_ciqual(db, source)
        assert upgraded["foods_updated"] == 2
        matches = list_search(db, "riz basmati cuit", 5)
        assert matches[0]["reference"]["source"] == "manual"
        assert matches[0]["reference"]["carbs_per_100g"] == 31.5

        source.write_text(source.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with pytest.raises(ImportVersionConflict):
            import_ciqual(db, source)

    Base.metadata.drop_all(engine)
    engine.dispose()



def test_curated_only_search_preserves_full_catalog_and_food_identity(tmp_path: Path):
    source = tmp_path / "source.csv"
    source.write_text(
        "ciqual_code,name_fr,group_name_fr,subgroup_name_fr,carbs_raw,carbs_g_100g,carbs_qualifier\n"
        '9125,"Riz basmati, cuit, sans sel ajouté",céréales,riz,"32,9",32.9,exact\n'
        '9999,"Riz basmati, cuit, autre variante",céréales,riz,"25,8",25.8,exact\n',
        encoding="utf-8",
    )
    curated = tmp_path / "curated.csv"
    curated.write_text(
        "ciqual_code,priority,aliases\n"
        '9125,100,"Riz basmati cuit"\n',
        encoding="utf-8",
    )
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db, source)
            apply_curated_catalog(db, curated)
            short = list_search(db, "riz basmati cuit", 10, scope="curated")
            assert len(short) == 1
            assert short[0]["display_name"] == "Riz basmati cuit"
            assert short[0]["canonical_name"] == "Riz basmati, cuit, sans sel ajouté"
            assert short[0]["reference"]["external_code"] == "9125"
            full = list_search(db, "riz basmati cuit", 10, scope="all")
            assert len(full) == 2
            assert {food["reference"]["external_code"] for food in full} == {"9125", "9999"}
            with pytest.raises(ValueError):
                list_search(db, "riz", 10, scope="unknown")
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_generic_group_average_provenance_and_reference_retrieval():
    from app.generic import generic_groups, materialize_group, get_generic_reference
    from app.catalog import get_food_by_reference
    from fastapi import HTTPException

    assert len(generic_groups()) >= 5
    assert next(g for g in generic_groups() if g.slug == "betterave").codes == ("20003", "20091")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db)
            result = list_search(db, "betterave", 10, scope="generic")
            assert len(result) == 1
            item = result[0]
            assert item["display_name"] == "Betterave"
            assert item["reference"]["source"] == "FoodCatalogGeneric"
            assert item["reference"]["external_code"] == "betterave"
            assert item["group_source_codes"] == ["20003", "20091"]
            assert item["reference"]["carbs_per_100g"] == pytest.approx((7.13 + 6.34) / 2)
            fetched = get_food_by_reference(db, "FoodCatalogGeneric", "betterave", "1")
            assert fetched["reference"] == item["reference"]
            with pytest.raises(HTTPException) as exc:
                get_food_by_reference(db, "FoodCatalogGeneric", "betterave", "0")
            assert exc.value.status_code == 404
            full = list_search(db, "betterave", 20, scope="all")
            assert len(full) >= 2
            assert all(x["reference"]["source"] == "Ciqual" for x in full)
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_full_catalog_search_excludes_unrelated_fuzzy_matches():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db)
            foods = list_search(db, "betterave", 20, scope="all")
            assert any(item["canonical_name"] == "Betterave rouge, crue" for item in foods)
            assert any(item["canonical_name"] == "Betterave rouge, cuite" for item in foods)
            assert any("salade de betterave" in item["canonical_name"].casefold() for item in foods)
            assert not any("bette ou blette" in item["canonical_name"].casefold() for item in foods)
            assert not any("biscotte" in item["canonical_name"].casefold() for item in foods)
            assert not any("barre céréalière" in item["canonical_name"].casefold() for item in foods)
            assert not any("pêche" in item["canonical_name"].casefold() for item in foods)
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_betterave_query_does_not_confuse_bette_with_beetroot():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db)
            foods = list_search(db, "betterave", 20, scope="all")
            assert len(foods) == 3
            assert all("betterave" in item["canonical_name"].casefold() for item in foods)
            assert [x["display_name"] for x in list_search(db, "betterave", 20, scope="generic")] == ["Betterave"]
            # Prefix autocomplete deliberately still accepts a shorter query ("bette")
            # as a prefix of "betterave"; the full query must remain specific.
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_generic_rice_broad_search_and_precise_variants():
    from app.generic import generic_groups
    assert next(g for g in generic_groups() if g.slug == "riz_blanc_cuit").codes == ("9104", "9105")
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db)
            from app.importer import apply_curated_catalog
            apply_curated_catalog(db)
            broad = list_search(db, "riz", 10, scope="generic")
            assert len(broad) == 1
            assert broad[0]["display_name"] == "Riz blanc cuit"
            assert broad[0]["reference"]["source"] == "FoodCatalogGeneric"
            assert broad[0]["reference"]["carbs_per_100g"] == pytest.approx((33.2 + 31.7) / 2)
            basmati = list_search(db, "riz basmati", 10, scope="generic")
            assert any(item["reference"]["external_code"] == "9125" for item in basmati)
            complete = list_search(db, "riz complet", 10, scope="generic")
            assert any(item["reference"]["external_code"] == "9103" for item in complete)
            full = list_search(db, "riz", 20, scope="all")
            assert len(full) > 1
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()



def test_pasta_names_from_dictation_are_not_confused_with_pate():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            import_ciqual(db)
            from app.importer import apply_curated_catalog
            apply_curated_catalog(db)
            for query in ("Pâte", "Pâtes", "pates", "Pâtes cuites"):
                foods = list_search(db, query, 10, scope="generic")
                assert foods, query
                assert foods[0]["display_name"] == "Pâtes cuites", query
                assert foods[0]["reference"]["source"] == "FoodCatalogGeneric", query
                assert foods[0]["reference"]["external_code"] == "pates_cuites", query
                assert foods[0]["reference"]["carbs_per_100g"] is not None, query
            pate = list_search(db, "Pâté", 10, scope="generic")
            assert not any(
                food["reference"]["source"] == "FoodCatalogGeneric"
                and food["reference"]["external_code"] == "pates_cuites"
                for food in pate
            )
            full = list_search(db, "Pâte", 10, scope="all")
            assert len(full) > 1
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()
