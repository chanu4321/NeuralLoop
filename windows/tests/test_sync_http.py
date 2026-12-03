"""The Drive client over real HTTP, against scripts/fake_drive.py (the stand-in the Mac and iPad builds test
with): a PC and a phone sync one book and its progress through it."""

import asyncio
import importlib.util
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from neuralloop_desktop.app.drive import GoogleDrive
from neuralloop_desktop.app.syncengine import Engine
from neuralloop_desktop.core import progress, sync

from .test_sync import NOW, prepared_book, study

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "fake_drive.py"

# The stand-in is for development on a Mac or Linux (it keeps its store with POSIX owners and modes).
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="scripts/fake_drive.py is POSIX-only")


@pytest.fixture
def fake_drive(tmp_path):
    spec = importlib.util.spec_from_file_location("fake_drive", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STORE = module.prepare_store(tmp_path / "store")
    module.FILES.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Drive)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_a_pc_and_a_phone_sync_through_the_drive_api(tmp_path, fake_drive):
    tokens = []

    def token(force: bool) -> str:
        tokens.append(force)
        return "development"

    pc = Engine(tmp_path / "pc", "windows-1", sync.PREPARES, GoogleDrive(token, fake_drive), name="PC")
    phone = Engine(
        tmp_path / "phone", "web-1", sync.STUDIES, GoogleDrive(token, fake_drive), name="Phone", kind="web"
    )
    prepared_book(pc.root)
    study(pc.root, "mcp", 60)
    report = asyncio.run(pc.sync(now_ms=NOW))
    assert report.problems == [] and report.uploaded > 3

    report = asyncio.run(phone.sync({"mcp:2"}, now_ms=NOW))
    assert report.problems == []
    book = phone.root / "books" / "mcp"
    assert (book / "chapters" / "01.md").read_text() == "chapter 1"
    assert (book / "media" / "02-podcast.m4a").stat().st_size == 128
    assert [d.name for d in report.devices] == ["Phone", "PC"]

    study(pc.root, "mcp", 15)  # a changed file replaces the one in the Drive (PATCH), not a second copy
    asyncio.run(pc.sync(now_ms=NOW))
    asyncio.run(phone.sync(now_ms=NOW))
    assert progress.load_merged(book)[1]["log"]["2026-12-04"] == 75
    assert tokens and not any(tokens)
