from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.auth import SESSION_COOKIE, NotAuthenticated, get_session_user, utcnow
from app.backup import BackupScheduler
from app.clock import set_default_tz
from app.config import DB_FILENAME, Config
from app.csrf import CSRF_COOKIE, is_valid_token, new_token, session_csrf_token, verify_csrf
from app.db import SessionLocal, init_engine, run_migrations
from app.invoices import DraftError
from app.maintenance import remove_empty_drafts
from app.models import ImmutableInvoiceError
from app.routes import accessories as accessory_routes
from app.routes import backup as backup_routes
from app.routes import articles as article_routes
from app.routes import auth as auth_routes
from app.routes import bambuddy as bambuddy_routes
from app.routes import customers as customer_routes
from app.routes import dashboard as dashboard_routes
from app.routes import filament as filament_routes
from app.routes import invoices as invoice_routes
from app.routes import settings as settings_routes
from app.routes import setup as setup_routes
from app.settings_service import get_settings

STATIC_DIR = Path(__file__).parent / "static"
SETUP_OPEN_PATHS = ("/setup", "/static", "/healthz")


def _has_valid_session(token: str) -> bool:
    with SessionLocal() as db:
        return get_session_user(db, token, utcnow()) is not None


def _is_setup_complete() -> bool:
    with SessionLocal() as db:
        return get_settings(db).setup_complete


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    config: Config = app.state.config
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = config.data_dir / DB_FILENAME
    run_migrations(db_path)
    app.state.engine = init_engine(db_path)
    with SessionLocal() as db:
        get_settings(db)  # make sure row 1 exists before concurrent requests
        remove_empty_drafts(db)  # leftovers of v1's "Neue Rechnung" (no customer, no lines)
    scheduler = None
    if config.scheduler:
        scheduler = BackupScheduler(db_path, config.data_dir / "backups", config.tz)
        scheduler.start()
    app.state.scheduler = scheduler
    try:
        yield
    finally:
        if scheduler is not None:
            scheduler.stop()
        app.state.engine.dispose()


def _set_csrf_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE, token, httponly=True, samesite="lax", secure=request.url.scheme == "https"
    )


def create_app(config: Config) -> FastAPI:
    app = FastAPI(title="Rechnungstool", lifespan=_lifespan, dependencies=[Depends(verify_csrf)])
    app.state.config = config
    app.state.setup_complete = False
    set_default_tz(config.tz)  # one clock: model defaults and routes use the configured zone

    @app.middleware("http")
    async def guard(request: Request, call_next) -> Response:
        """CSRF cookie bootstrap and first-run redirect to /setup."""
        path = request.url.path
        session_cookie = request.cookies.get(SESSION_COOKIE)
        bound = False
        if session_cookie and not path.startswith("/static"):
            bound = await run_in_threadpool(_has_valid_session, session_cookie)
        if bound:
            # Authenticated: token derived from the session, cookie is irrelevant.
            token = session_csrf_token(session_cookie)
            fresh = False
        else:
            token = request.cookies.get(CSRF_COOKIE)
            fresh = not is_valid_token(token)
            if fresh:
                token = new_token()
        request.state.csrf_token = token
        request.state.csrf_session_bound = bound

        open_path = any(path == p or path.startswith(p + "/") for p in SETUP_OPEN_PATHS)
        if not open_path and not app.state.setup_complete:
            if await run_in_threadpool(_is_setup_complete):
                app.state.setup_complete = True
            else:
                response: Response = RedirectResponse("/setup", status_code=303)
                if fresh:
                    _set_csrf_cookie(response, request, token)
                return response

        response = await call_next(request)
        if fresh:
            _set_csrf_cookie(response, request, token)
        return response

    # Outermost: honour X-Forwarded-Proto/For from the reverse proxy.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

    @app.exception_handler(NotAuthenticated)
    async def _not_authenticated(request: Request, exc: NotAuthenticated) -> Response:
        if request.headers.get("HX-Request"):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(DraftError)
    async def _not_a_draft(request: Request, exc: DraftError) -> Response:
        return Response(str(exc), status_code=409)

    @app.exception_handler(ImmutableInvoiceError)
    async def _immutable(request: Request, exc: ImmutableInvoiceError) -> Response:
        return Response(str(exc), status_code=409)  # e.g. edit raced with finalizing

    app.include_router(setup_routes.router)
    app.include_router(auth_routes.router)
    app.include_router(dashboard_routes.router)
    app.include_router(settings_routes.router)
    app.include_router(customer_routes.router)
    app.include_router(accessory_routes.router)
    app.include_router(filament_routes.router)
    app.include_router(article_routes.router)
    app.include_router(invoice_routes.router)
    app.include_router(bambuddy_routes.router)
    app.include_router(backup_routes.router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def app_factory() -> FastAPI:
    return create_app(Config.from_env())