import logging

from fastapi import APIRouter, Cookie, Depends, Response, status
from fastapi.responses import RedirectResponse
from psycopg2.extensions import connection

from app.database import get_db_connection
from app.schemas.user import UserResponse, MessageResponse
from app.handlers.auth_handler import (
    OAuthError,
    handle_get_me,
    handle_google_callback,
    handle_google_login,
)
from app.core.security import (
    get_current_user,
    COOKIE_NAME,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_MAX_AGE_SECONDS,
    OAUTH_COOKIE_PATH,
)
from app.config import settings


logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/google/login")
def google_login():
    """
    Starts Google SSO: stores a random `state` in a short-lived cookie and
    redirects the browser to Google's consent screen.
    """
    auth_url, state = handle_google_login()

    # Cookies must be set on the returned response object, not an injected `Response`.
    response = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    response.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=state,
        max_age=OAUTH_STATE_MAX_AGE_SECONDS,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        path=OAUTH_COOKIE_PATH,
    )
    return response


@router.get("/google/callback")
def google_callback(
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
        oauth_state: str | None = Cookie(default=None, alias=OAUTH_STATE_COOKIE),
        conn: connection = Depends(get_db_connection)):
    """
    Google redirects the browser here after the consent screen.
    """
    try:
        access_token = handle_google_callback(
            conn=conn, code=code, state=state, cookie_state=oauth_state, error=error,
        )
    except OAuthError as e:
        logger.warning("Google SSO failed: %s", e)
        response = RedirectResponse(
            url=f"{settings.FRONTEND_URL}/login?error=google_auth_failed",
            status_code=status.HTTP_302_FOUND,
        )
    else:
        response = RedirectResponse(url=settings.FRONTEND_URL, status_code=status.HTTP_302_FOUND)
        response.set_cookie(
            key=COOKIE_NAME,
            value=access_token,
            max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            httponly=True,
            secure=settings.COOKIE_SECURE,
            samesite="lax",
            path="/",
        )

    # The state is single-use: clear it on success AND failure.
    response.delete_cookie(
        key=OAUTH_STATE_COOKIE,
        path=OAUTH_COOKIE_PATH,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
    )
    return response


@router.post("/logout", response_model=MessageResponse)
def logout(response: Response):
    """
    Clears the auth cookie. Works even if the token is missing or expired.
    """
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.COOKIE_SECURE,  # must match the cookie set at login; True in production
        samesite="lax",
    )
    return {"status": "success", "message": "Logged out successfully"}

@router.get("/me", response_model=UserResponse)
def get_me(current_user: dict = Depends(get_current_user)):
    """
        Protected Endpoint: Returns current user details. Requires JWT in cookie.
    """
    return handle_get_me(current_user=current_user)
