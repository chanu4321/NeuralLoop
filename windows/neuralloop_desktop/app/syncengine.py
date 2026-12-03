"""One sync between this device's library folder and the Drive app folder: look at both sides, make a plan,
carry it out (SyncEngine.swift, rule for rule). On disk (the library's home):

    books/<id>/…                    the book folder (a preparer's pipeline output; a studying device's copy)
    books/<id>/progress.json        this device's own progress (only its own study time goes in here)
    books/<id>/devices/<dev>.json   other devices' progress, downloaded (merged when read)
    inbox/<uuid>.{pdf,epub,json}    books added on a studying device, on their way to a preparer
    sync-state.json                 file hashes (so big media isn't re-hashed), inbox and account bookkeeping

Pure rules live in core/sync.py; this does the I/O. Every Drive call is awaited, so the same engine runs in
the Windows app and in the phone's web app (Pyodide)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ..core import progress, sync
from ..core.pipeline_run import is_valid_id
from ..core.sync import SyncFile
from .drive import DriveError


def file_md5(path: Path) -> str:
    h = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Report:
    uploaded: int = 0
    downloaded: int = 0
    deleted: int = 0
    bytes: int = 0
    arrived: list[Path] = field(default_factory=list)  # preparer: inbox books waiting to be prepared
    removed_elsewhere: list[str] = field(default_factory=list)  # books removed elsewhere still here: let go
    device_clash: bool = False  # another device writes our progress files: nothing went up; take a new id
    forgotten: int = 0  # other devices' progress copies whose file left the Drive: removed here
    devices: list[sync.DeviceInfo] = field(
        default_factory=list
    )  # every device on the library, this one first
    problems: list[str] = field(default_factory=list)
    full: bool = False  # the Drive said it has no room (an upload was refused for space)


class Engine:
    def __init__(self, root: Path, device: str, role: str, store, name: str = "", kind: str = "windows"):
        self.root, self.device, self.role, self.store = root, device, role, store
        self.name, self.kind = name, kind
        self.state = self._load()
        self.note_removed = False  # signed out: this device's note is never written until signed in again
        self.state.retire_other_ids(device)
        self._seen: set[str] = set()

    @property
    def books(self) -> Path:
        return self.root / "books"

    @property
    def inbox(self) -> Path:
        return self.root / "inbox"

    @property
    def state_file(self) -> Path:
        return self.root / "sync-state.json"

    def _load(self) -> sync.State:
        try:
            return sync.State.parse(json.loads(self.state_file.read_bytes()))
        except (OSError, ValueError):
            return sync.State()

    @staticmethod
    def removed_books_saved_in(root: Path) -> set[str]:
        """Books removed on any device, as last saved (readable before signing in, so ids are never
        reused)."""
        try:
            return sync.State.parse(json.loads((root / "sync-state.json").read_bytes())).removed_ever
        except (OSError, ValueError):
            return set()

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(f"sync-state.json.{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(self.state.plain(), sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.state_file)

    # What the app tells the engine.

    @property
    def removed_books(self) -> set[str]:
        return set(self.state.removed_ever)

    def mark_taken(self, book_file: Path) -> None:
        """A preparer made a book from an inbox upload: the upload (and its sidecar) leave the Drive."""
        stem, ext = book_file.stem, book_file.suffix.lstrip(".")
        for e in (ext, "json"):
            path = f"inbox/{stem}.{e}"
            self.state.taken.add(path)
            self.state.tries.pop(path, None)
            self.state.untitled.discard(path)
            (self.inbox / f"{stem}.{e}").unlink(missing_ok=True)
        self.save()

    def mark_failed(self, book_file: Path, now_ms: float) -> None:
        path = f"inbox/{book_file.name}"
        count = int((self.state.tries.get(path) or {}).get("count", 0)) + 1
        self.state.tries[path] = {"count": count, "last": now_ms}
        self.save()

    def remove(self, book_id: str) -> None:
        """Removed here: it leaves the Drive (of the account signed in now) on the next sync."""
        if not is_valid_id(book_id):
            return
        r = self.state.records
        r["removed"].add(book_id)
        r["removeFromDrive"].add(book_id)
        self.state.removed_ever.add(book_id)
        self.save()

    async def forget_inbox(self) -> None:
        """'Remove all books': every book waiting in the inbox leaves the Drive too, timed by the Drive's
        clock."""
        local = {f"inbox/{p.name}" for p in _children(self.inbox)}
        r = self.state.records
        r["dropInbox"] |= {p for p in r["sent"] | local if sync.is_inbox(p)}
        self.state.tries = {}
        r["dropInboxPending"] = True
        self.save()
        try:
            listed = await self.store.list()
        except (DriveError, OSError):
            return
        self.state.forget_inbox(listed)
        self.save()

    def signed_in(self) -> None:
        self.note_removed = False

    async def remove_note(self) -> None:
        """Signing out: this device's note leaves the Drive, and no sync writes it again until `signed_in`."""
        self.note_removed = True
        self.state.note_at = self.state.note_name = self.state.note_device = None
        self.save()
        for f in await self.store.list():
            if f.path == sync.device_info_path(self.device):
                await self._delete(f)

    # One sync.

    async def sync(
        self, wanted_media: set[str] = frozenset(), account: str | None = None, now_ms: float = 0
    ) -> Report:
        self.root.mkdir(parents=True, exist_ok=True)
        self.state.use_account(account, self.device)
        r = self.state.records
        remote = await self.store.list()
        report = Report()
        remote = await self._settle_retired(remote, report)
        owners = sync.progress_owners(remote)
        local = self.scan(owners)
        local_by_path = {f.path: f.md5 for f in local}
        kept, _ = sync.deduplicated(remote)
        if sync.device_clash(kept, self.device, r["uploaded"], r["attempted"], local_by_path):
            report.device_clash = True
            self._record_clash(kept)
            self.save()
            return report

        # Removals: ours go up (a marker, then the book's files leave the Drive); others' come down.
        for book_id in sorted(r["removeFromDrive"]):
            marker = self.root / f".removed-{book_id}.json"
            try:
                marker.write_text(json.dumps({"removedBy": self.device}), encoding="utf-8")
                if not any(f.path == sync.removed_path(book_id) for f in remote):
                    await self.store.upload(marker, sync.removed_path(book_id), None)
                r["removeFromDrive"].discard(book_id)
            except (DriveError, OSError) as e:
                self._problem(report, f"removing {book_id}", e)
            finally:
                marker.unlink(missing_ok=True)
        markers = {b for f in remote if (b := sync.removed_book(f.path))}
        r["removed"] |= markers
        self.state.removed_ever |= markers
        gone: set[str] = set()
        for f in remote:
            b = sync.book(f.path)
            if b is not None and b in r["removed"]:
                try:
                    await self._delete(f)
                    report.deleted += 1
                    gone.add(f.id or f.path)
                except (DriveError, OSError) as e:
                    self._problem(report, f.path, e)
        remote = [f for f in remote if (f.id or f.path) not in gone]
        for book_id in sorted(r["removed"]):
            if (self.books / book_id).exists():
                report.removed_elsewhere.append(book_id)

        # "Remove all books": inbox uploads leave the Drive.
        if r["dropInboxPending"]:
            self.state.forget_inbox(remote)
        if r["dropInbox"] or r["dropInboxBefore"] is not None:
            dropping, before = set(r["dropInbox"]), r["dropInboxBefore"]
            failed = False
            for f in remote:
                if sync.is_inbox(f.path) and sync.drops(f, dropping, before):
                    try:
                        await self._delete(f)
                        report.deleted += 1
                        gone.add(f.id or f.path)
                        r["sent"].discard(f.path)
                    except (DriveError, OSError) as e:
                        failed = True
                        self._problem(report, f.path, e)
            remote = [f for f in remote if (f.id or f.path) not in gone]
            if not failed:
                r["dropInbox"] -= dropping
                if r["dropInboxBefore"] == before:
                    r["dropInboxBefore"] = None

        # Our own progress already matching the Drive counts as ours, as does a send whose answer was lost.
        for f in remote:
            if sync.progress_device(f.path) == self.device and (
                local_by_path.get(f.path) == f.md5 or f.md5 in r["attempted"].get(f.path, [])
            ):
                r["uploaded"][f.path] = f.md5
                r["attempted"].pop(f.path, None)
                self.state.prune_logs(f.path)

        settled = self.state.taken if self.role == sync.PREPARES else self.state.sent_anywhere()
        plan = sync.make(local, remote, self.device, self.role, set(wanted_media), settled, r["removed"])
        untitled: set[str] = set()  # inbox sidecars that couldn't go up: their books wait
        for f in plan.uploads:
            waits_for_title = f.path.rsplit(".", 1)[0] + ".json" in untitled
            if sync.is_inbox(f.path) and not f.path.endswith(".json") and waits_for_title:
                continue
            snapshot: Path | None = None
            try:
                source = self.local_path(f.path)
                if source is None:
                    continue
                if sync.progress_device(f.path) == self.device:
                    # What's sent is noted (and saved) before it goes, from a copy a study tick can't change.
                    snapshot = self.root / f".sending-{uuid.uuid4().hex}.json"
                    data = source.read_bytes()
                    b = sync.book(f.path)
                    counted = progress.load_counted(self.books / b) if b else None
                    adjusted = progress.uploadable(counted, data, owners.get(b, set())) if counted else None
                    snapshot.write_bytes(adjusted if adjusted is not None else data)
                    source = snapshot
                    sent_md5 = file_md5(snapshot)
                    r["attempted"][f.path] = sync.remembered(r["attempted"].get(f.path, []), sent_md5)
                    with contextlib.suppress(ValueError):
                        log = progress.normalize(json.loads(snapshot.read_bytes()))["log"]
                        r["sentLogs"].setdefault(f.path, {})[sent_md5] = log
                    self.state.prune_logs(f.path)
                    self.save()
                try:
                    stored = await self.store.upload(source, f.path, f.id)
                except DriveError as e:
                    if e.status != 404 or f.id is None:
                        raise
                    stored = await self.store.upload(source, f.path, None)  # deleted since we looked
                report.uploaded += 1
                report.bytes += f.size
                if sync.is_inbox(f.path):
                    r["sent"].add(f.path)
                if sync.progress_device(f.path) == self.device:
                    attempted = r["attempted"].get(f.path) or [f.md5]
                    r["uploaded"][f.path] = stored.md5 or attempted[-1]
                    r["attempted"].pop(f.path, None)
                    self.state.prune_logs(f.path)
            except (DriveError, OSError) as e:
                if sync.is_inbox(f.path) and f.path.endswith(".json"):
                    untitled.add(f.path)
                self._problem(report, f.path, e)
            finally:
                if snapshot is not None:
                    snapshot.unlink(missing_ok=True)

        for f in plan.downloads:
            try:
                destination = self.local_path(f.path)
                if destination is None:
                    continue  # never outside the library folder
                await self.store.download(f, destination)
                report.downloaded += 1
                report.bytes += f.size
                self._remember(destination, f.md5)
            except (DriveError, OSError) as e:
                self._problem(report, f.path, e)

        # Another device's progress whose file left the Drive stops counting here.
        listed = {f.path for f in remote}
        for f in local:
            b = sync.book(f.path)
            if f.path in listed or (b is not None and b in r["removed"]):
                continue
            owner = sync.progress_device(f.path)
            where = self.local_path(f.path)
            if owner is None or owner == self.device or where is None:
                continue
            try:
                where.unlink()
                report.forgotten += 1
            except FileNotFoundError:
                pass
            except OSError as e:
                self._problem(report, f.path, e)

        undeleted: set[str] = set()
        for f in plan.deletes:
            try:
                await self._delete(f)
                report.deleted += 1
            except (DriveError, OSError) as e:
                undeleted.add(f.path)
                self._problem(report, f.path, e)
        for f in plan.deletes:
            if f.path in self.state.taken and f.path not in undeleted:
                self.state.taken.discard(f.path)

        if self.role == sync.PREPARES:
            self._offer_inbox(report, {f.path for f in remote}, now_ms)
        else:
            # Books a preparer has picked up: their uploads are gone from the Drive, so the copies here can
            # go.
            uploading = {f.path for f in plan.uploads}
            for path in sorted(r["sent"]):
                if path not in listed and path not in uploading:
                    if where := self.local_path(path):
                        where.unlink(missing_ok=True)
                    r["sent"].discard(path)

        report.devices = await self._device_list(remote, now_ms, report)
        self.save()
        return report

    # Device notes.

    async def _device_list(
        self, remote: list[SyncFile], now_ms: float, report: Report
    ) -> list[sync.DeviceInfo]:
        path = sync.device_info_path(self.device)
        notes, _ = sync.deduplicated([f for f in remote if sync.device_info(f.path) is not None])
        mine = next((f for f in notes if f.path == path), None)
        written_at = self.state.note_at if self.state.note_device == self.device else None
        retired: set[str] = set()
        drive_now = max((f.modified for f in remote if f.modified is not None), default=None)
        due = (
            mine is None
            or written_at is None
            or self.state.note_name != self.name
            or now_ms - (written_at or 0) >= sync.NOTE_EVERY_MS
        )
        if not self.note_removed and due:
            note = sync.device(self.device, self.name, self.kind, now_ms)
            file = self.root / f".deviceinfo-{self.device}.json"
            try:
                file.write_text(json.dumps(note.note()), encoding="utf-8")
                try:
                    stored = await self.store.upload(file, path, mine.id if mine else None)
                except DriveError as e:
                    if e.status != 404 or mine is None:
                        raise
                    stored = await self.store.upload(file, path, None)
                if self.note_removed:  # signed out while it was on its way up: take it back down
                    with contextlib.suppress(DriveError, OSError):
                        await self._delete(stored)
                else:
                    if stored.modified is not None:
                        drive_now = max(drive_now or stored.modified, stored.modified)
                    old = self.state.note_device
                    if old and old != self.device and is_valid_id(old):
                        retired.add(old)
                        for stale in notes:
                            if stale.path == sync.device_info_path(old):
                                try:
                                    await self._delete(stale)
                                except (DriveError, OSError) as e:
                                    self._problem(report, stale.path, e)
                    self.state.note_at, self.state.note_name, self.state.note_device = (
                        now_ms,
                        self.name,
                        self.device,
                    )
            except (DriveError, OSError) as e:
                self._problem(report, path, e)
            finally:
                file.unlink(missing_ok=True)
        others: list[sync.DeviceInfo] = []
        present: set[str] = set()
        for f in notes:
            device_id = sync.device_info(f.path)
            if device_id is None or device_id == self.device or device_id in retired:
                continue
            cached = self.state.notes.get(device_id)
            info: sync.DeviceInfo | None = None
            if cached and cached.get("md5") == f.md5 and f.md5:
                info = sync.read_note(cached.get("info"), device_id, now_ms)
            if info is None:
                if f.size >= 4096:
                    continue
                temp = self.root / f".deviceinfo-read-{uuid.uuid4().hex}.json"
                try:
                    await self.store.download(f, temp)
                    info = sync.read_note(json.loads(temp.read_bytes()), device_id, now_ms)
                except ValueError:
                    info = None
                except (DriveError, OSError) as e:
                    self._problem(report, f.path, e)
                    continue
                finally:
                    temp.unlink(missing_ok=True)
                if info is None:
                    continue
            info.last_sync = sync.clamped(info.last_sync, now_ms)
            if (
                f.modified is not None
                and drive_now is not None
                and drive_now - f.modified > sync.STALE_NOTE_MS
            ):
                try:
                    await self._delete(f)  # a device long gone: tidy its note away
                except (DriveError, OSError) as e:
                    self._problem(report, f.path, e)
                continue
            self.state.notes[device_id] = {"md5": f.md5, "info": info.note()}
            present.add(device_id)
            others.append(info)
        self.state.notes = {k: v for k, v in self.state.notes.items() if k in present}
        me = sync.device(self.device, self.name, self.kind, now_ms, this_device=True)
        return sync.unique_devices([me, *sorted(others, key=lambda d: d.name.casefold())])

    # Ids given up.

    async def _settle_retired(self, remote: list[SyncFile], report: Report) -> list[SyncFile]:
        retired = self.state.records["retired"]
        if not retired:
            return remote
        ours, _ = sync.retired_on_drive(remote, retired)
        unsettled: set[str] = set()
        for f in ours:
            try:
                await self._delete(f)
                report.deleted += 1
            except (DriveError, OSError) as e:
                unsettled.add(f.path)
                self._problem(report, f.path, e)
        mine = {f.id or f.path for f in ours}
        remote = [f for f in remote if (f.id or f.path) not in mine]
        for path, md5s in list(retired.items()):
            copy = self.local_path(path)
            with contextlib.suppress(OSError):
                if copy is not None and file_md5(copy) in md5s:
                    copy.unlink()
            if path not in unsettled:
                del retired[path]
        return remote

    def _record_clash(self, remote: list[SyncFile]) -> None:
        """Another device writes this id's progress: before this device takes a new id, what it sent under
        this one is noted per book as counted elsewhere, so under its new id only time beyond that counts."""
        r = self.state.records
        there = {f.path: f.md5 for f in remote}
        owners = sync.progress_owners(remote)
        for folder in _children(self.books):
            if not folder.is_dir() or not is_valid_id(folder.name):
                continue
            path = sync.progress_path(folder.name, self.device)
            logs = r["sentLogs"].get(path, {})
            counted = progress.load_counted(folder) or {}
            if self.device in counted:
                continue
            if path in there and there[path] in logs:
                sent = logs[there[path]]
            elif path in r["uploaded"] and r["uploaded"][path] in logs:
                sent = logs[r["uploaded"][path]]
            elif path not in r["uploaded"] and path not in r["attempted"]:
                sent = {}
            else:
                own = progress.load(folder)["log"]
                sent = progress.counted_beyond(counted, own, owners.get(folder.name, set()))
            progress.counted_add(counted, self.device, sent)
            with contextlib.suppress(OSError):
                progress.save_counted(counted, folder)
        self.state.clashed.add(self.device)

    def _offer_inbox(self, report: Report, remote: set[str], now_ms: float) -> None:
        """A preparer: every inbox book here not taken yet, unless it's waiting out a back-off or Pip gave up.
        A book whose sidecar is in the Drive but not here yet waits for it; one whose sidecar isn't in the
        Drive either waits one sync, then goes ahead without a title."""
        files = sorted(_children(self.inbox), key=lambda p: p.name)
        names = {f"inbox/{p.name}" for p in files}
        self.state.untitled = {p for p in self.state.untitled if p in names}
        for url in files:
            path = f"inbox/{url.name}"
            if (
                url.suffix.lower() not in (".pdf", ".epub")
                or not sync.is_inbox(path)
                or path in self.state.taken
            ):
                continue
            sidecar = url.with_suffix(".json")
            if not sidecar.exists():
                if f"inbox/{sidecar.name}" in remote:
                    continue
                if path not in self.state.untitled:
                    self.state.untitled.add(path)
                    continue
            attempt = self.state.tries.get(path) or {}
            count = int(attempt.get("count", 0))
            if sync.inbox_gave_up(count):
                title = inbox_title(url)
                named = f"“{title}”" if title else "a book"
                tries = sync.INBOX_MAX_ATTEMPTS
                report.problems.append(
                    f"Pip couldn't prepare {named} from your other device after {tries} tries. "
                    "Add it again there to give it another go."
                )
            elif sync.inbox_due(count, float(attempt.get("last", 0)), now_ms):
                report.arrived.append(url)

    # The local side.

    def scan(self, owners: dict[str, set[str]] | None = None) -> list[SyncFile]:
        """This device's files in Drive layout."""
        owners = owners or {}
        self._seen = set()
        files: list[SyncFile] = []
        for folder in sorted(_children(self.books)):
            if not folder.is_dir() or not is_valid_id(folder.name):
                continue
            book_id = folder.name
            own = folder / "progress.json"
            own_path = sync.progress_path(book_id, self.device)
            counted = progress.load_counted(folder)
            adjusted = None
            if counted and own.exists():
                with contextlib.suppress(OSError):
                    adjusted = progress.uploadable(counted, own.read_bytes(), owners.get(book_id, set()))
            if adjusted is not None:
                files.append(SyncFile(own_path, sync.md5(adjusted), len(adjusted)))
            elif f := self._hashed(own, own_path):
                files.append(f)
            for other in sorted(_children(folder / "devices")):
                f = (
                    self._hashed(other, sync.progress_path(book_id, other.stem))
                    if other.suffix == ".json"
                    else None
                )
                if f:
                    files.append(f)
            for dirpath, _dirs, names in os.walk(folder):
                for name in sorted(names):
                    full = Path(dirpath) / name
                    if not full.is_file() or full.is_symlink():
                        continue
                    relative = full.relative_to(folder).as_posix()
                    if sync.is_private(relative):
                        continue
                    if f := self._hashed(full, f"books/{book_id}/{relative}"):
                        files.append(f)
        for item in sorted(_children(self.inbox)):
            if item.is_file() and (f := self._hashed(item, f"inbox/{item.name}")):
                files.append(f)
        self.state.hashes = {k: v for k, v in self.state.hashes.items() if k in self._seen}
        return files

    def local_path(self, path: str) -> Path | None:
        """Where a Drive path lives on this device: inside a book's folder or the inbox, or nowhere."""
        b, owner = sync.book(path), sync.progress_device(path)
        if b is not None and owner is not None:
            folder = self.books / b
            return folder / "progress.json" if owner == self.device else folder / "devices" / f"{owner}.json"
        if b is not None:
            container = self.books / b
        elif sync.is_inbox(path):
            container = self.inbox
        else:
            return None
        target = Path(os.path.normpath(self.root / path))
        base = Path(os.path.normpath(container))
        return target if base in target.parents else None

    def _hashed(self, path: Path, as_path: str) -> SyncFile | None:
        key = str(path)
        self._seen.add(key)
        try:
            st = path.stat()
        except OSError:
            return None
        cached = self.state.hashes.get(key)
        if cached and cached.get("size") == st.st_size and cached.get("modified") == st.st_mtime:
            return SyncFile(as_path, cached["md5"], st.st_size)
        try:
            digest = file_md5(path)
        except OSError:
            return None
        self.state.hashes[key] = {"size": st.st_size, "modified": st.st_mtime, "md5": digest}
        return SyncFile(as_path, digest, st.st_size)

    def _remember(self, path: Path, md5: str) -> None:
        with contextlib.suppress(OSError):
            st = path.stat()
            self.state.hashes[str(path)] = {"size": st.st_size, "modified": st.st_mtime, "md5": md5}

    async def _delete(self, f: SyncFile) -> None:
        """Deleting something already gone is fine (another device got there first)."""
        try:
            await self.store.delete(f)
        except DriveError as e:
            if e.status != 404:
                raise

    @staticmethod
    def _problem(report: Report, what: str, e: Exception) -> None:
        if isinstance(e, DriveError) and e.full:
            report.full = True
        report.problems.append(f"{what}: {e}")


def inbox_title(book_file: Path) -> str | None:
    try:
        title = json.loads(book_file.with_suffix(".json").read_bytes()).get("title")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(title, str):
        return None
    return title.strip()[:200] or None


def _children(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []


def remove_tree(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
