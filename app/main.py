from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import Config
from app.db import init_engine, run_migrations

STATIC_DIR = Path(__file__).parent / "static"
DB_FILENAME = "rechnungstool.sqlite3"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    config: Config = app.state.config
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = config.data_dir / DB_FILENAME
    run_migrations(db_path)
    app.state.engine = init_engine(db_path)
    yield
    app.state.engine.dispose()


def create_app(config: Config) -> FastAPI:
    app = FastAPI(title="Rechnungstool", lifespan=_lifespan)
    app.state.config = config

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def app_factory() -> FastAPI:
    return create_app(Config.from_env())