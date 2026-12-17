import secrets
from urllib.parse import urlencode

import jwt
import requests
from psycopg2 import errors
from psycopg2.extensions import connection

from app.config import settings
from app.core.security import create_access_token

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
GOOGLE_HTTP_TIMEOUT_SECONDS = 10

# Module-level so Google's public keys are cached across requests.
_google_jwks_client = jwt.PyJWKClient(GOOGLE_JWKS_URL, timeout=GOOGLE_HTTP_TIMEOUT_SECONDS)


class OAuthError(Exception):
    """Any failure during the Google SSO callback."""


def handle_google_login() -> tuple[str, str]:
    """Builds the Google consent-screen URL. Returns (auth_url, state)."""
    state = secrets.token_urlsafe(32)

    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    }
    auth_url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
    return auth_url, state


def _exchange_code_for_id_token(code: str) -> str:
    """Server-to-server call: trades the one-time code for Google's id_token."""
    try:
        response = requests.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "redirect_uri": settings.GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            },
            timeout=GOOGLE_HTTP_TIMEOUT_SECONDS,
        )
    except requests.RequestException as e:
        raise OAuthError(f"Token request failed: {e}") from e

    if response.status_code != 200:
        raise OAuthError(f"Token exchange rejected ({response.status_code}): {response.text}")

    id_token = response.json().get("id_token")
    if not id_token:
        raise OAuthError("Token response has no id_token")

    return id_token


def _verify_google_id_token(id_token: str) -> dict:
    """Checks signature, iss, aud, exp and email_verified. Returns the trusted claims."""
    try:
        signing_key = _google_jwks_client.get_signing_key_from_jwt(id_token)
        claims = jwt.decode(
            id_token,
            signing_key.key,
            algorithms=["RS256"],
            audience=settings.GOOGLE_CLIENT_ID,
            issuer=GOOGLE_ISSUERS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as e:
        raise OAuthError(f"Invalid id_token: {e}") from e

    if claims.get("email_verified") is not True or not claims.get("email"):
        raise OAuthError("Google email missing or not verified")

    return claims


def _upsert_google_user(conn: connection, claims: dict) -> dict:
    """Creates the user on first login, refreshes email/name on later logins."""
    google_sub = claims["sub"]
    email = claims["email"]
    full_name = claims.get("name") or email.split("@")[0]

    upsert_user_query = """
        INSERT INTO users (google_sub, email, full_name)
        VALUES (%s, %s, %s)
        ON CONFLICT (google_sub)
        DO UPDATE
        SET email = EXCLUDED.email,
            full_name = EXCLUDED.full_name
        RETURNING id, full_name, email, is_active, created_at;
    """

    cursor = conn.cursor()
    try:
        cursor.execute(upsert_user_query, (google_sub, email, full_name))
        user = cursor.fetchone()
        conn.commit()
    except errors.UniqueViolation as e:
        # Only users.email can clash here: same email, different Google account.
        conn.rollback()
        raise OAuthError(f"Email {email} is already linked to another Google account") from e
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()

    if not user["is_active"]:
        raise OAuthError(f"User {user['id']} is deactivated")

    return user


def handle_google_callback(
        conn: connection,
        code: str | None,
        state: str | None,
        cookie_state: str | None,
        error: str | None) -> str:
    """Runs the whole Google callback. Returns OUR access token. Raises OAuthError on any problem."""
    # 5a: CSRF check
    if error:
        raise OAuthError(f"Google returned error: {error}")

    if not code or not state or not cookie_state:
        raise OAuthError("Missing code, state or state cookie")

    # Bytes avoid a TypeError on non-ASCII input; compare_digest is constant-time.
    if not secrets.compare_digest(state.encode(), cookie_state.encode()):
        raise OAuthError("State mismatch")

    # 5b: code -> id_token
    id_token = _exchange_code_for_id_token(code)

    # 5c: id_token -> trusted identity
    claims = _verify_google_id_token(id_token)

    # 5d: identity -> HireFlow user row
    user = _upsert_google_user(conn, claims)

    # 5e: HireFlow session (Google's id_token is discarded from here on)
    return create_access_token({"sub": str(user["id"])})


def handle_get_me(current_user: dict) -> dict:
    """Returns profile data for authenticated user."""
    return current_user
