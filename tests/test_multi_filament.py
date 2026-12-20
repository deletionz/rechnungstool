"""Round 3: multi-color articles (article_filaments), migration 0004, filament detection on import."""

import sqlite3
from decimal import Decimal

import httpx
import pytest
from alembic import command

from app.bambuddy import BambuddyClient
from app.db import SessionLocal, run_migrations
from app.filaments import article_price, filament_rows
from app.models import Article, ArticleFilament
from sqlalchemy import select
from tests.test_bambuddy_routes import (
    BASE, KEY, PETG_KEY, PLA_KEY, SPOOLS, _article, _mock_archives, _new_form,
    _val, configured, fixture, mock, spools,
)  # noqa: F401  (fixtures)

D = Decimal
BLACK_KEY = None  # set from sort_key below

from app.filament_sorts import sort_key  # noqa: E402

BLACK_KEY = sort_key("Musterfila", "PLA", "", "Schwarz")  # 21,00 in spools_pricing.json


def _requirements(mock, archive_id, name="filament_requirements.json"):
    mock.get(f"/api/v1/archives/{archive_id}/filament-requirements").respond(json=fixture(name))


def _selected_values(html: str) -> list[str]:
    """`value` of the selected option of every filament select, "" for the placeholder."""
    out = []
    for block in html.split('name="filament"')[1:]:
        select_html = block.split("</select>")[0]
        chosen = [o for o in select_html.split("<option")[1:] if " selected" in o.split(">")[0]]
        out.append(chosen[0].split('value="')[1].split('"')[0] if chosen else "")
    return out


# ---- migration 0004 -----------------------------------------------------------------------


def test_migration_0004_copies_single_filament_into_one_row(tmp_path):
    from tests.test_migration_v2 import _alembic_cfg, _rows

    db_path = tmp_path / "v3.sqlite3"
    command.upgrade(_alembic_cfg(db_path), "0003")
    con = sqlite3.connect(db_path)
    cols = ("(kind, name, unit, grams, print_minutes, labor_minutes, pieces_per_plate,"
            " filament_source, filament_ref, filament_name, filament_price_per_kg, rounding_enabled)")
    con.execute(f"INSERT INTO articles {cols} VALUES ('print', 'Vase', 'Stück', '42.5', 120, 0, 4,"
                " 'sort', '|pla||weiss', 'PLA Weiß', '22.9', 1)")
    con.execute(f"INSERT INTO articles {cols} VALUES ('print', 'Alt', 'Stück', '10', 60, 0, 1,"
                " 'local', '3', 'PLA', '20', 1)")
    con.execute("INSERT INTO articles (kind, name, unit, fixed_price, rounding_enabled)"
                " VALUES ('fixed', 'Pauschale', 'pauschal', '5', 1)")
    con.commit()
    con.close()

    run_migrations(db_path)

    con = sqlite3.connect(db_path)
    assert _rows(
        con,
        "SELECT a.name, f.position, f.grams, f.filament_source, f.filament_ref, f.filament_name,"
        " f.filament_price_per_kg FROM article_filaments f JOIN articles a ON a.id = f.article_id"
        " ORDER BY a.name",
    ) == [
        ("Alt", 0, "10", "local", "3", "PLA", "20"),
        ("Vase", 0, "42.5", "sort", "|pla||weiss", "PLA Weiß", "22.9"),
    ]  # the fixed-price article has no row
    assert _rows(con, "SELECT grams, filament_ref FROM articles WHERE name = 'Vase'") == [
        ("42.5", "|pla||weiss")]  # the article itself is untouched
    con.close()


# ---- price: sum over the sorts ------------------------------------------------------------


def test_material_cost_is_the_sum_over_all_filaments(configured, spools):
    aid = _article()  # legacy: one 42,5 g row via the article's own columns
    with SessionLocal() as db:
        article = db.get(Article, aid)
        single = article_price(db, article, None)
        db.add_all([
            ArticleFilament(article_id=aid, position=0, grams=D("30"), filament_source="sort",
                            filament_ref=PLA_KEY, filament_name="a", filament_price_per_kg=D("18")),
            ArticleFilament(article_id=aid, position=1, grams=D("12.5"), filament_source="sort",
                            filament_ref=PETG_KEY, filament_name="b", filament_price_per_kg=D("30")),
        ])
        db.commit()
        multi = article_price(db, article, None)
        assert len(filament_rows(db, article)) == 2
        assert multi.material == D("30") * D("18") / 1000 + D("12.5") * D("30") / 1000
        assert multi.material != single.material


def test_article_form_saves_several_filament_rows(configured, spools):
    form = {
        "kind": "print", "name": "Bunt", "unit": "Stück", "print_minutes": "60",
        "labor_minutes": "0", "pieces_per_plate": "1",
    }
    r = configured.post("/artikel", data={**form, "grams": ["30", "12,5"],
                                          "filament": [f"sort:{PLA_KEY}", f"sort:{BLACK_KEY}"]},
                        follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        art = db.scalars(select(Article).where(Article.name == "Bunt")).one()
        rows = filament_rows(db, art)
        assert [(x.grams, x.filament_ref) for x in rows] == [(D("30"), PLA_KEY), (D("12.5"), BLACK_KEY)]
        assert art.grams == D("42.5") and art.filament_ref == PLA_KEY  # total and first row
    page = configured.get(f"/artikel/{art.id}/bearbeiten").text
    assert _selected_values(page) == [f"sort:{PLA_KEY}", f"sort:{BLACK_KEY}"]
    assert page.count('name="grams"') == 2
    missing = configured.post("/artikel", data={**form, "name": "X", "grams": ["30", "5"],
                                                "filament": [f"sort:{PLA_KEY}", ""]})
    assert missing.status_code == 422  # second row without a sort


# ---- import: detection --------------------------------------------------------------------


def test_import_single_color_is_preselected_with_source(configured, mock, spools, make_draft):
    _mock_archives(mock)
    _requirements(mock, 101)
    page = configured.get(f"/bambuddy/import/101?rechnung={make_draft()}").text
    assert _selected_values(page) == [f"sort:{PLA_KEY}"]
    assert "aus Bambuddy erkannt: Musterfila PLA Weiß" in page and 'value="42,5"' in page


def test_import_multi_color_gives_one_row_per_filament(configured, mock, spools, make_draft):
    _mock_archives(mock)
    _requirements(mock, 101, "filament_requirements_multi.json")
    page = configured.get(f"/bambuddy/import/101?rechnung={make_draft()}").text
    # white and black PLA are in stock; red PETG from a foreign tray is not
    assert _selected_values(page) == [f"sort:{PLA_KEY}", f"sort:{BLACK_KEY}", ""]
    assert page.count('name="grams"') == 3
    assert 'value="30"' in page and 'value="12,5"' in page and 'value="5"' in page
    assert "nicht eindeutig erkannt: PETG, #FF0000 – bitte wählen" in page


def test_import_foreign_filament_is_not_preselected(configured, mock, spools, make_draft):
    _mock_archives(mock)
    data = fixture("filament_requirements.json")
    data["filaments"][0]["tray_info_idx"] = "GFA00"  # Bambu preset, but only Musterfila in stock
    mock.get("/api/v1/archives/101/filament-requirements").respond(json=data)
    page = configured.get(f"/bambuddy/import/101?rechnung={make_draft()}").text
    assert _selected_values(page) == [""] and "nicht eindeutig erkannt" in page


def test_import_without_filament_data_has_no_preselection(configured, mock, spools, make_draft):
    _mock_archives(mock, {101: {"filament_type": None, "filament_color": None}})
    page = configured.get(f"/bambuddy/import/101?rechnung={make_draft()}").text
    assert _selected_values(page) == [""] and "keine Filamentdaten im Archiv" in page
    assert " required" in page.split('name="filament"')[1].split(">")[0] + " required"


def test_import_creates_multi_color_article(configured, mock, spools, make_draft):
    _mock_archives(mock)
    iid = make_draft()
    data = _new_form(iid, grams=["30", "12,5"], filament=[f"sort:{PLA_KEY}", f"sort:{BLACK_KEY}"])
    r = configured.post("/bambuddy/import/101/neu", data=data, follow_redirects=False)
    assert r.status_code == 303
    with SessionLocal() as db:
        art = db.scalars(select(Article)).one()
        assert [x.grams for x in filament_rows(db, art)] == [D("30"), D("12.5")]
        assert art.grams == D("42.5")


def test_requirements_failure_gives_empty_list(mock):
    client = BambuddyClient(BASE, KEY)
    mock.get("/api/v1/archives/5/filament-requirements").respond(403)
    assert client.get_filament_requirements(5) == []
    mock.get("/api/v1/archives/6/filament-requirements").mock(side_effect=httpx.ConnectError("x"))
    assert BambuddyClient(BASE, KEY).get_filament_requirements(6) == []
    mock.get("/api/v1/archives/7/filament-requirements").respond(json={"filaments": "kaputt"})
    assert BambuddyClient(BASE, KEY).get_filament_requirements(7) == []


def test_requirements_parse_fixture(mock):
    _requirements(mock, 101, "filament_requirements_multi.json")
    reqs = BambuddyClient(BASE, KEY).get_filament_requirements(101)
    assert [(r.type, r.color, r.grams, r.slot_id, r.brand) for r in reqs] == [
        ("PLA", "#FFFFFF", D("30.0"), 1, None), ("PLA", "#000000", D("12.5"), 2, None),
        ("PETG", "#FF0000", D("5.0"), 4, None),
    ]
