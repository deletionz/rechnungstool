from fastapi import APIRouter, Depends, Request

from app.auth import require_user
from app.models import User
from app.templating import render

router = APIRouter()


@router.get("/")
def dashboard(request: Request, user: User = Depends(require_user)):
    # Placeholder start page; replaced by the real dashboard in a later task.
    return render(request, "pages/dashboard.html", user=user)
