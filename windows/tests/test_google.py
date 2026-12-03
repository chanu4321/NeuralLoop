"""Signing in to the Google account that syncs the library (its own sign-in, apart from NotebookLM's)."""

import base64
import json
import threading
import urllib.parse
import urllib.request

from neuralloop_desktop.app import google as account_module
from neuralloop_desktop.core import google

CLIENT = {"client_id": "123-abc.apps.googleusercontent.com", "client_secret": "not-really-a-secret"}


def id_token(claims: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def test_the_sign_in_page_asks_which_account_and_only_for_the_apps_own_folder():
    attempt = google.begin(CLIENT["client_id"], "http://127.0.0.1:5000/", login_hint=" sam@gmail.com ")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(attempt["url"]).query)
    assert query["prompt"] == ["select_account consent"]
    assert query["scope"] == ["openid email profile https://www.googleapis.com/auth/drive.appdata"]
    assert query["login_hint"] == ["sam@gmail.com"] and query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [google.challenge(attempt["verifier"])]
    assert google.answer({"state": [attempt["state"]], "code": ["c"]}, attempt["state"]) == ("c", None)
    assert google.answer({"state": ["someone else's"], "code": ["c"]}, attempt["state"]) == (None, None)


def test_tokens_keep_what_a_refresh_answer_leaves_out():
    first = google.tokens(
        {"access_token": "a1", "refresh_token": "r1", "expires_in": 3599,
         "id_token": id_token({"email": "library@gmail.com", "name": "  Sam\n Lee "})},
        None, 1000.0,
    )  # fmt: skip
    assert first == {
        "access": "a1",
        "refresh": "r1",
        "expires": 4599.0,
        "email": "library@gmail.com",
        "name": "Sam Lee",
    }
    again = google.tokens({"access_token": "a2", "expires_in": 3600}, first, 5000.0)
    assert (again["access"], again["refresh"], again["email"]) == ("a2", "r1", "library@gmail.com")
    assert google.tokens({"error": "invalid_grant"}, first, 0) is None
    assert google.fresh(again, 5000.0) and not google.fresh(again, 8600.0)


def test_signing_in_through_the_browser_keeps_the_tokens_and_refreshes_them(monkeypatch):
    monkeypatch.setattr(account_module, "client", lambda: CLIENT)
    monkeypatch.setattr(account_module, "fake_drive", lambda: None)
    saved: dict = {}
    monkeypatch.setattr(account_module.keys, "read", lambda name: saved.get(name, ""))
    monkeypatch.setattr(account_module.keys, "save", lambda name, value: saved.__setitem__(name, value))
    posts = []

    def post(url, form):
        posts.append((url, form))
        if form.get("grant_type") == "authorization_code":
            claims = {"email": "library@gmail.com", "name": "Sam"}
            return 200, json.dumps({"access_token": "a1", "refresh_token": "r1", "expires_in": 1,
                                    "id_token": id_token(claims)}).encode()  # fmt: skip
        if form.get("grant_type") == "refresh_token":
            return 200, json.dumps({"access_token": "a2", "expires_in": 3600}).encode()
        return 200, b"{}"

    monkeypatch.setattr(account_module, "_post", post)

    def browser(url: str) -> bool:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        back = f"{query['redirect_uri'][0]}?state={query['state'][0]}&code=the-code"
        threading.Thread(target=lambda: urllib.request.urlopen(back, timeout=5).read(), daemon=True).start()
        return True

    account = account_module.Account()
    account.sign_in(open_page=browser)
    assert account.signed_in and account.email == "library@gmail.com"
    url, form = posts[0]
    assert (
        url == google.TOKEN
        and form["code"] == "the-code"
        and form["client_secret"] == CLIENT["client_secret"]
    )
    assert form["redirect_uri"].startswith("http://127.0.0.1:")
    assert "r1" in saved["GOOGLE_SYNC_TOKENS"]
    assert account.access_token() == "a2"  # the first token expired at once: refreshed
    account.sign_out()
    assert not account.signed_in and posts[-1][0] == google.REVOKE


def test_a_sign_in_turned_down_on_googles_page_says_so(monkeypatch):
    monkeypatch.setattr(account_module, "client", lambda: CLIENT)

    def browser(url: str) -> bool:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        back = f"{query['redirect_uri'][0]}?state={query['state'][0]}&error=access_denied"
        threading.Thread(target=lambda: urllib.request.urlopen(back, timeout=5).read(), daemon=True).start()
        return True

    try:
        account_module.Account().sign_in(open_page=browser)
    except account_module.SignInError as e:
        assert "Allow" in str(e)
    else:
        raise AssertionError("expected a sign-in error")


def test_without_a_google_client_sync_says_it_isnt_available(monkeypatch):
    monkeypatch.setattr(account_module, "client", lambda: None)
    monkeypatch.setattr(account_module, "fake_drive", lambda: None)
    assert not account_module.Account().available


def test_the_development_stand_in_is_only_ever_on_this_pc(monkeypatch):
    monkeypatch.setenv("NEURALLOOP_FAKE_DRIVE", "http://127.0.0.1:8765/")
    assert account_module.fake_drive() == "http://127.0.0.1:8765"
    monkeypatch.setenv("NEURALLOOP_FAKE_DRIVE", "http://drive.example.com")
    assert account_module.fake_drive() is None
