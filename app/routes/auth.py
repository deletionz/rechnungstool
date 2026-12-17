from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import (
    SESSION_COOKIE,
    LoginLocked,
    end_session,
    get_session_user,
    login,
    set_session_cookie,
    utcnow,
)
from app.db import get_db
from app.templating import render

router = APIRouter()


@router.get("/login")
def login_form(request: Request, db: Session = Depends(get_db)) -> Response:
    if get_session_user(db, request.cookies.get(SESSION_COOKIE), utcnow()):
        return RedirectResponse("/", status_code=303)
    return render(request, "pages/login.html", error=None, username="")


@router.post("/login")
def login_submit(
    request: Request,
    db: Session = Depends(get_db),
    username: str = Form(""),
    password: str = Form(""),
) -> Response:
    username = username.strip()
    try:
        token = login(db, username, password, utcnow())
    except LoginLocked:
        error = "Zu viele Fehlversuche. Bitte in 5 Minuten erneut versuchen."
        return render(request, "pages/login.html", 429, error=error, username=username)
    if token is None:
        error = "Benutzername oder Passwort ist falsch."
        return render(request, "pages/login.html", 200, error=error, username=username)
    response = RedirectResponse("/", status_code=303)
    set_session_cookie(response, request, token)
    return response


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    end_session(db, request.cookies.get(SESSION_COOKIE))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response
