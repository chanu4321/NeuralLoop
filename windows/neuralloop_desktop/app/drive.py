"""The person's Google Drive app folder (drive.appdata: private to NeuralLoop, invisible in Drive's UI), and
an in-memory stand-in with the same behaviour for tests (DriveStore.swift). Files are flat, named by their
library path (core/sync.py).

Every call is `async`, so the sync engine runs the same in the Windows app (each call on a worker thread) and
in the phone's web app (Pyodide, where the browser's fetch does the work: web/webapi.py)."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import random
import re
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from urllib import error, parse, request

from neuralloop_books import portable

from ..core import sync
from ..core.sync import SyncFile

FIELDS = "id,name,md5Checksum,size,modifiedTime"
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_QUOTA_REASONS = {"storageQuotaExceeded", "quotaExceeded"}


class DriveError(Exception):
    """Google Drive said no (or sent something odd). `status` is HTTP's; `reason` is Drive's own word for it
    ("storageQuotaExceeded" when the Drive is full)."""

    def __init__(self, status: int, message: str = "", reason: str = ""):
        super().__init__(message or f"Google Drive answered {status}")
        self.status, self.message, self.reason = status, message, reason

    @property
    def full(self) -> bool:
        return self.status in (403, 413) and (
            self.reason in _QUOTA_REASONS or "storage quota" in self.message.lower()
        )

    def __str__(self) -> str:
        if self.full:
            return "This Google account's Drive is full."
        if self.status in (401, 403):
            return "Google Drive didn't accept the sign-in. Sign in again in Settings → Sync."
        if self.status == 0:
            return "Pip couldn't reach Google Drive. Pip will try again soon."
        if self.status == -1:
            return "Google Drive sent something Pip didn't understand. Pip will try again soon."
        if self.status == -2:
            return "This file is bigger than 2 GB, so Pip left it in Google Drive."
        tail = f": {self.message}" if self.message else ""
        return f"Google Drive answered {self.status}{tail}. Pip will try again soon."


def odd() -> DriveError:
    return DriveError(-1)


def is_file_id(file_id: str | None) -> bool:
    return isinstance(file_id, str) and bool(_FILE_ID.fullmatch(file_id))


def drive_time(text: object) -> float | None:
    """Drive's RFC 3339 times ("2026-09-30T10:00:00.250Z") as Unix ms."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000
    except ValueError:
        return None


def drive_file(raw: object) -> SyncFile:
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("id"), str)
        or not isinstance(raw.get("name"), str)
    ):
        raise odd()
    try:
        size = int(raw.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    md5 = raw.get("md5Checksum") if isinstance(raw.get("md5Checksum"), str) else ""
    return SyncFile(raw["name"], md5, size, raw["id"], drive_time(raw.get("modifiedTime")))


def problem(status: int, body: bytes) -> DriveError:
    """Google's error answer: {"error": {"message", "errors": [{"reason"}]}}."""
    try:
        err = json.loads(body).get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    message = err.get("message") if isinstance(err.get("message"), str) else ""
    reasons = [e.get("reason") for e in err.get("errors") or [] if isinstance(e, dict)]
    reason = next((r for r in reasons if isinstance(r, str)), "")
    return DriveError(status, message, reason)


async def _value(x):
    return await x if inspect.isawaitable(x) else x


class GoogleDrive:
    """Drive's REST API (v3) with a bearer token from `token(force_refresh)`: the caller refreshes it when it
    expires, and when asked to (Google refused it with a 401). `base` can point at a local stand-in
    (scripts/fake_drive.py) in development."""

    def __init__(
        self, token: Callable[[bool], object], base: str = "https://www.googleapis.com", transport=None
    ):
        self.token = token
        self.api = f"{base}/drive/v3/files"
        self.upload_api = f"{base}/upload/drive/v3/files"
        # One HTTP exchange: urllib on a worker thread; in the web app, the browser's fetch (web/webapi.py).
        self.transport = transport or (lambda *exchange: asyncio.to_thread(_exchange, *exchange))

    async def _call(
        self, method: str, url: str, body: bytes | Path | None = None, headers: dict | None = None
    ):
        async def once(force: bool):
            token = await _value(self.token(force))
            sent = {"Authorization": f"Bearer {token}", **(headers or {})}
            return await self.transport(method, url, body, sent)

        status, reply, got = await once(False)
        if status == 401:  # refused: one fresh token, one more try
            status, reply, got = await once(True)
        if not 200 <= status < 300:
            raise problem(status, reply)
        return reply, got

    async def list(self) -> list[SyncFile]:
        files: list[SyncFile] = []
        page: str | None = None
        while True:
            query = {
                "spaces": "appDataFolder",
                "pageSize": "1000",
                "fields": f"nextPageToken,files({FIELDS})",
            }
            if page:
                query["pageToken"] = page
            reply, _ = await self._call("GET", f"{self.api}?{parse.urlencode(query)}")
            try:
                data = json.loads(reply)
                files += [drive_file(f) for f in data.get("files") or []]
            except (ValueError, AttributeError) as e:
                raise odd() from e
            page = data.get("nextPageToken")
            if not page:
                return files

    async def download(self, file: SyncFile, destination: Path) -> None:
        if not is_file_id(file.id):
            raise odd()
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Next to the destination first, then swapped in whole: a reader never sees half a file.
        staged = destination.parent / f".{uuid.uuid4().hex}.download.tmp"
        try:
            await self._call("GET", f"{self.api}/{file.id}?alt=media", headers={"X-Save-To": str(staged)})
            if staged.stat().st_size > sync.MAX_DOWNLOAD_BYTES:
                raise DriveError(-2)
            portable.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)

    async def upload(self, source: Path, path: str, replacing: str | None = None) -> SyncFile:
        """Creates the file, or replaces it when `replacing` is Drive's id for it. Resumable: one request for
        the session, one PUT with the bytes (podcasts and videos too)."""
        if replacing is not None and not is_file_id(replacing):
            raise odd()
        if replacing:
            start, method, meta = f"{self.upload_api}/{replacing}", "PATCH", {}
        else:
            start, method, meta = self.upload_api, "POST", {"name": path, "parents": ["appDataFolder"]}
        _, got = await self._call(
            method,
            f"{start}?uploadType=resumable&fields={FIELDS}",
            json.dumps(meta).encode(),
            {"Content-Type": "application/json; charset=UTF-8"},
        )
        location = got.get("location") or ""
        # The upload session must be on the same host: the bearer token only ever goes to Google (or the
        # stand-in).
        want, there = parse.urlsplit(self.upload_api), parse.urlsplit(location)
        if (there.scheme, there.hostname, there.port) != (want.scheme, want.hostname, want.port):
            raise odd()
        reply, _ = await self._call("PUT", location, source)
        try:
            return drive_file(json.loads(reply))
        except ValueError as e:
            raise odd() from e

    async def delete(self, file: SyncFile) -> None:
        if file.id is None:
            return
        if not is_file_id(file.id):
            raise odd()
        await self._call("DELETE", f"{self.api}/{file.id}")


def _exchange(method: str, url: str, body, headers: dict) -> tuple[int, bytes, dict]:
    """One request: (status, body, lower-cased headers). A file body streams from disk; `X-Save-To` streams
    the answer to a file. Network trouble is status 0."""
    save_to = headers.pop("X-Save-To", None)
    data, handle = body, None
    if isinstance(body, Path):
        handle = body.open("rb")
        data = handle
        headers = {**headers, "Content-Length": str(body.stat().st_size)}
    req = request.Request(url, data=data, method=method, headers=headers)
    try:
        with request.urlopen(req, timeout=120) as reply:
            got = {k.lower(): v for k, v in reply.headers.items()}
            if save_to and 200 <= reply.status < 300:
                with open(save_to, "wb") as out:
                    while chunk := reply.read(1 << 20):
                        out.write(chunk)
                return reply.status, b"", got
            return reply.status, reply.read(), got
    except error.HTTPError as e:
        return e.code, e.read(), {k.lower(): v for k, v in (e.headers or {}).items()}
    except (error.URLError, OSError, TimeoutError):
        return 0, b"", {}
    finally:
        if handle:
            handle.close()


class MemoryDrive:
    """An in-memory Drive app folder with Google's behaviour (ids, MD5s, modified times, replace in place, 404
    for ids that are gone, several files allowed under one name, no promised order), for tests.
    `quota`: bytes it holds before answering "full", like a Drive with no space left."""

    def __init__(self, shuffled: bool = True, quota: int | None = None):
        self.files: dict[str, tuple[SyncFile, bytes]] = {}
        self.shuffled = shuffled
        self.quota = quota
        self.clock = 1_000_000_000.0
        self.next_id = 1
        self.uploads = 0
        self.fail: Callable[[str, str], DriveError | None] = lambda op, path: None

    async def list(self) -> list[SyncFile]:
        if err := self.fail("list", ""):
            raise err
        all_files = [f for f, _ in self.files.values()]
        if self.shuffled:
            random.shuffle(all_files)
            return all_files
        return sorted(all_files, key=lambda f: f.path)

    async def download(self, file: SyncFile, destination: Path) -> None:
        if err := self.fail("download", file.path):
            raise err
        stored = self.files.get(file.id or "")
        if stored is None:
            raise DriveError(404, "File not found")
        destination.parent.mkdir(parents=True, exist_ok=True)
        tmp = destination.with_name(destination.name + f".{os.getpid()}.tmp")
        tmp.write_bytes(stored[1])
        portable.replace(tmp, destination)

    async def upload(self, source: Path, path: str, replacing: str | None = None) -> SyncFile:
        if err := self.fail("upload", path):
            raise err
        data = source.read_bytes()
        if replacing is not None and replacing not in self.files:
            raise DriveError(404, "File not found")
        if self.quota is not None:
            used = sum(len(d) for i, (_, d) in self.files.items() if i != replacing)
            if used + len(data) > self.quota:
                raise DriveError(
                    403, "The user's Drive storage quota has been exceeded.", "storageQuotaExceeded"
                )
        self.uploads += 1
        return self.store(data, path, replacing)

    async def delete(self, file: SyncFile) -> None:
        if err := self.fail("delete", file.path):
            raise err
        if file.id is None:
            return
        if file.id not in self.files:
            raise DriveError(404, "File not found")
        del self.files[file.id]

    # Test helpers.

    def insert(self, data: bytes, path: str, modified: float | None = None) -> SyncFile:
        """A new file under this name, even if one exists (how duplicates appear in the Drive)."""
        return self.store(data, path, None, modified)

    def data(self, path: str) -> bytes | None:
        found = [(f, d) for f, d in self.files.values() if f.path == path]
        if not found:
            return None
        return max(found, key=lambda x: x[0].modified or 0)[1]

    def paths(self) -> list[str]:
        return sorted(f.path for f, _ in self.files.values())

    def store(self, data: bytes, path: str, file_id: str | None, modified: float | None = None) -> SyncFile:
        if file_id is None:
            file_id = f"f{self.next_id}"
            self.next_id += 1
        self.clock += 1000
        f = SyncFile(
            path, sync.md5(data), len(data), file_id, modified if modified is not None else self.clock
        )
        self.files[file_id] = (f, data)
        return f
