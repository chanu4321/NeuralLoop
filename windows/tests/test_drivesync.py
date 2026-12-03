"""The sync service: what the PC does with what a sync brings, and what Settings → Sync shows."""

import json

from neuralloop_desktop.app.drive import MemoryDrive
from neuralloop_desktop.app.drivesync import DriveSync
from neuralloop_desktop.app.syncengine import Engine
from neuralloop_desktop.core import sync


class Account:
    """A signed-in sync account (the library's Google account, not necessarily NotebookLM's)."""

    available = True
    signed_in = True
    email = "library@gmail.com"
    name = "Sam"

    def access_token(self, force_refresh=False):
        return "token"

    def sign_out(self):
        self.signed_in = False


def service(tmp_path, drive):
    s = DriveSync(Account(), tmp_path / "pc")
    s._engine = Engine(s.root, s.device, sync.PREPARES, drive, "PC", kind="windows")
    return s


def test_this_pc_keeps_one_id(tmp_path):
    first = DriveSync(Account(), tmp_path).device
    assert first.startswith("windows-") and DriveSync(Account(), tmp_path).device == first


def test_a_book_from_another_device_is_handed_to_the_library_and_leaves_the_inbox(tmp_path):
    drive = MemoryDrive()
    drive.insert(b"%PDF", "inbox/q1.pdf")
    drive.insert(json.dumps({"title": "Designing Data"}).encode(), "inbox/q1.json")
    s = service(tmp_path, drive)
    got = []
    s.on_arrived = lambda book, title: got.append((book.name, title)) or True
    s.sync_now()
    assert got == [("q1.pdf", "Designing Data")]
    s.sync_now()
    assert not [p for p in drive.paths() if p.startswith("inbox/")]
    assert s.status()["devices"][0]["thisDevice"] and s.problem is None


def test_a_book_the_library_couldnt_take_is_offered_again_later(tmp_path):
    drive = MemoryDrive()
    drive.insert(b"%PDF", "inbox/q1.pdf")
    drive.insert(b'{"title":"T"}', "inbox/q1.json")
    s = service(tmp_path, drive)
    calls = []
    s.on_arrived = lambda book, title: calls.append(book.name) and False
    s.sync_now()
    s.sync_now()  # backing off: not offered again straight away
    assert calls == ["q1.pdf"] and "inbox/q1.pdf" in drive.paths()


def test_a_full_drive_shows_in_settings(tmp_path):
    drive = MemoryDrive(quota=10)
    s = service(tmp_path, drive)
    book = s.root / "books" / "mcp"
    book.mkdir(parents=True)
    (book / "book.json").write_text('{"title":"A book bigger than the space left"}')
    s.sync_now()
    status = s.status()
    assert status["full"] and status["problem"] and status["email"] == "library@gmail.com"


def test_signing_out_takes_this_pc_off_the_list_and_stops_syncing(tmp_path):
    drive = MemoryDrive()
    s = service(tmp_path, drive)
    s.sync_now()
    assert f"deviceinfo/{s.device}.json" in drive.paths()
    status = s.sign_out()
    assert not status["signedIn"] and f"deviceinfo/{s.device}.json" not in drive.paths()
    s.sync_now()
    assert f"deviceinfo/{s.device}.json" not in drive.paths()
