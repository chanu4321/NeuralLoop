"""Signing in with Google for the Drive library (GoogleOAuth.swift): OAuth 2.0 for installed apps with PKCE.
The app asks only for its own hidden app folder in Drive plus the person's email and name (shown in Settings →
Sync). On Windows the answer comes back to a one-time page on this PC (a loopback address), which is how
Google signs in desktop apps; the Mac and iPad use their own redirect scheme instead.

The account that syncs the library can be a different one from the account NotebookLM uses (whose Drive may
be full, say): the sign-in always lets the person choose."""

import base64
import hashlib
import json
import secrets
import string
from urllib.parse import urlencode

SCOPES = ("openid", "email", "profile", "https://www.googleapis.com/auth/drive.appdata")
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
_ALPHABET = string.ascii_letters + string.digits + "-._~"


def random_string(length: int) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def begin(client_id: str, redirect_uri: str, login_hint: str | None = None) -> dict:
    """A fresh sign-in: a one-time secret (PKCE verifier), a state to match the answer, and Google's page.
    `prompt=select_account` means Google always asks which account, even with one signed in already."""
    verifier, state = random_string(64), random_string(24)
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "code_challenge": challenge(verifier),
        "code_challenge_method": "S256",
        "state": state,
        "access_type": "offline",
        "prompt": "select_account consent",
    }
    hint = (login_hint or "").strip()
    if hint:
        query["login_hint"] = hint
    return {"verifier": verifier, "state": state, "url": f"{AUTH}?{urlencode(query)}"}


def answer(query: dict[str, list[str]], state: str) -> tuple[str | None, str | None]:
    """(code, error) from Google's redirect, if it belongs to this sign-in (the state must match)."""
    if (query.get("state") or [""])[0] != state:
        return None, None
    code = (query.get("code") or [""])[0]
    error = (query.get("error") or [""])[0]
    return (code or None), (error or None)


def token_form(code: str, verifier: str, client_id: str, client_secret: str, redirect_uri: str) -> dict:
    form = {
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }
    if client_secret:
        form["client_secret"] = (
            client_secret  # a desktop client's "secret" isn't one; Google still asks for it
        )
    return form


def refresh_form(refresh_token: str, client_id: str, client_secret: str) -> dict:
    form = {"refresh_token": refresh_token, "client_id": client_id, "grant_type": "refresh_token"}
    if client_secret:
        form["client_secret"] = client_secret
    return form


def display_name(name: str) -> str:
    return " ".join(name.split())[:80]


def claims(id_token: str) -> dict | None:
    """The claims inside Google's ID token (a JWT received straight from Google over TLS; only displayed)."""
    parts = id_token.split(".")
    if len(parts) < 2:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def tokens(raw: object, previous: dict | None, now: float) -> dict | None:
    """Google's token answer → {access, refresh, expires (Unix s), email, name}. A refresh answer has no
    refresh token or ID token: the ones we had are kept."""
    if not isinstance(raw, dict) or not isinstance(raw.get("access_token"), str):
        return None
    previous = previous or {}
    life = raw.get("expires_in")
    life = float(life) if isinstance(life, (int, float)) and not isinstance(life, bool) else 3600.0
    c = claims(raw["id_token"]) if isinstance(raw.get("id_token"), str) else None
    c = c or {}
    email = c.get("email") if isinstance(c.get("email"), str) else previous.get("email")
    name = display_name(c["name"]) if isinstance(c.get("name"), str) else ""
    refresh = (
        raw.get("refresh_token") if isinstance(raw.get("refresh_token"), str) else previous.get("refresh")
    )
    return {
        "access": raw["access_token"],
        "refresh": refresh,
        "expires": now + life,
        "email": email,
        "name": name or previous.get("name"),
    }


def fresh(t: dict, now: float) -> bool:
    return isinstance(t.get("expires"), (int, float)) and t["expires"] - 60 > now
