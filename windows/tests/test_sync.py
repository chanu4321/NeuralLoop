"""Drive sync (spec 07) on Windows: the plan's rules (core/sync.py, with the shared cases in
test_shared_cases), and the engine end to end against an in-memory Drive, with a PC that prepares books and a
device that studies."""

import asyncio
import json
from pathlib import Path

import pytest
from neuralloop_desktop.app.drive import DriveError, MemoryDrive, drive_file, problem
from neuralloop_desktop.app.syncengine import Engine
from neuralloop_desktop.core import progress, sync
from neuralloop_desktop.core.sync import SyncFile

NOW = 1_780_000_000_000.0


def run(coro):
    return asyncio.run(coro)


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def prepared_book(root: Path, book_id: str = "mcp", chapters: int = 2) -> Path:
    folder = root / "books" / book_id
    write(
        folder / "book.json",
        json.dumps({"title": "MCP", "chapters": [{"n": n} for n in range(1, chapters + 1)]}),
    )
    for n in range(1, chapters + 1):
        write(folder / "chapters" / f"{n:02d}.md", f"chapter {n}")
        write(folder / "media" / f"{n:02d}-podcast.m4a", b"\0" * 64 * n)
    write(folder / "pipeline.log", "private")
    write(folder / "meta.json", "{}")
    write(folder / "source.pdf", "the person's own copy")
    return folder


def study(root: Path, book_id: str, seconds: float, day: str = "2026-12-04", card_last: float = 1.0) -> None:
    folder = root / "books" / book_id
    p = progress.load(folder)
    p["log"][day] = p["log"].get(day, 0.0) + seconds
    p["cards"]["1:0"] = {"s": 1.0, "d": 5.0, "reps": 1, "last": card_last, "due": card_last + 1}
    p["updatedAt"] = card_last
    folder.mkdir(parents=True, exist_ok=True)
    progress.save(p, folder)


def engines(tmp_path: Path, drive=None):
    drive = drive or MemoryDrive()
    pc = Engine(tmp_path / "pc", "windows-1", sync.PREPARES, drive, name="Sam's PC", kind="windows")
    phone = Engine(tmp_path / "phone", "web-1", sync.STUDIES, drive, name="Sam's phone", kind="web")
    return drive, pc, phone


# The plan.


def test_names_that_climb_out_of_the_library_are_never_safe():
    evil = [
        "books/../../x", "books/a/../../../x.plist", "books/a/..", "books/a/.", "books/a//b", "inbox/..",
        "inbox/../../x", "inbox/", "inbox/.hidden.pdf", "inbox/a b.pdf", "inbox/u1.sh", "/etc/passwd",
        "books/a/b\\..\\..\\x", "books/a/x\0.json", "books/a/progress/../../x.json",
        "books/a/progress/me/../x.json",
        "books/a/progress.json", "books/a/meta.json", "books/a/state.json", "books/a/devices/mac1.json",
        "books/a/source.pdf", "books/A B/book.json", "other/x", "sync-state.json",
    ]  # fmt: skip
    for path in evil:
        assert not sync.is_safe_remote(path), path
    safe = ["books/mcp/book.json", "books/mcp/chapters/img/01-02.png", "books/mcp/progress/pad-1a2b.json",
            "inbox/0f1e-9a.epub", "inbox/0f1e-9a.json"]  # fmt: skip
    for path in safe:
        assert sync.is_safe_remote(path), path
    remote = [SyncFile(p, "m", 1, f"r{i}") for i, p in enumerate(evil)]
    assert sync.make([], remote, "ipad1", sync.STUDIES, {"a:1"}).downloads == []
    assert sync.make([], remote, "mac1", sync.PREPARES).empty


def test_layout_paths_read_back():
    assert sync.progress_device(sync.progress_path("mcp", "web-1")) == "web-1"
    assert sync.book("books/mcp/chapters/01.md") == "mcp"
    assert sync.removed_book(sync.removed_path("mcp")) == "mcp"
    assert sync.device_info(sync.device_info_path("windows-1")) == "windows-1"
    assert sync.media_chapter("books/mcp/media/03-podcast.m4a") == 3
    assert sync.media_chapter("books/mcp/chapters/12.pdf") == 12
    assert sync.media_chapter("books/mcp/chapters/12.md") is None
    for odd in ("books/mcp/progress/..json", "books/mcp/progress/.json", "books/mcp/progress/a b.json"):
        assert sync.progress_device(odd) is None


def test_a_progress_file_someone_else_wrote_means_the_id_is_shared():
    remote = [SyncFile("books/mcp/progress/pc1.json", "theirs", 1, "x")]
    assert sync.device_clash(remote, "pc1", {"books/mcp/progress/pc1.json": "mine"})
    # A send whose answer never came back, or what we hold now, is still ours.
    assert not sync.device_clash(remote, "pc1", {"books/mcp/progress/pc1.json": "mine"},
                                 attempted={"books/mcp/progress/pc1.json": ["theirs"]})  # fmt: skip
    assert not sync.device_clash(remote, "pc1", {"books/mcp/progress/pc1.json": "mine"},
                                 local={"books/mcp/progress/pc1.json": "theirs"})  # fmt: skip
    assert not sync.device_clash(remote, "pc1", {})


def test_inbox_retries_back_off_and_stop_after_five():
    assert sync.inbox_due(0, 0, NOW)
    assert not sync.inbox_due(1, NOW, NOW + 60_000)
    assert sync.inbox_due(1, NOW, NOW + 120_000)
    assert not sync.inbox_due(4, NOW, NOW + 15 * 60_000)
    assert sync.inbox_due(4, NOW, NOW + 16 * 60_000)
    assert sync.inbox_gave_up(5) and not sync.inbox_due(5, 0, NOW * 2)


def test_device_names_are_shown_as_one_plain_line():
    tricky = "Sam‮daPi​\u0007 x﻿"
    assert sync.clean_name(tricky, "web") == "SamdaPi x"
    assert sync.clean_name("Sam's \U0001f469‍\U0001f4bb PC", "windows") == "Sam's \U0001f469‍\U0001f4bb PC"
    assert sync.clean_name("   ", "windows") == "A Windows PC"
    assert sync.clean_name("x" * 200, "web") == "x" * 60
    note = sync.read_note({"name": "  Sam's\niPad  ", "kind": "pad", "lastSync": NOW * 10}, "ipad1", NOW)
    assert (note.name, note.kind, note.last_sync) == ("Sam's iPad", "pad", NOW + 86_400_000)
    assert sync.read_note([1, 2], "x", NOW) is None
    assert sync.read_note({"kind": "toaster"}, "x", NOW).kind == "mac"


def test_drive_answers_are_read_carefully():
    f = drive_file({"id": "abc", "name": "books/mcp/book.json", "md5Checksum": "m", "size": "12",
                    "modifiedTime": "2026-09-30T10:00:00.250Z"})  # fmt: skip
    assert (f.path, f.md5, f.size, f.id, f.modified) == (
        "books/mcp/book.json",
        "m",
        12,
        "abc",
        1790762400250.0,
    )
    full = problem(403, b'{"error":{"message":"The user\'s Drive storage quota has been exceeded.",'
                        b'"errors":[{"reason":"storageQuotaExceeded"}]}}')  # fmt: skip
    assert full.full and "full" in str(full)
    assert not problem(403, b'{"error":{"errors":[{"reason":"insufficientPermissions"}]}}').full
    assert not problem(500, b"not json").full


# The engine.


def test_a_book_prepared_on_the_pc_reaches_the_phone_and_progress_flows_both_ways(tmp_path):
    drive, pc, phone = engines(tmp_path)
    prepared_book(pc.root)
    study(pc.root, "mcp", 60, card_last=1)
    report = run(pc.sync(now_ms=NOW))
    assert report.problems == []
    assert "books/mcp/pipeline.log" not in drive.paths() and "books/mcp/source.pdf" not in drive.paths()
    assert "books/mcp/meta.json" not in drive.paths() and "books/mcp/progress/windows-1.json" in drive.paths()

    report = run(phone.sync(now_ms=NOW))
    assert report.problems == []
    book = phone.root / "books" / "mcp"
    assert (book / "book.json").exists() and (book / "chapters" / "02.md").exists()
    assert not (book / "media" / "01-podcast.m4a").exists()  # media waits until a chapter is opened
    assert (book / "devices" / "windows-1.json").exists()

    run(phone.sync({"mcp:1"}, now_ms=NOW))
    assert (book / "media" / "01-podcast.m4a").exists() and not (book / "media" / "02-podcast.m4a").exists()

    study(phone.root, "mcp", 30, card_last=5)
    run(phone.sync(now_ms=NOW))
    run(pc.sync(now_ms=NOW))
    _, merged = progress.load_merged(pc.root / "books" / "mcp")
    assert merged["log"]["2026-12-04"] == 90  # each device's own time, added up
    assert merged["cards"]["1:0"]["last"] == 5  # the latest review wins


def test_a_book_added_on_the_phone_is_prepared_by_the_pc_and_leaves_the_inbox(tmp_path):
    drive, pc, phone = engines(tmp_path)
    write(phone.inbox / "a1b2.pdf", "%PDF book")
    write(phone.inbox / "a1b2.json", json.dumps({"title": "Designing Data"}))
    run(phone.sync(now_ms=NOW))
    assert {"inbox/a1b2.pdf", "inbox/a1b2.json"} <= set(drive.paths())

    report = run(pc.sync(now_ms=NOW))
    assert [p.name for p in report.arrived] == ["a1b2.pdf"]
    pc.mark_taken(report.arrived[0])
    assert not (pc.inbox / "a1b2.pdf").exists()
    run(pc.sync(now_ms=NOW))
    assert not [p for p in drive.paths() if p.startswith("inbox/")]
    run(phone.sync(now_ms=NOW))
    assert not (phone.inbox / "a1b2.pdf").exists()  # the PC has it, so the phone lets its copy go


def test_an_inbox_book_waits_one_sync_for_its_title_then_goes_ahead(tmp_path):
    drive, pc, _ = engines(tmp_path)
    write(tmp_path / "book.pdf", "%PDF")
    drive.insert(b"%PDF", "inbox/x9.pdf")
    assert run(pc.sync(now_ms=NOW)).arrived == []
    assert [p.name for p in run(pc.sync(now_ms=NOW)).arrived] == ["x9.pdf"]


def test_inbox_books_not_yet_prepared_are_offered_again_with_back_off(tmp_path):
    drive, pc, _ = engines(tmp_path)
    drive.insert(b"%PDF", "inbox/x9.pdf")
    drive.insert(b'{"title":"T"}', "inbox/x9.json")
    arrived = run(pc.sync(now_ms=NOW)).arrived
    pc.mark_failed(arrived[0], NOW)
    assert run(pc.sync(now_ms=NOW + 60_000)).arrived == []
    assert run(pc.sync(now_ms=NOW + 120_000)).arrived != []
    for _ in range(4):
        pc.mark_failed(arrived[0], NOW)
    report = run(pc.sync(now_ms=NOW * 2))
    assert report.arrived == [] and "“T”" in report.problems[0]


def test_a_book_removed_on_one_device_leaves_every_device_and_never_comes_back(tmp_path):
    drive, pc, phone = engines(tmp_path)
    prepared_book(pc.root)
    run(pc.sync(now_ms=NOW))
    run(phone.sync(now_ms=NOW))
    phone.remove("mcp")
    run(phone.sync(now_ms=NOW))
    assert "removed/mcp.json" in drive.paths()
    assert not [p for p in drive.paths() if p.startswith("books/mcp/")]
    report = run(pc.sync(now_ms=NOW))
    assert report.removed_elsewhere == ["mcp"] and "mcp" in pc.removed_books
    assert not [p for p in drive.paths() if p.startswith("books/mcp/")]  # the PC's copy never goes up again


def test_two_devices_with_one_id_notice_and_one_steps_aside(tmp_path):
    drive = MemoryDrive()
    pc = Engine(tmp_path / "pc", "windows-1", sync.PREPARES, drive, name="PC")
    copy = Engine(tmp_path / "copy", "windows-1", sync.PREPARES, drive, name="Copy")
    for e in (pc, copy):
        prepared_book(e.root)
    study(pc.root, "mcp", 60)
    run(pc.sync(now_ms=NOW))
    study(copy.root, "mcp", 45)
    run(copy.sync(now_ms=NOW))  # not seen yet: copy never uploaded here, so the file isn't "ours" to it
    study(pc.root, "mcp", 10)
    report = run(pc.sync(now_ms=NOW))
    assert report.device_clash and report.uploaded == 0


def test_every_device_sees_the_others_by_name_and_signing_out_takes_the_note_away(tmp_path):
    drive, pc, phone = engines(tmp_path)
    run(pc.sync(now_ms=NOW))
    report = run(phone.sync(now_ms=NOW))
    assert [(d.name, d.this_device) for d in report.devices] == [("Sam's phone", True), ("Sam's PC", False)]
    run(phone.remove_note())
    assert "deviceinfo/web-1.json" not in drive.paths()
    run(phone.sync(now_ms=NOW))  # signed out: no sync puts it back
    assert "deviceinfo/web-1.json" not in drive.paths()
    phone.signed_in()
    run(phone.sync(now_ms=NOW))
    assert "deviceinfo/web-1.json" in drive.paths()


def test_a_file_another_device_deleted_is_created_again(tmp_path):
    drive, pc, _ = engines(tmp_path)
    prepared_book(pc.root)
    run(pc.sync(now_ms=NOW))
    for f, _ in list(drive.files.values()):
        if f.path == "books/mcp/book.json":
            run(drive.delete(f))
    write(pc.root / "books" / "mcp" / "book.json", '{"title":"MCP 2"}')
    report = run(pc.sync(now_ms=NOW))
    assert report.problems == [] and drive.data("books/mcp/book.json") == b'{"title":"MCP 2"}'


# A second Google account (the NotebookLM account's Drive is full, say).


def test_a_full_drive_says_so(tmp_path):
    drive = MemoryDrive(quota=200)
    _, pc, _ = engines(tmp_path, drive)
    prepared_book(pc.root)
    report = run(pc.sync(account="notebooklm@gmail.com", now_ms=NOW))
    assert report.full and report.problems


def test_syncing_with_another_account_sends_the_whole_library_there_and_keeps_each_accounts_records(tmp_path):
    first, second = MemoryDrive(), MemoryDrive()
    pc = Engine(tmp_path / "pc", "windows-1", sync.PREPARES, first, name="PC")
    prepared_book(pc.root)
    study(pc.root, "mcp", 60)
    run(pc.sync(account="a@gmail.com", now_ms=NOW))
    pc.remove("mcp")  # removed while syncing with a@, and that sync hasn't happened yet

    pc.store = second
    report = run(pc.sync(account="b@gmail.com", now_ms=NOW))
    # The removal belongs to a@'s library: b@'s gets the book, and nothing of a@'s is touched from here.
    assert report.problems == [] and "books/mcp/book.json" in second.paths()
    assert "removed/mcp.json" not in second.paths() and "books/mcp/book.json" in first.paths()

    pc.store = first
    run(pc.sync(account="A@gmail.com ", now_ms=NOW))  # the same account, however it's typed
    assert "removed/mcp.json" in first.paths() and "books/mcp/book.json" not in first.paths()


def test_signing_in_to_another_account_and_back_is_not_a_clash(tmp_path):
    first, second = MemoryDrive(), MemoryDrive()
    pc = Engine(tmp_path / "pc", "windows-1", sync.PREPARES, first, name="PC")
    prepared_book(pc.root)
    study(pc.root, "mcp", 60)
    run(pc.sync(account="a@gmail.com", now_ms=NOW))
    pc.store = second
    study(pc.root, "mcp", 30)
    run(pc.sync(account="b@gmail.com", now_ms=NOW))
    pc.store = first
    report = run(pc.sync(account="a@gmail.com", now_ms=NOW))
    assert not report.device_clash and report.problems == []


def test_a_book_sent_to_one_account_is_never_sent_to_another_too(tmp_path):
    first, second = MemoryDrive(), MemoryDrive()
    phone = Engine(tmp_path / "phone", "web-1", sync.STUDIES, first, name="Phone", kind="web")
    write(phone.inbox / "q1.pdf", "%PDF")
    write(phone.inbox / "q1.json", '{"title":"Q"}')
    run(phone.sync(account="a@gmail.com", now_ms=NOW))
    phone.store = second
    run(phone.sync(account="b@gmail.com", now_ms=NOW))
    assert not [p for p in second.paths() if p.startswith("inbox/")]


# Time counted under an id given up.


def test_time_counted_under_an_old_id_is_counted_once(tmp_path):
    folder = tmp_path / "books" / "mcp"
    study(tmp_path, "mcp", 100)
    progress.save_counted({"old-1": {"2026-12-04": 40}}, folder)
    write(folder / "devices" / "old-1.json", progress.encode({**progress.empty(), "log": {"2026-12-04": 40}}))
    _, merged = progress.load_merged(folder)
    assert merged["log"]["2026-12-04"] == 100
    # Its file gone from this Drive: nothing is taken off.
    (folder / "devices" / "old-1.json").unlink()
    _, merged = progress.load_merged(folder)
    assert merged["log"]["2026-12-04"] == 100
    up = json.loads(
        progress.uploadable({"old-1": {"2026-12-04": 40}}, (folder / "progress.json").read_bytes(), {"old-1"})
    )
    assert up["log"] == {"2026-12-04": 60}


def test_the_older_counted_elsewhere_shape_still_reads(tmp_path):
    write(tmp_path / ".counted-elsewhere.json", '{"log":{"d":5},"ids":["a","b"]}')
    assert progress.load_counted(tmp_path) == {"a": {"d": 5.0}, "b": {}}


@pytest.mark.parametrize("status", [404])
def test_deleting_what_is_already_gone_is_fine(tmp_path, status):
    drive, pc, _ = engines(tmp_path)
    drive.fail = lambda op, path: DriveError(status) if op == "delete" else None
    pc.remove("nothing")
    assert run(pc.sync(now_ms=NOW)).problems == []
