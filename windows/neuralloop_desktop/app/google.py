"""The Google account that syncs the library (DriveAccount.swift): signing in through the browser, keeping the
tokens in Windows Credential Manager (never on disk), refreshing them, and signing out.

This is its own sign-in, apart from NotebookLM's: the library can live in another Google account's Drive (when
the NotebookLM account's Drive is full, say). Google's page always asks which account to use.

Sign-in needs this build's Google client (a "Desktop app" OAuth client in the same Google Cloud project as the
Mac and iPad apps' client, so every device reaches the same hidden app folder): `google-client.json` with
`client_id` and `client_secret`, bundled with the app (windows/google-client.json when building), or in the
library's folder, or named by NEURALLOOP_GOOGLE_CLIENT. Development: NEURALLOOP_FAKE_DRIVE=http://127.0.0.1:8765
syncs through scripts/fake_drive.py with no Google account at all."""

import contextlib
import json
import os
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib import error, parse, request

from ..core import google
from . import keys, paths

SECRET = "GOOGLE_SYNC_TOKENS"
CLIENT_FILE = "google-client.json"
SIGN_IN_MINUTES = 5

DONE_PAGE = """<!doctype html><meta charset="utf-8"><title>NeuralLoop</title>
<body style="font:16px system-ui;margin:15vh auto;max-width:28em;text-align:center;color:#3a2a22">
<h1 style="font-size:22px">{title}</h1><p>{text}</p></body>"""


class SignInError(Exception):
    pass


def fake_drive() -> str | None:
    """Development: a local stand-in for Google Drive (scripts/fake_drive.py), on this PC only."""
    url = os.environ.get("NEURALLOOP_FAKE_DRIVE", "").strip().rstrip("/")
    host = parse.urlsplit(url).hostname
    return url if url and host in ("127.0.0.1", "localhost") else None


def client() -> dict | None:
    """This build's Google client: {client_id, client_secret}, or None when there isn't one."""
    places = [
        os.environ.get("NEURALLOOP_GOOGLE_CLIENT", ""),
        paths.home() / CLIENT_FILE,
        paths.bundle() / CLIENT_FILE,
    ]
    if not paths.frozen():
        places.append(paths.bundle() / "windows" / CLIENT_FILE)
    for place in places:
        if not place:
            continue
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(Path(place).read_bytes())
            raw = (
                raw.get("installed", raw) if isinstance(raw, dict) else {}
            )  # Google's own download, as it is
            if isinstance(raw.get("client_id"), str) and raw["client_id"].endswith(
                ".apps.googleusercontent.com"
            ):
                return {"client_id": raw["client_id"], "client_secret": str(raw.get("client_secret") or "")}
    return None


class Account:
    def __init__(self):
        self._lock = threading.Lock()
        self._tokens: dict | None = None
        self._loaded = False
        self.cancel = threading.Event()

    # What's known.

    def _load(self) -> dict | None:
        if not self._loaded:
            self._loaded = True
            with contextlib.suppress(ValueError):
                saved = json.loads(keys.read(SECRET) or "null")
                self._tokens = saved if isinstance(saved, dict) and saved.get("refresh") else None
        return self._tokens

    def _save(self, tokens: dict | None) -> None:
        self._tokens, self._loaded = tokens, True
        keys.save(SECRET, json.dumps(tokens) if tokens else "")

    @property
    def available(self) -> bool:
        return fake_drive() is not None or client() is not None

    @property
    def signed_in(self) -> bool:
        return fake_drive() is not None or bool(self._load())

    @property
    def email(self) -> str | None:
        t = self._load()
        return t.get("email") if t else None

    @property
    def name(self) -> str | None:
        t = self._load()
        return t.get("name") if t else None

    # Tokens.

    def access_token(self, force_refresh: bool = False) -> str:
        if fake_drive():
            return "development"
        with self._lock:
            t = self._load()
            if not t:
                raise SignInError("Sign in with Google in Settings → Sync to sync your library.")
            if not force_refresh and google.fresh(t, time.time()):
                return t["access"]
            c = client()
            if not c:
                raise SignInError("This copy of NeuralLoop can't sign in to Google.")
            status, body = _post(
                google.TOKEN, google.refresh_form(t["refresh"], c["client_id"], c["client_secret"])
            )
            if status in (400, 401):  # revoked or expired for good: sign in again
                self._save(None)
                raise SignInError(
                    "Google signed NeuralLoop out of your Drive. Sign in again in Settings → Sync."
                )
            fresh = google.tokens(_json(body), t, time.time()) if status == 200 else None
            if not fresh:
                raise SignInError("Pip couldn't reach Google just now. Pip will try again soon.")
            self._save(fresh)
            return fresh["access"]

    # Signing in and out.

    def sign_in(self, login_hint: str | None = None, open_page=webbrowser.open) -> dict:
        """Opens Google's page in the browser and waits (up to five minutes, or until `cancel`) for the answer
        on a one-time page on this PC. Returns the tokens."""
        c = client()
        if not c:
            raise SignInError(
                "This copy of NeuralLoop can't sign in to Google (it was built without a Google client)."
            )
        self.cancel = threading.Event()
        got: dict = {}
        server = HTTPServer(("127.0.0.1", 0), _handler(got))
        server.timeout = 0.5
        redirect = f"http://127.0.0.1:{server.server_port}/"
        attempt = google.begin(c["client_id"], redirect, login_hint)
        got["state"] = attempt["state"]
        try:
            if not open_page(attempt["url"]):
                raise SignInError("Pip couldn't open your browser. Try again, or check your default browser.")
            deadline = time.time() + SIGN_IN_MINUTES * 60
            while "code" not in got and "error" not in got:
                if self.cancel.is_set():
                    raise SignInError("cancelled")
                if time.time() > deadline:
                    raise SignInError("Sign-in took too long. Try again when you're ready.")
                server.handle_request()
        finally:
            server.server_close()
        if "error" in got:
            raise SignInError("Google didn't sign you in. Try again, and choose Allow.")
        form = google.token_form(
            got["code"], attempt["verifier"], c["client_id"], c["client_secret"], redirect
        )
        status, body = _post(google.TOKEN, form)
        tokens = google.tokens(_json(body), None, time.time()) if status == 200 else None
        if not tokens or not tokens.get("refresh"):
            raise SignInError("Google didn't finish signing you in. Try again.")
        self._save(tokens)
        return tokens

    def sign_out(self) -> None:
        """Google forgets the grant (best effort), and the tokens leave Credential Manager."""
        t = self._load()
        if t:
            token = t.get("refresh") or t.get("access")
            with contextlib.suppress(Exception):
                _post(google.REVOKE, {"token": token})
        self._save(None)


def _handler(got: dict):
    class Answer(BaseHTTPRequestHandler):
        def do_GET(self):
            query = parse.parse_qs(parse.urlsplit(self.path).query)
            code, err = google.answer(query, got.get("state", ""))
            if code:
                got["code"] = code
                page = DONE_PAGE.format(
                    title="You're signed in", text="You can close this tab and go back to NeuralLoop."
                )
            elif err:
                got["error"] = err
                page = DONE_PAGE.format(
                    title="Not signed in", text="Nothing changed. You can close this tab."
                )
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # quiet
            pass

    return Answer


def _post(url: str, form: dict) -> tuple[int, bytes]:
    """A form POST (the token goes in the body, never the URL: URLs end up in logs)."""
    data = parse.urlencode(form).encode()
    req = request.Request(
        url, data=data, method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        with request.urlopen(req, timeout=30) as reply:
            return reply.status, reply.read()
    except error.HTTPError as e:
        return e.code, e.read()
    except (error.URLError, OSError, TimeoutError):
        return 0, b""


def _json(body: bytes) -> object:
    try:
        return json.loads(body)
    except ValueError:
        return None
