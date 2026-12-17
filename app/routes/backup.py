from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from app.auth import require_user
from app.backup import export_zip
from app.config import DB_FILENAME
from app.models import User

router = APIRouter()


def _today_stamp(tz: str) -> str:
    try:
        now = datetime.now(ZoneInfo(tz))
    except (ZoneInfoNotFoundError, ValueError):
        now = datetime.now()
    return now.strftime("%Y%m%d")


@router.get("/backup/export")
async def export(request: Request, user: User = Depends(require_user)) -> Response:
    config = request.app.state.config
    path = await run_in_threadpool(export_zip, config.data_dir / DB_FILENAME, config.data_dir)
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"rechnungstool-export-{_today_stamp(config.tz)}.zip",
        background=BackgroundTask(path.unlink, missing_ok=True),
        headers={"Cache-Control": "no-store"},
    )
