from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.config import Config

STATIC_DIR = Path(__file__).parent / "static"


def create_app(config: Config) -> FastAPI:
    app = FastAPI(title="Rechnungstool")
    app.state.config = config

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def app_factory() -> FastAPI:
    return create_app(Config.from_env())