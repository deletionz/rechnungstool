from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

THEME_COOKIE = "rt_theme"
THEMES = ("light", "dark", "system")

# Sidebar: (section, href, label, icon); sub-paths mark their section active.
NAV = (
    ("start", "/", "Start", "home"),
    ("rechnungen", "/rechnungen", "Rechnungen", "file-text"),
    ("kunden", "/kunden", "Kunden", "users"),
    ("artikel", "/artikel", "Artikel", "box"),
    ("filament", "/filament", "Filament", "spool"),
    ("zubehoer", "/zubehoer", "Zubehör", "wrench"),
    ("einstellungen", "/einstellungen", "Einstellungen", "settings"),
)
# Pages that belong to a section without sharing its URL prefix
_SECTION_ALIASES = {"bambuddy": "artikel", "backup": "einstellungen"}
templates.env.globals["NAV"] = NAV


def theme_from(request: Request) -> str:
    """The theme cookie, or "system" for anything unknown (never echoed)."""
    value = request.cookies.get(THEME_COOKIE, "")
    return value if value in THEMES else "system"


def nav_section(path: str) -> str:
    first = path.strip("/").split("/", 1)[0]
    if not first:
        return "start"
    first = _SECTION_ALIASES.get(first, first)
    return first if any(first == key for key, *_ in NAV) else ""


def render(request: Request, name: str, status_code: int = 200, **context: object) -> HTMLResponse:
    """Render a template with the CSRF token, current user, theme and nav section preset."""
    context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("theme", theme_from(request))
    context.setdefault("nav_active", nav_section(request.url.path))
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def wants_partial(request: Request) -> bool:
    """True for htmx requests that swap a region (not for a history restore, which needs the page)."""
    return (
        request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-History-Restore-Request") != "true"
    )


def render_results(
    request: Request, page: str, partial: str, status_code: int = 200, **context: object
) -> HTMLResponse:
    """A list page; for live search (htmx) only the result region. Responses vary by HX-Request."""
    response = render(request, partial if wants_partial(request) else page, status_code, **context)
    response.headers["Vary"] = "HX-Request"
    return response
