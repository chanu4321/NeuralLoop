"""The phone's web app end to end: its Python (web/webapi.py on the Windows app's core) runs in Pyodide under
Node, and syncs with a PC (the Windows app's sync engine, here in CPython) through scripts/fake_drive.py.

Needs Node and Pyodide's npm package: `npm install pyodide@314.0.8` somewhere, then NEURALLOOP_PYODIDE=<that
folder>/node_modules/pyodide. Skipped without them."""

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "windows"), str(ROOT / "pipeline")]

from neuralloop_desktop.app.drive import GoogleDrive  # noqa: E402
from neuralloop_desktop.app.syncengine import Engine  # noqa: E402
from neuralloop_desktop.core import progress, sync  # noqa: E402

PYODIDE = os.environ.get("NEURALLOOP_PYODIDE", "")
pytestmark = pytest.mark.skipif(
    not (
        PYODIDE
        and (Path(PYODIDE) / "pyodide.mjs").exists()
        and shutil.which("node")
        and sys.platform != "win32"
    ),
    reason="needs Node and NEURALLOOP_PYODIDE (Pyodide's npm package)",
)
NOW = 1_780_000_000_000.0


@pytest.fixture
def drive(tmp_path):
    spec = importlib.util.spec_from_file_location("fake_drive", ROOT / "scripts" / "fake_drive.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STORE = module.prepare_store(tmp_path / "store")
    module.FILES.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Drive)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def phone(library: Path, drive: str, code: str):
    done = subprocess.run(
        ["node", str(ROOT / "web" / "tests" / "pyodide_run.mjs"), PYODIDE, str(library), drive, code],
        capture_output=True, text=True, timeout=240,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def a_prepared_book(root: Path) -> None:
    folder = root / "books" / "mcp"
    (folder / "chapters").mkdir(parents=True)
    (folder / "media").mkdir()
    chapter = {
        "n": 1, "title": "Context",
        "status": {k: "done" for k in ("study", "graph", "quiz", "cards", "mindmap", "audio", "video")},
        "read": {"kind": "text", "text": "Models need context.\n\nTools give it."},
        "cards": [{"front": "What do tools give?", "back": "Context"}],
        "recall": [{"prompt": "Why tools?", "keyPoints": ["tools give context"]}],
        "audio": "media/01-podcast.m4a",
    }  # fmt: skip
    (folder / "book.json").write_text(json.dumps({"title": "MCP", "chapters": [chapter]}))
    (folder / "media" / "01-podcast.m4a").write_bytes(b"\0" * 300)


def test_the_phone_studies_a_book_the_pc_prepared_and_sends_one_back(tmp_path, drive):
    pc = Engine(
        tmp_path / "pc", "windows-1", sync.PREPARES, GoogleDrive(lambda force: "dev", drive), name="PC"
    )
    a_prepared_book(pc.root)
    assert asyncio.run(pc.sync(now_ms=NOW)).problems == []

    library = tmp_path / "phone"
    shelf = phone(library, drive, "#sync\njson.dumps([b['title'] for b in api.shelf()['books']])")
    assert json.loads(shelf) == ["MCP"]
    assert not (
        library / "books" / "mcp" / "media" / "01-podcast.m4a"
    ).exists()  # not until the chapter opens

    code = """#sync
book = api.book("mcp")
plan = api.reading_plan("mcp", 1)
api.complete("mcp", 1, "prime")
card = api.due_cards("mcp", 1)[0]
api.review("mcp", card["id"], "good")
recall = api.check_recall("mcp", 1, 0, "the tools give the model context")
await api.drive.sync_now()
api.add_upload("Designing Data.pdf", b"%PDF-1.4 a book")
await api.drive.sync_now()
status = api.sync_status()
json.dumps({"kind": plan["kind"], "recall": recall["by"], "covered": recall["covered"],
            "devices": [d["name"] for d in status["devices"]], "problem": status["problem"]})
"""
    result = json.loads(phone(library, drive, code))
    assert result["kind"] == "text" and result["recall"] == "word match" and result["covered"] == [True]
    assert result["devices"] == ["NeuralLoop on Android phone", "PC"] and result["problem"] is None
    assert (library / "books" / "mcp" / "media" / "01-podcast.m4a").stat().st_size == 300

    report = asyncio.run(pc.sync(now_ms=NOW))
    assert report.problems == []
    _, merged = progress.load_merged(pc.root / "books" / "mcp")
    assert merged["loop"]["1"].get("prime") and merged["cards"]  # the phone's study, on the PC
    assert [p.name for p in report.arrived] and "Designing Data" in (
        report.arrived[0].with_suffix(".json")
    ).read_text()
