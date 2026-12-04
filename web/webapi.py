"""The phone's web app, in the browser: the Windows app's study screens and its Python core, run by Pyodide.

What runs here is the Windows app's own code (windows/neuralloop_desktop: the core's rules, the library, an
open book, the sync engine), so a rule is never written twice. This file adds only what a phone needs instead:

- the library lives in the browser's storage (/nl, kept in IndexedDB by bridge.js), not in a folder on a PC;
- the phone studies, it never prepares: books come down from the Google Drive the PC syncs with (media when a
  chapter is opened), and a book added here goes to the Drive's inbox for the PC to prepare;
- Drive calls go through the browser's fetch, with a token from Google's sign-in in the page (bridge.js);
- recall is checked by word matching (no model runs on the phone yet).
"""

import asyncio
import contextlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

os.environ.setdefault("NEURALLOOP_HOME", "/nl")

import js
from neuralloop_desktop.app import paths
from neuralloop_desktop.app.api import Api
from neuralloop_desktop.app.drive import GoogleDrive
from neuralloop_desktop.app.library import Library
from neuralloop_desktop.app.syncengine import Engine
from neuralloop_desktop.core import pipeline_run, sync
from pyodide.ffi import create_once_callable, to_js
from pyodide.http import pyfetch

SOON_MS = 5000
_TASKS: set = set()  # work started from a callback, kept until it's done


def later(coro) -> None:
    task = asyncio.ensure_future(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def now_ms() -> float:
    return time.time() * 1000


class NeedsSignIn(Exception):
    """Google's sign-in in this page has run out (it lasts an hour): a tap on Sync now brings it back."""


async def fetch(method: str, url: str, body, headers: dict) -> tuple[int, bytes, dict]:
    """One Drive exchange through the browser's fetch (the same shape as the Windows app's urllib one)."""
    headers = dict(headers)
    save_to = headers.pop("X-Save-To", None)
    headers.pop("Content-Length", None)  # the browser sets it
    data = body.read_bytes() if isinstance(body, Path) else body
    options: dict = {"method": method, "headers": headers}
    if data is not None:
        options["body"] = to_js(bytes(data))
    try:
        reply = await pyfetch(url, **options)
        content = await reply.bytes()
    except Exception:
        return 0, b"", {}
    got = {k.lower(): v for k, v in reply.headers.items()}
    if save_to and reply.ok:
        Path(save_to).write_bytes(content)
        content = b""
    return reply.status, content, got


class WebSync:
    """Drive sync for a device that studies (the iPad's role): every couple of minutes while the page is open
    and Google's sign-in is fresh, a few seconds after you study, and when a chapter is opened."""

    def __init__(self, root: Path, name: str):
        self.root = root
        self.name = name or "A phone"
        self.device = self._device_id()
        self.email: str | None = None
        self.signed_in = False
        self.needs_tap = False
        self.syncing = False
        self.last_sync: float | None = None
        self.problem: str | None = None
        self.full = False
        self.devices: list[dict] = []
        self.removed_books = Engine.removed_books_saved_in(root)
        self.wanted = self._load_wanted()
        self.library: Library | None = None
        self.api: WebApi | None = None
        self._engine: Engine | None = None
        self._again = False
        self._timer = None

    def _device_id(self) -> str:
        path = self.root / "sync-device.json"
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads(path.read_bytes()).get("id")
            if isinstance(saved, str) and pipeline_run.is_valid_id(saved):
                return saved
        return self._new_id()

    def _new_id(self) -> str:
        device = f"web-{uuid.uuid4().hex[:8]}"
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "sync-device.json").write_text(json.dumps({"id": device}), encoding="utf-8")
        return device

    def _load_wanted(self) -> set[str]:
        with contextlib.suppress(OSError, ValueError):
            return {
                k for k in json.loads((self.root / "wanted-media.json").read_bytes()) if isinstance(k, str)
            }
        return set()

    def want(self, book_id: str, chapter: int) -> None:
        """Opening a chapter asks for its media and the next chapter's (so studying works offline after)."""
        keys = {f"{book_id}:{chapter}", f"{book_id}:{chapter + 1}"}
        if keys <= self.wanted:
            return
        self.wanted |= keys
        (self.root / "wanted-media.json").write_text(json.dumps(sorted(self.wanted)), encoding="utf-8")
        self.soon(500)

    async def _token(self, force: bool) -> str:
        token = await js.NLWeb.token(force)
        if not token:
            self.needs_tap = True
            raise NeedsSignIn()
        return str(token)

    def engine(self) -> Engine:
        if self._engine is None:
            base = str(js.NLWeb.driveBase or "") or "https://www.googleapis.com"
            store = GoogleDrive(self._token, base, transport=fetch)
            self._engine = Engine(self.root, self.device, sync.STUDIES, store, self.name, kind="web")
        return self._engine

    def soon(self, ms: int = SOON_MS) -> None:
        if self._timer is not None:
            js.clearTimeout(self._timer)
        self._timer = js.setTimeout(create_once_callable(lambda: later(self.sync_now())), ms)

    def removed(self, book_id: str) -> None:
        self.removed_books.add(book_id)
        self.engine().remove(book_id)
        self.soon(500)

    def forget_inbox(self) -> None:
        later(self.engine().forget_inbox())

    def signed_in_as(self, email: str | None) -> None:
        self.email, self.signed_in, self.needs_tap = email or None, True, False
        self.full, self.problem = False, None
        self.engine().signed_in()

    async def signed_out(self) -> None:
        with contextlib.suppress(Exception):
            await self.engine().remove_note()
        self.signed_in, self.email, self.devices, self.problem, self.full = False, None, [], None, False

    async def sync_now(self) -> dict:
        if not self.signed_in:
            return self.status()
        if self.syncing:
            self._again = True
            return self.status()
        self.syncing, self.needs_tap = True, False
        self._emit_status()
        try:
            await self._sync_once()
        finally:
            self.syncing = False
            js.NLWeb.saveSoon()
            self._emit_status()
        if self._again:
            self._again = False
            await self.sync_now()
        return self.status()

    async def _sync_once(self) -> None:
        engine = self.engine()
        try:
            report = await engine.sync(set(self.wanted), account=self.email, now_ms=now_ms())
            if report.device_clash:
                self.device = self._new_id()
                self._engine = None
                engine = self.engine()
                report = await engine.sync(set(self.wanted), account=self.email, now_ms=now_ms())
        except NeedsSignIn:
            self.problem = "Google's sign-in on this phone has run out. Tap Sync now to carry on."
            return
        except Exception as e:
            self.problem = str(e) or "Pip couldn't sync just now. Pip will try again soon."
            return
        self.removed_books = engine.removed_books
        for book_id in report.removed_elsewhere:
            if self.library:
                self.library.remove_book(book_id, elsewhere=True)
        self.last_sync = now_ms()
        self.full = report.full
        if report.devices:
            self.devices = [d.shown() for d in sync.unique_devices(report.devices)]
        problems = [p for p in report.problems if "run out" not in p]
        self.problem = problems[0] if problems else None
        if self.needs_tap:
            self.problem = "Google's sign-in on this phone has run out. Tap Sync now to carry on."
        if self.api and (report.downloaded or report.forgotten or report.removed_elsewhere):
            self.library.refresh()
            self.api._progress_arrived()
            self.api._emit("shelf", self.library.shelf())
        if self.api and report.downloaded:
            self.api._emit("media", True)  # a chapter's podcast or video may have just arrived

    def waiting(self) -> list[str]:
        """Books added here, on their way to the PC."""
        titles = []
        for sidecar in sorted((self.root / "inbox").glob("*.json")):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                titles.append(str(json.loads(sidecar.read_bytes()).get("title") or "A book"))
        return titles

    def status(self) -> dict:
        return {
            "available": bool(js.NLWeb.available),
            "development": bool(js.NLWeb.driveBase),
            "signedIn": self.signed_in,
            "email": self.email,
            "syncing": self.syncing,
            "lastSync": self.last_sync,
            "problem": self.problem,
            "full": self.full,
            "needsTap": self.needs_tap,
            "devices": self.devices,
            "thisDevice": self.device,
            "waiting": self.waiting(),
            "web": True,
        }

    def _emit_status(self) -> None:
        if self.api:
            self.api._emit("sync", self.status())


class WebLibrary(Library):
    """The shelf, on a phone: books only ever come from the Drive; nothing is prepared or run here."""

    def remove_book(self, book_id: str, elsewhere: bool = False) -> None:
        if not pipeline_run.is_valid_id(book_id):
            return
        if self.sync and not elsewhere:
            self.sync.removed(book_id)
        with self.lock:
            self.scanned.pop(book_id, None)
        shutil.rmtree(paths.books() / book_id, ignore_errors=True)
        self.refresh()
        self.emit("shelf", self.shelf())

    def remove_all_books(self) -> None:
        for entry in self.entries():
            self.remove_book(entry["id"])
        if self.sync:
            self.sync.forget_inbox()
        shutil.rmtree(paths.home() / "inbox", ignore_errors=True)

    def study_moved(self, book_id: str) -> None:
        self.refresh()
        self.studied()

    def refresh_usage(self, force: bool = False) -> dict | None:
        return None

    def resume(self, book_id: str) -> None:
        return None

    def resume_unfinished(self) -> None:
        return None


class WebApi(Api):
    """What the page asks for, as in the Windows app, minus what only a PC does (preparing, AI, nudges)."""

    def __init__(self, base: str, device_name: str):
        library = WebLibrary()
        super().__init__(library, base)
        self.drive = WebSync(paths.home(), device_name)
        library.sync = self.drive
        library.emit = self._emit
        self.drive.library, self.drive.api = library, self
        library.refresh()

    def _emit(self, name: str, data) -> None:
        payload = json.dumps({"name": name, "data": data}, default=str)
        js.NL.event(js.JSON.parse(payload))
        js.NLWeb.saveSoon()

    # The shelf, and adding a book here: it goes to the PC through the Drive's inbox.

    def shelf(self) -> dict:
        self._library.refresh()
        return {**self._library.shelf(), "base": self._base, "windows": False, "web": True}

    def add_upload(self, name: str, data) -> bool:
        suffix = Path(str(name)).suffix.lower()
        if suffix not in (".pdf", ".epub"):
            self._emit("message", "Pip can read PDF and EPUB books.")
            return False
        inbox = paths.home() / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        stem = uuid.uuid4().hex[:12]
        title = pipeline_run.book_title(None, str(name))
        (inbox / f"{stem}.json").write_text(
            json.dumps({"title": title, "options": {"media": "1-2"}, "addedBy": self.drive.device}),
            encoding="utf-8",
        )
        (inbox / f"{stem}{suffix}").write_bytes(bytes(data.to_py() if hasattr(data, "to_py") else data))
        self._emit("message", f"“{title}” is on its way to your PC. It appears here as your PC prepares it.")
        self.drive.soon(500)
        return True

    # One book: opening a chapter brings its media.

    def book(self, book_id: str) -> dict | None:
        out = super().book(book_id)
        if out and out.get("last"):
            self.drive.want(book_id, int(out["last"]["n"]))
        return out

    def reading_plan(self, book_id: str, n: int) -> dict | None:
        self.drive.want(book_id, int(n))
        return super().reading_plan(book_id, n)

    def remember(self, book_id: str, n: int, stage: str) -> None:
        self.drive.want(book_id, int(n))
        super().remember(book_id, n, stage)

    # Sync (Settings → Sync): Google's sign-in itself happens in the page (bridge.js).

    def sync_status(self) -> dict:
        return self.drive.status()

    def sync_signed_in(self, email: str | None) -> dict:
        self.drive.signed_in_as(email)
        later(self.drive.sync_now())
        return self.drive.status()

    async def sync_sign_out(self) -> dict:
        await self.drive.signed_out()
        return self.drive.status()

    async def sync_now(self) -> dict:
        return await self.drive.sync_now()

    # What only a PC does.

    def prepare_more(self, book_id: str) -> None:
        return None

    def make_with_my_ai(self, book_id: str) -> None:
        return None

    def show_in_folder(self, book_id: str) -> None:
        return None

    def problem(self, book_id: str) -> dict | None:
        return None

    def library_info(self) -> dict:
        size = self._library.library_size()
        return {"bytes": size, "text": f"{size / 1048576:.1f} MB", "folder": "this phone"}

    def first_run(self) -> dict:
        return {"done": True}

    def active(self, active: bool) -> None:
        self._library.app_active = bool(active)
        if active:
            self.drive.soon(1000)
