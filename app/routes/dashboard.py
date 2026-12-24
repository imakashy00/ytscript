from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.errors import ApiError
from app.core.security import csrf_protect
from app.core.templates import temp
from app.models.user import User
from app.services import api_keys, transcripts, usage
from app.services.account import get_subscription_state_for_user
from app.services.dependencies import current_user

dash_router = APIRouter()

Database = Annotated[AsyncSession, Depends(get_db)]


async def signed_in_user(
    user: Annotated[User | None, Depends(current_user)],
) -> User:
    if user is None:
        raise HTTPException(401, "Authentication required")
    return user


SignedInUser = Annotated[User, Depends(signed_in_user)]


@dash_router.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    db: Database,
    user: Annotated[User | None, Depends(current_user)] = None,
):
    """Signed out: the landing page. Signed in: the dashboard."""
    if not user:
        return temp.TemplateResponse(
            request,
            "index.html",
            {"signin_error": request.query_params.get("error") == "signin"},
        )
    billing = await get_subscription_state_for_user(db, user)
    return temp.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "page": "dashboard",
            "usage": await usage.get_usage(db, user.id, user.subscription),
            "keys": await api_keys.list_keys(db, user.id),
            "max_keys": api_keys.MAX_KEYS,
            **billing,
        },
    )


@dash_router.post(
    "/api-keys", response_class=HTMLResponse, dependencies=[Depends(csrf_protect)]
)
async def create_api_key(
    request: Request,
    db: Database,
    user: SignedInUser,
    name: Annotated[str, Form(max_length=60)] = "",
):
    new_key = error = None
    try:
        new_key = await api_keys.create_key(db, user.id, name)
    except ApiError as exc:
        error = exc.message
    return temp.TemplateResponse(
        request,
        "partials/api_keys.html",
        {
            "keys": await api_keys.list_keys(db, user.id),
            "max_keys": api_keys.MAX_KEYS,
            "new_key": new_key,
            "error": error,
        },
    )


@dash_router.post("/api-keys/{key_id}/revoke", dependencies=[Depends(csrf_protect)])
async def revoke_api_key(key_id: UUID, db: Database, user: SignedInUser):
    await api_keys.revoke_key(db, user.id, key_id)
    return RedirectResponse("/#api-keys", status_code=303)


@dash_router.post(
    "/try", response_class=HTMLResponse, dependencies=[Depends(csrf_protect)]
)
async def try_transcript(
    request: Request,
    db: Database,
    user: SignedInUser,
    url: Annotated[str, Form(max_length=2048)] = "",
    language: Annotated[str, Form(max_length=64)] = "en",
):
    """The dashboard form. Same service, limits and price as the API."""
    context = {}
    try:
        await api_keys.limit_requests(db, user.id, user.subscription)
        context["result"] = await transcripts.serve(
            db, user.id, user.subscription, url=url, language=language.strip() or "en"
        )
    except ApiError as exc:
        context["error"] = exc
    return temp.TemplateResponse(request, "partials/try_result.html", context)
