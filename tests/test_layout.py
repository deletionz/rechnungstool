"""Grundlayout, Theme und Design-System (round 2, Task 6)."""

import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.db import SessionLocal
from app.filament_sorts import sort_key
from app.models import Accessory, FilamentSort
from tests.test_finalize import Recorder, _draft, _finalize

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"

SECTIONS = {
    "/": "Start",
    "/rechnungen": "Rechnungen",
    "/kunden": "Kunden",
    "/artikel": "Artikel",
    "/filament": "Filament",
    "/zubehoer": "Zubehör",
    "/einstellungen": "Einstellungen",
}


def _html_tag(html: str) -> str:
    return re.search(r"<html[^>]*>", html).group(0)


def _sidebar(html: str) -> str:
    start = html.index('id="sidebar"')
    return html[start: html.index("</aside>", start)]


def _stat(html: str, key: str) -> str:
    marker = f'data-stat="{key}"'
    start = html.index(marker)
    return html[html.index(">", start) + 1: html.index("</", start)]


# --- Theme cookie ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["light", "dark"])
def test_theme_cookie_values(auth_client, value):
    auth_client.cookies.set("rt_theme", value)
    html = auth_client.get("/").text
    assert f'data-theme="{value}"' in _html_tag(html)
    # The switch marks the chosen mode as pressed
    assert re.search(rf'data-theme-choice="{value}"[^>]*aria-pressed="true"', html)


@pytest.mark.parametrize("value", ["system", "<script>alert(1)</script>", "DARK", ""])
def test_theme_cookie_system_or_garbage(auth_client, value):
    auth_client.cookies.set("rt_theme", value)
    html = auth_client.get("/").text
    assert "data-theme=" not in _html_tag(html)
    assert "alert(1)" not in html and "DARK" not in html
    assert re.search(r'data-theme-choice="system"[^>]*aria-pressed="true"', html)


def test_theme_cookie_on_login_page(client):
    client.cookies.set("rt_theme", "dark")
    assert 'data-theme="dark"' in _html_tag(client.get("/login").text)


def test_theme_script_sets_cookie_for_a_year():
    base = (STATIC.parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert "rt_theme=" in base and "max-age=31536000" in base.lower()
    assert "samesite=lax" in base.lower() and "path=/" in base.lower()


# --- Sidebar --------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/kunden", "/rechnungen", "/einstellungen"])
def test_sidebar_contains_all_sections_and_marks_active(auth_client, path):
    html = auth_client.get(path).text
    side = _sidebar(html)
    for href, label in SECTIONS.items():
        assert f'href="{href}"' in side and label in side
    assert 'action="/logout"' in side and "Abmelden" in side
    assert side.count('aria-current="page"') == 1
    assert re.search(rf'href="{re.escape(path)}"[^>]*aria-current="page"', side)
    # icons come from the local sprite
    assert 'href="/static/icons.svg#' in side


def test_sidebar_marks_section_for_subpages(auth_client):
    side = _sidebar(auth_client.get("/kunden/neu").text)
    assert re.search(r'href="/kunden"[^>]*aria-current="page"', side)


def test_mobile_menu_button_is_accessible(auth_client):
    html = auth_client.get("/").text
    btn = re.search(r"<button[^>]*data-menu-toggle[^>]*>", html).group(0)
    assert 'aria-expanded="false"' in btn and 'aria-controls="sidebar"' in btn


def test_no_sidebar_when_logged_out(auth_client):
    auth_client.post("/logout")
    html = auth_client.get("/login").text
    assert 'action="/login"' in html
    assert 'id="sidebar"' not in html and 'action="/logout"' not in html


def test_layout_keeps_htmx_config_and_csrf_header(auth_client):
    html = auth_client.get("/").text
    assert 'name="htmx-config"' in html and "responseHandling" in html
    assert '<script src="/static/htmx.min.js"' in html
    assert "hx-headers=" in html and "X-CSRF-Token" in html


# --- Dashboard tiles ------------------------------------------------------------------------


def test_dashboard_tiles(auth_client):
    auth_client.app.state.pdf_renderer = Recorder()
    data_dir = auth_client.app.state.config.data_dir
    today = date.today()
    with SessionLocal() as db:
        invoices = [_finalize(db, _draft(db), data_dir, today=today) for _ in range(6)]
        _finalize(db, _draft(db), data_dir, today=today - timedelta(days=400))  # overdue
        _draft(db)
        _draft(db)
        db.add_all([
            FilamentSort(key=sort_key("A", "PLA", "", "Rot"), source="local", brand="A",
                         material="PLA", color="Rot", remaining_g=100),
            FilamentSort(key=sort_key("A", "PLA", "", "Blau"), source="local", brand="A",
                         material="PLA", color="Blau", remaining_g=900),
            FilamentSort(key=sort_key("A", "PETG", "", "Grau"), source="local", brand="A",
                         material="PETG", color="Grau", remaining_g=None),
            Accessory(name="Schraube M3", stock=2, min_stock=10),
            Accessory(name="Mutter M3", stock=1, min_stock=5),
            Accessory(name="Magnet 5mm", stock=20, min_stock=10),
        ])  # fmt: skip
        db.commit()
        numbers = [inv.number for inv in invoices]

    html = auth_client.get("/").text
    for label in ("Offen", "Überfällig", "Entwürfe", "Filament knapp", "Zubehör knapp"):
        assert label in html
    assert _stat(html, "open-count") == "7"
    assert _stat(html, "overdue-count") == "1"
    assert _stat(html, "draft-count") == "2"
    assert _stat(html, "filament-low-count") == "1"
    assert _stat(html, "accessory-low-count") == "2"
    # Tiles link to the filtered lists
    assert 'href="/rechnungen?status=offen"' in html
    assert 'href="/rechnungen?status=ueberfaellig"' in html
    assert 'href="/filament"' in html and 'href="/zubehoer"' in html

    latest = html[html.index('id="latest-invoices"'):]
    latest = latest[: latest.index("</table>")]
    shown = re.findall(r'href="/rechnungen/\d+">([^<]+)</a>', latest)
    assert len(shown) == 5
    assert numbers[0] not in shown  # the oldest of today's six is cut off
    # every cell carries its column label for the card view on phones
    assert latest.count("<td") == latest.count("data-label=")
    assert "Neue Rechnung" in html


def test_dashboard_without_invoices_says_so(auth_client):
    html = auth_client.get("/").text
    assert "Noch keine Rechnung" in html
    assert _stat(html, "filament-low-count") == "0"


# --- Assets ---------------------------------------------------------------------------------


PAGES = ["/", "/rechnungen", "/kunden", "/kunden/neu", "/artikel", "/artikel/neu", "/filament",
         "/zubehoer", "/zubehoer/neu", "/einstellungen"]  # fmt: skip
EXTERNAL = re.compile(r"""(?:src|href|action|srcset)\s*=\s*["']?\s*(?:https?:)?//""", re.I)


def test_no_external_resources(auth_client, client):
    for path in PAGES:
        r = auth_client.get(path)
        assert r.status_code == 200, path
        assert not EXTERNAL.search(r.text), path
        assert "url(http" not in r.text and "@import" not in r.text, path
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert not re.search(r"url\(\s*['\"]?\s*(?:https?:)?//", css)
    assert "@import" not in css and "@font-face" not in css
    svg = (STATIC / "icons.svg").read_text(encoding="utf-8")
    assert not EXTERNAL.search(svg) and "xlink:href=\"http" not in svg


def test_logged_out_pages_have_no_external_resources(client):
    for path in ("/login", "/setup"):
        r = client.get(path)
        assert not EXTERNAL.search(r.text), path


def test_icon_sprite_has_all_symbols():
    svg = (STATIC / "icons.svg").read_text(encoding="utf-8")
    ids = set(re.findall(r'<symbol[^>]*id="([^"]+)"', svg))
    expected = {"home", "file-text", "users", "box", "spool", "wrench", "settings", "logout",
                "sun", "moon", "monitor", "menu", "plus", "search", "x"}  # fmt: skip
    assert expected <= ids


def test_css_has_no_forbidden_effects():
    css = (STATIC / "app.css").read_text(encoding="utf-8").lower()
    assert "backdrop-filter" not in css
    assert "blur(" not in css
    assert "gradient(" not in css  # no gradients at all, violet or otherwise
    # no glowing coloured shadows: shadows only in neutral black
    for shadow in re.findall(r"box-shadow\s*:\s*([^;]+);", css):
        assert shadow.strip() == "none" or re.fullmatch(
            r"(?:[^,]*rgba\(0,\s*0,\s*0,\s*0?\.\d+\)\s*,?\s*)+", shadow.strip()
        ), shadow


def test_css_uses_the_chosen_palette():
    css = (STATIC / "app.css").read_text(encoding="utf-8").lower()
    # Bambuddy colour world (user decision, Task 9b): background, surfaces, lines, text, muted,
    # Bambu green, Bambuddy blue (darkened for AA), red, amber; light variant
    for color in ("#181c20", "#262c32", "#1e2328", "#363e46", "#f0f4f8", "#9aa5b1", "#00ae42",
                  "#2f6fdb", "#60a5fa", "#f87171", "#facc15", "#f4f6f8", "#ffffff", "#d6dce2",
                  "#1a1f24"):  # fmt: skip
        assert color in css, color
    for old in ("#131821", "#1a2230", "#8fc1e8", "#9fd1b0", "#3b78ab"):  # Stil C is gone
        assert old not in css, old
    assert "prefers-color-scheme: dark" in css
    assert '[data-theme="dark"]' in css and '[data-theme="light"]' in css
    assert "tabular-nums" in css and "@media (max-width: 767" in css


def _block(css: str, start: str) -> str:
    i = css.index(start)
    return css[css.index("{", i) + 1: css.index("}", i)]


def _tokens(block: str) -> list[str]:
    return [line.split("/*")[0].strip() for line in block.splitlines() if line.strip().startswith("--")]


def test_button_colour_meets_aa_in_every_palette():
    css = (STATIC / "app.css").read_text(encoding="utf-8").lower()
    blocks = [_block(css, ":root {"), _block(css, ':root[data-theme="dark"] {'),
              _block(css, ':root:not([data-theme="light"]) {')]
    for block in blocks:
        assert "--btn: #2f6fdb;" in _tokens(block)  # white text 4.75:1 (AA)
    assert "--btn: #3b82f6" not in css  # Bambuddy's own blue: only 3.68:1 with white text


def test_dark_palette_blocks_are_identical():
    """[data-theme="dark"] and the prefers-color-scheme copy must never drift apart."""
    css = (STATIC / "app.css").read_text(encoding="utf-8").lower()
    explicit = _tokens(_block(css, ':root[data-theme="dark"] {'))
    system = _tokens(_block(css, ':root:not([data-theme="light"]) {'))
    assert explicit == system and len(explicit) > 20


def test_tap_targets_of_theme_switch_and_link_buttons():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "min-height: 44px" in _block(css, ".theme-switch button {")
    assert "min-height: 44px" in _block(css, ".link-button {")


def test_field_macro_links_hint_and_error():
    from app.templating import templates

    m = templates.env.get_template("macros.html").module
    html = str(m.field("iban", "IBAN", value="DE", error="Ungültig", hint="Mit Leerzeichen"))
    assert 'aria-describedby="f-iban-hint f-iban-error"' in html
    assert 'id="f-iban-hint"' in html and 'id="f-iban-error"' in html
    assert "aria-describedby" not in str(m.field("name", "Name"))
