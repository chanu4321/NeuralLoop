"""Keeps this PC's library and the Google Drive app folder in step (DriveSync.swift): every couple of minutes
while signed in, a few seconds after you study, and right away when asked. The PC prepares books, so it
uploads what it makes and picks up books added on other devices (an iPad, the phone's web app); everything
else comes down as other devices' progress, merged when read."""

import asyncio
import contextlib
import json
import platform
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..core import sync
from ..core.pipeline_run import is_valid_id
from . import paths
from .drive import GoogleDrive
from .google import Account, SignInError, fake_drive
from .syncengine import Engine, Report, inbox_title

EVERY_SECONDS = 120
SOON_SECONDS = 5


def now_ms() -> float:
    return time.time() * 1000


class DriveSync:
    def __init__(self, account: Account | None = None, root: Path | None = None):
        self.account = account or Account()
        self.root = root or paths.home()
        self.device = self._device_id()
        self.syncing = False
        self.last_sync: float | None = None
        self.last_report: Report | None = None
        self.problem: str | None = None
        self.full = False
        self.devices: list[dict] = []
        self.removed_books: set[str] = Engine.removed_books_saved_in(self.root)
        self._engine: Engine | None = None
        self._lock = threading.Lock()
        self._again = False
        self._signing_out = False
        self._wake = threading.Event()
        self._soon: threading.Timer | None = None
        self._stop = threading.Event()
        # What the app does with what sync brings (set by whoever starts it).
        self.on_arrived: Callable[[Path, str | None], bool] = lambda _book, _title: False
        self.on_removed_elsewhere: Callable[[str], None] = lambda _id: None
        self.on_changed: Callable[[], None] = lambda: None
        self.on_progress: Callable[[], None] = lambda: None
        self.on_status: Callable[[dict], None] = lambda _status: None

    # This PC on the library.

    def _device_id(self) -> str:
        """A stable id for this PC (its progress files in the Drive are named after it), in the library's
        folder. A copied PC shares it until sync notices (`device_clash`) and one takes a new id."""
        path = self.root / "sync-device.json"
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads(path.read_bytes()).get("id")
            if isinstance(saved, str) and is_valid_id(saved):
                return saved
        return self._new_id()

    def _new_id(self) -> str:
        device = f"windows-{uuid.uuid4().hex[:8]}"
        with contextlib.suppress(OSError):
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "sync-device.json").write_text(json.dumps({"id": device}), encoding="utf-8")
        return device

    @staticmethod
    def device_name() -> str:
        return platform.node() or "This PC"

    def engine(self) -> Engine:
        if self._engine is None:
            base = fake_drive()
            store = (
                GoogleDrive(self.account.access_token, base)
                if base
                else GoogleDrive(self.account.access_token)
            )
            self._engine = Engine(
                self.root, self.device, sync.PREPARES, store, self.device_name(), kind="windows"
            )
        return self._engine

    # The loop.

    def start(self) -> None:
        threading.Thread(target=self._loop, name="drive-sync", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.sync_now()
            self._wake.wait(EVERY_SECONDS)
            self._wake.clear()

    def soon(self) -> None:
        """Something changed here (a card reviewed, a step finished): sync a few seconds later, once things
        settle."""
        if self._soon:
            self._soon.cancel()
        self._soon = threading.Timer(SOON_SECONDS, self._wake.set)
        self._soon.daemon = True
        self._soon.start()

    def removed(self, book_id: str) -> None:
        """A book was removed here: it leaves the Drive (and every other device) on the next sync."""
        self.removed_books.add(book_id)
        self.engine().remove(book_id)
        self._wake.set()

    def forget_inbox(self) -> None:
        """'Remove all books': books waiting in the inbox leave the Drive too."""
        threading.Thread(target=lambda: self._run(self.engine().forget_inbox()), daemon=True).start()

    # Signing in and out.

    def sign_in(self, login_hint: str | None = None) -> dict:
        """Choose the Google account that holds the library (any account: it needn't be NotebookLM's)."""
        try:
            self.account.sign_in(login_hint)
        except SignInError as e:
            return {"ok": False, "cancelled": str(e) == "cancelled", "message": str(e), **self.status()}
        self._signing_out = False
        self.full = False
        self.problem = None
        self.engine().signed_in()
        self._wake.set()
        return {"ok": True, **self.status()}

    def cancel_sign_in(self) -> None:
        self.account.cancel.set()

    def sign_out(self) -> dict:
        """Syncing stops at once; a sync underway gets a few seconds to finish; this PC's note leaves the
        Drive (best effort); then the tokens are forgotten. Books and progress stay on this PC."""
        self._signing_out = True
        self._again = False
        deadline = time.time() + 15
        while self.syncing and time.time() < deadline:
            time.sleep(0.1)
        if self.account.signed_in:
            with contextlib.suppress(Exception):
                self._run(self.engine().remove_note())
            self.account.sign_out()
        self.devices = []
        self.problem = None
        self.full = False
        return self.status()

    # One sync.

    def _run(self, coro):
        return asyncio.run(coro)

    def sync_now(self) -> None:
        if not self.account.signed_in or self._signing_out:
            return
        with self._lock:
            if self.syncing:
                self._again = True  # asked while syncing: once more right after
                return
            self.syncing = True
        self._status_changed()
        try:
            self._sync_once()
        finally:
            with self._lock:
                self.syncing = False
                again, self._again = self._again, False
            self._status_changed()
        if again and not self._signing_out:
            self.sync_now()

    def _sync_once(self) -> None:
        engine = self.engine()
        email = self.account.email
        try:
            report = self._run(engine.sync(account=email, now_ms=now_ms()))
            if report.device_clash and not self._signing_out:
                # Another PC has been using this id (a copied PC): take a new one and sync as that.
                self.device = self._new_id()
                self._engine = None
                engine = self.engine()
                report = self._run(engine.sync(account=email, now_ms=now_ms()))
        except SignInError as e:
            self.problem = str(e)
            return
        except Exception as e:  # the network, the Drive, the disk: say so and try again later
            self.problem = str(e) or "Pip couldn't sync just now. Pip will try again soon."
            return
        self.removed_books = engine.removed_books
        for book_id in report.removed_elsewhere:
            with contextlib.suppress(Exception):
                self.on_removed_elsewhere(book_id)
        for book in report.arrived:
            try:
                taken = self.on_arrived(book, inbox_title(book))
            except Exception:
                taken = False
            if taken:
                engine.mark_taken(book)
            else:
                engine.mark_failed(book, now_ms())
        self.last_report = report
        self.last_sync = now_ms()
        self.full = report.full
        if report.devices and self.account.signed_in:
            self.devices = [d.shown() for d in sync.unique_devices(report.devices)]
        self.problem = report.problems[0] if report.problems else None
        if report.downloaded or report.forgotten:
            with contextlib.suppress(Exception):
                self.on_progress()
        if report.downloaded or report.forgotten or report.arrived or report.removed_elsewhere:
            with contextlib.suppress(Exception):
                self.on_changed()

    # For Settings → Sync.

    def status(self) -> dict:
        return {
            "available": self.account.available,
            "development": fake_drive() is not None,
            "signedIn": self.account.signed_in,
            "email": self.account.email,
            "name": self.account.name,
            "syncing": self.syncing,
            "lastSync": self.last_sync,
            "problem": self.problem,
            "full": self.full,
            "devices": self.devices,
            "thisDevice": self.device,
        }

    def _status_changed(self) -> None:
        with contextlib.suppress(Exception):
            self.on_status(self.status())
