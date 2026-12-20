"""Price resolution through filament sorts (round 2, Task 4)."""

from datetime import datetime
from decimal import Decimal

import pytest

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.filaments import (
    FilamentOption,
    NoFilamentPrice,
    list_filaments,
    match_filament,
    resolve_filament_price,
)
from app.invoices import add_line_from_article, create_draft, draft_totals
from app.models import Article, FilamentSort

D = Decimal
NOW = datetime(2026, 12, 19, 12, 0)


def _sort(db, source="local", brand="", material="PLA", subtype="", color="", price="22.50",
          **over) -> FilamentSort:  # fmt: skip
    row = FilamentSort(
        key=sort_key(brand, material, subtype, color), source=source, brand=brand,
        material=material, subtype=subtype, color=color,
        price_per_kg=None if price is None else D(price), **over,
    )  # fmt: skip
    db.add(row)
    db.commit()
    return row


def _art(key, fallback="18", **over) -> Article:
    fields = dict(kind="print", name="X", grams=D("100"), print_minutes=60, labor_minutes=0,
                  pieces_per_plate=1, filament_source="sort", filament_ref=key,
                  filament_name="alt", filament_price_per_kg=None if fallback is None else D(fallback))  # fmt: skip
    fields.update(over)
    return Article(**fields)


def test_article_price_from_sort(client):
    with SessionLocal() as db:
        s = _sort(db, brand="Musterfila", material="PLA", color="Weiß", price="22.50")
        art = _art(s.key)
        assert resolve_filament_price(db, art, None) == D("22.50")
        assert art.filament_price_per_kg == D("22.50")  # fallback follows the live price
        assert art.filament_name == "Musterfila PLA Weiß"
        assert art.needs_filament_reassign is False


def test_bambuddy_sort_wins_over_local_sort_with_same_key(client):
    with SessionLocal() as db:
        local = _sort(db, material="PLA", price="20")
        _sort(db, source="bambuddy", material="PLA", price="25")
        assert resolve_filament_price(db, _art(local.key), None) == D("25")


def test_stale_sort_still_prices(client):
    with SessionLocal() as db:
        s = _sort(db, source="bambuddy", brand="Musterfila", price="25", stale=True)
        assert resolve_filament_price(db, _art(s.key), None) == D("25")


def test_sort_without_price_uses_fallback_then_problem(client):
    with SessionLocal() as db:
        s = _sort(db, source="bambuddy", material="TPU", price=None)
        assert resolve_filament_price(db, _art(s.key, fallback="18"), None) == D("18")
        with pytest.raises(NoFilamentPrice):
            resolve_filament_price(db, _art(s.key, fallback=None), None)
        gone = _art("gibt|es|nicht|", fallback="17")  # sort deleted: fallback
        assert resolve_filament_price(db, gone, None) == D("17")
        # without any price the draft line is a problem (no crash, not finalizable)
        art = _art(s.key, fallback=None)
        db.add(art)
        db.commit()
        inv = create_draft(db, NOW)
        add_line_from_article(db, inv, art, 1)
        totals = draft_totals(db, inv, None)
        assert totals.has_problems and "Kein Filamentpreis" in totals.lines[0].problem


@pytest.mark.parametrize("source, ref", [("bambuddy", "7"), ("local", "3"), ("sort", None), (None, None)])
def test_legacy_article_prices_from_fallback_only(client, source, ref):
    with SessionLocal() as db:
        _sort(db, material="PLA", price="99")
        art = _art(ref, filament_source=source)
        art.filament_ref = ref
        assert art.needs_filament_reassign is True
        assert resolve_filament_price(db, art, None) == D("18")
        art.filament_price_per_kg = None
        with pytest.raises(NoFilamentPrice):
            resolve_filament_price(db, art, None)


def test_fixed_article_never_needs_reassign():
    assert Article(kind="fixed", name="Service").needs_filament_reassign is False


def test_list_filaments_from_sorts_without_client(client):
    with SessionLocal() as db:
        _sort(db, source="bambuddy", brand="Musterfila", material="PLA", subtype="Basic",
              color="Weiß", price="22.9", price_mismatch=True)  # fmt: skip
        _sort(db, source="bambuddy", brand="Musterfila", material="PETG", color="Grau",
              price="26", stale=True)  # fmt: skip
        _sort(db, source="bambuddy", brand="Musterfila", material="TPU", price=None)
        _sort(db, material="PLA Lokal", price="19", remaining_g=None)
        options, note = list_filaments(db, None)
    assert note is None
    assert all(isinstance(o, FilamentOption) and o.source == "sort" for o in options)
    by_name = {o.name: o for o in options}
    pla = by_name["Musterfila PLA Basic Weiß"]
    assert pla.ref == sort_key("Musterfila", "PLA", "Basic", "Weiß")
    assert pla.price_per_kg == D("22.9") and pla.group == "Bambuddy" and pla.selectable
    assert "Preise weichen ab" in pla.note
    assert "nicht mehr in Bambuddy" in by_name["Musterfila PETG Grau"].note
    tpu = by_name["Musterfila TPU"]
    assert tpu.price_per_kg is None and not tpu.selectable and "ohne Preis" in tpu.note
    local = by_name["PLA Lokal"]
    assert local.group == "Lokal" and local.note is None


def _opt(material, color, price="20", rgba=None) -> FilamentOption:
    key = sort_key("M", material, "", color)
    return FilamentOption("sort", key, f"M {material} {color}", None if price is None else D(price),
                          material=material, color=color, rgba=rgba)  # fmt: skip


def test_match_filament_only_when_exactly_one_sort_matches():
    opts = [_opt("PETG", "Grau"), _opt("PLA", "Weiß", rgba="FFFFFFFF"), _opt("PLA", "Schwarz"),
            _opt("TPU", "Rot", price=None)]  # fmt: skip
    assert match_filament(opts, "pla", "weiß").color == "Weiß"  # casefold, equal color name
    assert match_filament(opts, "PLA", "#FFFFFF").color == "Weiß"  # hex against the sort's rgba
    assert match_filament(opts, "PLA", "#FAFAFA").color == "Weiß"  # near
    assert match_filament(opts, "PLA", "#123456") is None  # no color hit
    assert match_filament(opts, "petg", "#202020") is None  # only sort of the material: no guess
    assert match_filament(opts, "TPU", "Rot") is None  # no price: never preselected
    assert match_filament(opts, "ABS", None) is None
    assert match_filament(opts, None, None) is None
    assert match_filament(opts, "PLA", None) is None  # no color given


def test_match_filament_ambiguous_or_foreign_brand_is_not_preselected():
    a = FilamentOption("sort", "a", "Bambu PLA Rot", D("20"), material="PLA", color="Rot",
                       rgba="FF0000FF", brand="Bambu")  # fmt: skip
    b = FilamentOption("sort", "b", "Polymaker PLA Rot", D("20"), material="PLA", color="Rot",
                       rgba="FF0000FF", brand="Polymaker")  # fmt: skip
    assert match_filament([a, b], "PLA", "#FF0000") is None  # two candidates
    assert match_filament([a, b], "PLA", "#FF0000", brand="Bambu") is a  # brand disambiguates
    assert match_filament([b], "PLA", "#FF0000", brand="Bambu") is None  # brand not in stock


def _spool_client(mock, price=31.5):
    from app.bambuddy import BambuddyClient

    base = "http://bambuddy.test:8000"
    route = mock.get(f"{base}/api/v1/inventory/spools").respond(json=[
        {"id": 1, "brand": "Musterfila", "material": "PLA", "subtype": "", "color_name": "Weiß",
         "rgba": None, "label_weight": 1000, "weight_used": 0, "cost_per_kg": price},
    ])  # fmt: skip
    return BambuddyClient(base, "bb_testkey_0000"), route


def test_refresh_sorts_leaves_pending_changes_of_the_session_alone(client):
    import respx

    from app.filaments import refresh_sorts

    key = sort_key("Musterfila", "PLA", "", "Weiß")
    with SessionLocal() as db, respx.mock as mock:
        bb, route = _spool_client(mock)
        art = _art(key, name="Vorher")
        db.add(art)
        db.commit()
        art.name = "Nicht gespeichert"  # pending, must neither be committed nor discarded
        assert refresh_sorts(db, bb) is None and route.call_count == 1
        assert art.name == "Nicht gespeichert" and art in db.dirty
        assert resolve_filament_price(db, art, bb) == D("31.5")  # synced sort is visible
        db.rollback()
        assert db.get(Article, art.id).name == "Vorher"


def test_refresh_sorts_does_not_sync_while_the_session_holds_the_write_lock(client):
    import respx

    from app.db import lock_for_write
    from app.filaments import refresh_sorts

    with SessionLocal() as db, respx.mock(assert_all_called=False) as mock:
        bb, route = _spool_client(mock)
        lock_for_write(db)
        assert refresh_sorts(db, bb) is None  # no wait for our own lock, no request
        assert route.call_count == 0
        db.rollback()


def test_match_filament_two_color_hits_are_ambiguous():
    hex_first = _opt("PLA", "Grau", rgba="FFFFFFFF")  # rgba equals the wanted hex
    named = _opt("PLA", "#ffffff")
    assert match_filament([hex_first, named], "PLA", "#FFFFFF") is None
    assert match_filament([hex_first], "PLA", "#FFFFFF") is hex_first  # alone it works


def _render_select(filaments, selected):
    from app.templating import templates

    return templates.get_template("partials/filament_select.html").render(
        filaments=filaments, selected_filament=selected, errors={}, filament_note=None,
        format_eur=lambda v: str(v),
    )


def test_select_shows_placeholder_when_selection_matches_no_option():
    opts = [_opt("PLA", "Weiß"), _opt("PETG", "Grau")]
    for selected in ("", "sort:verschwunden|pla||x", "local:7"):
        html = _render_select(opts, selected)
        assert '<option value="" selected>– bitte wählen –</option>' in html, selected
    # a matching selection keeps its option selected and shows no placeholder
    html = _render_select(opts, opts[1].value)
    assert "bitte wählen" not in html
    assert f'value="{opts[1].value}" selected' in html
