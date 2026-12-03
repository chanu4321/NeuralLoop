"""What to upload, download, and delete so this device and the library in the person's Google Drive app folder
agree (SyncPlan.swift, and the pure parts of SyncEngine.swift: the device notes, the sync state's records).

Files are stored flat in the app folder (`drive.appdata`), named by their library path:

    books/<id>/book.json, books/<id>/chapters/…, books/<id>/media/…, books/<id>/knowledge-graph.json
    books/<id>/progress/<device>.json   each device's own progress: only that device ever writes it
    inbox/<uuid>.{pdf,epub} + inbox/<uuid>.json   books added on a device that can't prepare them
    removed/<id>.json                   a book removed on some device: every device drops it
    deviceinfo/<device>.json            a device's note about itself (name, kind, last sync)

A device that prepares books (the Mac, a Windows PC: role "mac") owns book files; a device that only studies
(the iPad, the phone's web app: role "pad") only reads them, and fetches media when a chapter is opened. The
role names are the Mac's, so the two cores' rules and shared test cases read the same.
"""

import hashlib
import math
import unicodedata
from dataclasses import dataclass, field

from .pipeline_run import is_valid_id

PREPARES = "mac"  # prepares books: uploads book files, takes books from the inbox
STUDIES = "pad"  # studies only: downloads books (media on demand), sends books it adds to the inbox

# What a device calls itself in its note (`kind`). The Mac reads a kind it doesn't know as a Mac, which only
# matters for the name it shows when a note has none.
KINDS = ("mac", "pad", "windows", "web")

MAX_DOWNLOAD_BYTES = 2 << 30  # the biggest file sync downloads (a long video is well under this)
NOTE_EVERY_MS = 15 * 60 * 1000.0  # how often a device rewrites its note while syncing
STALE_NOTE_MS = (
    90 * 86_400_000.0
)  # a note not rewritten for this long (by the Drive's clock) is a device gone
INBOX_MAX_ATTEMPTS = 5
SENT_KEEP = 5


@dataclass(frozen=True)
class SyncFile:
    """A file in the library as this device or the Drive sees it. `id` and `modified` (Unix ms, the Drive's
    clock) are only known for files in the Drive."""

    path: str
    md5: str
    size: int
    id: str | None = None
    modified: float | None = None


@dataclass
class Plan:
    uploads: list[SyncFile] = field(
        default_factory=list
    )  # local files to send (with the remote id to replace)
    downloads: list[SyncFile] = field(default_factory=list)  # remote files to fetch
    deletes: list[SyncFile] = field(
        default_factory=list
    )  # remote files to remove (taken inbox books, duplicates)

    @property
    def empty(self) -> bool:
        return not (self.uploads or self.downloads or self.deletes)


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


# Layout.


def book(path: str) -> str | None:
    """'books/<id>/…' → the book id."""
    parts = path.split("/")
    return parts[1] if len(parts) >= 3 and parts[0] == "books" and is_valid_id(parts[1]) else None


def progress_device(path: str) -> str | None:
    """'books/<id>/progress/<device>.json' → the device."""
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != "books" or parts[2] != "progress" or not parts[3].endswith(".json"):
        return None
    device = parts[3][:-5]
    return device if is_valid_id(device) else None


def progress_path(book_id: str, device: str) -> str:
    return f"books/{book_id}/progress/{device}.json"


def removed_book(path: str) -> str | None:
    if not (path.startswith("removed/") and path.endswith(".json")):
        return None
    book_id = path[8:-5]
    return book_id if is_valid_id(book_id) else None


def removed_path(book_id: str) -> str:
    return f"removed/{book_id}.json"


def device_info(path: str) -> str | None:
    if not (path.startswith("deviceinfo/") and path.endswith(".json")):
        return None
    device = path[11:-5]
    return device if is_valid_id(device) else None


def device_info_path(device: str) -> str:
    return f"deviceinfo/{device}.json"


def is_inbox(path: str) -> bool:
    """'inbox/<name>.{pdf,epub,json}': one file, named with letters, digits, and dashes."""
    if not path.startswith("inbox/"):
        return False
    name = path[6:]
    stem, dot, ext = name.rpartition(".")
    return bool(dot) and ext in ("pdf", "epub", "json") and is_valid_id(stem)


def is_private(relative: str) -> bool:
    """Files that never leave the device they're on (logs, locks, run state, the pipeline's working files)."""
    parts = relative.split("/")
    name, top = parts[-1], parts[0]
    return (
        top in ("raw", "devices")
        or name.startswith(".")
        or name.endswith((".tmp", ".wav"))
        or relative
        in ("pipeline.log", "state.json", "meta.json", "progress.json", "book-data.js", "activity.json")
        or relative in ("index.html", "styles.css", "app.js", "pip-poses.js")  # the old study site
        or relative.startswith(("source.", "progress.json.unreadable"))
        or "podcast-lines/" in relative
    )


def is_safe_remote(path: str) -> bool:
    """Whether a path from the Drive is one this app could have written, so it's safe to place on disk: no
    segment that climbs out (".", ".."), no empty segment, backslash or NUL, and never a device's private
    file."""
    parts = path.split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        return False
    if is_inbox(path) or removed_book(path) is not None:
        return True
    if progress_device(path) is not None:
        return book(path) is not None
    if book(path) is None:
        return False
    return not is_private("/".join(parts[2:]))


def media_chapter(path: str) -> int | None:
    """Media and original PDF pages, fetched when a chapter is opened: 'media/03-podcast.m4a' → 3."""
    if book(path) is None:
        return None
    parts = [p for p in path.split("/") if p]
    if len(parts) < 4:
        return None
    is_media = parts[2] == "media" or (
        parts[2] == "chapters" and len(parts) == 4 and parts[3].endswith(".pdf")
    )
    digits = ""
    for c in parts[3]:
        if not c.isdigit():
            break
        digits += c
    if not is_media or not digits:
        return None
    return int(digits)


# The plan.


def deduplicated(remote: list[SyncFile]) -> tuple[list[SyncFile], list[SyncFile]]:
    """One file per name: the newest (by the Drive's modified time, then id, so every device picks the same
    one) is kept; the others are duplicates to delete. Only names this app writes are tidied."""
    groups: dict[str, list[SyncFile]] = {}
    for f in remote:
        groups.setdefault(f.path, []).append(f)
    kept: list[SyncFile] = []
    duplicates: list[SyncFile] = []
    for path, group in groups.items():
        if len(group) < 2 or not (is_safe_remote(path) or device_info(path) is not None):
            kept += group
            continue
        ordered = sorted(
            group, key=lambda f: (f.modified if f.modified is not None else -math.inf, f.id or "")
        )
        ordered.reverse()
        kept.append(ordered[0])
        duplicates += ordered[1:]
    return sorted(kept, key=lambda f: f.path), duplicates


def make(
    local: list[SyncFile],
    remote: list[SyncFile],
    device: str,
    role: str,
    wanted_media: set[str] = frozenset(),
    taken_inbox: set[str] = frozenset(),
    removed: set[str] = frozenset(),
) -> Plan:
    """- local: this device's files in Drive layout (its own progress at books/<id>/progress/<device>.json).
    - wanted_media: "bookId:chapter" keys whose media this device wants (a studying device fetches on demand).
    - taken_inbox: inbox paths a preparing device already made into books (to delete remotely); for a studying
      device, the ones it already sent.
    - removed: books removed on any device: nothing of theirs goes up or comes down again."""
    plan = Plan()
    local_by_path: dict[str, SyncFile] = {}
    for f in local:
        local_by_path.setdefault(f.path, f)
    kept, duplicates = deduplicated(remote)
    plan.deletes = list(duplicates)
    remote_by_path: dict[str, SyncFile] = {}
    for f in kept:
        remote_by_path.setdefault(f.path, f)

    def gone(path: str) -> bool:
        b = book(path)
        return b is not None and b in removed

    for f in local:
        if gone(f.path):
            continue
        theirs = remote_by_path.get(f.path)
        owner = progress_device(f.path)
        if owner is not None:
            if owner == device and (theirs is None or theirs.md5 != f.md5):
                plan.uploads.append(SyncFile(f.path, f.md5, f.size, theirs.id if theirs else None))
        elif is_inbox(f.path):
            if role == STUDIES and theirs is None and f.path not in taken_inbox:
                plan.uploads.append(f)
        elif book(f.path) is not None and role == PREPARES and (theirs is None or theirs.md5 != f.md5):
            plan.uploads.append(SyncFile(f.path, f.md5, f.size, theirs.id if theirs else None))
    # An inbox book's sidecar (its title) goes up before the book, so a preparer never sees the book without
    # it.
    sidecars = [f for f in plan.uploads if is_inbox(f.path) and f.path.endswith(".json")]
    plan.uploads = sidecars + [f for f in plan.uploads if f not in sidecars]

    for f in kept:
        if not is_safe_remote(f.path) or f.size > MAX_DOWNLOAD_BYTES or removed_book(f.path) is not None:
            continue
        if gone(f.path):
            continue
        mine = local_by_path.get(f.path)
        differs = mine is None or mine.md5 != f.md5
        owner = progress_device(f.path)
        if owner is not None:
            if owner != device and differs:
                plan.downloads.append(f)
        elif is_inbox(f.path):
            if role == PREPARES:
                if f.path in taken_inbox:
                    plan.deletes.append(f)
                elif differs:
                    plan.downloads.append(f)
        elif (b := book(f.path)) is not None and role == STUDIES and differs:
            n = media_chapter(f.path)
            if n is not None and f"{b}:{n}" not in wanted_media:
                continue
            plan.downloads.append(f)
    return plan


# Devices sharing one id, and what this device sent.


def device_clash(
    remote: list[SyncFile],
    device: str,
    last_uploaded: dict[str, str],
    attempted: dict[str, list[str]] | None = None,
    local: dict[str, str] | None = None,
) -> bool:
    """Another device writes this device's progress files (a copied id): a copy in the Drive that's neither
    what we last uploaded, nor what we have, nor a send whose answer never came back."""
    attempted = attempted or {}
    local = local or {}
    for f in remote:
        if progress_device(f.path) != device or f.path not in last_uploaded:
            continue
        if (
            f.md5 != last_uploaded[f.path]
            and f.md5 != local.get(f.path)
            and f.md5 not in attempted.get(f.path, [])
        ):
            return True
    return False


def remembered(sent: list[str], adding: str) -> list[str]:
    """The md5s sent to one file whose answers haven't come back, oldest first: `adding` joins as the
    newest."""
    return ([m for m in sent if m != adding] + [adding])[-SENT_KEEP:]


def retired_on_drive(
    remote: list[SyncFile], retired: dict[str, list[str]]
) -> tuple[list[SyncFile], set[str]]:
    """Progress files under an id this device gave up: copies holding an md5 we wrote there are ours (they
    leave the Drive); any other copy was written since by someone else, a real device on that id."""
    ours: list[SyncFile] = []
    foreign: set[str] = set()
    for f in remote:
        if progress_device(f.path) is None or f.path not in retired:
            continue
        if f.md5 in retired[f.path]:
            ours.append(f)
        else:
            foreign.add(f.path)
    return ours, foreign


def inbox_gave_up(attempts: int) -> bool:
    return attempts >= INBOX_MAX_ATTEMPTS


def inbox_due(attempts: int, last: float, now: float) -> bool:
    """Inbox books not prepared yet are offered again after 2, 4, 8, 16 minutes, then no more."""
    if attempts <= 0:
        return True
    if inbox_gave_up(attempts):
        return False
    return now - last >= float(1 << attempts) * 60_000


def progress_owners(remote: list[SyncFile]) -> dict[str, set[str]]:
    """Per book id, the devices whose progress files are in a listing."""
    out: dict[str, set[str]] = {}
    for f in remote:
        b, owner = book(f.path), progress_device(f.path)
        if b is not None and owner is not None:
            out.setdefault(b, set()).add(owner)
    return out


def drops(f: SyncFile, paths: set[str], before: float | None) -> bool:
    """'Remove all books': listed then, or older (by the Drive's clock) than the newest file listed then. A
    file the Drive gives no time for goes only if it was listed then."""
    if f.path in paths:
        return True
    return before is not None and f.modified is not None and f.modified < before


# Device notes.

_WHITE_SPACE = set("\t\n\v\f\r \x85\xa0                　")
_INVISIBLE = {*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C, 0x200B, 0x2060, 0xFEFF}
_HIDDEN = {"Cc", "Cf", "Co", "Cs", "Cn"}


def _kept_format(c: str) -> bool:
    o = ord(c)
    if o in _INVISIBLE:
        return False
    return o in (0x200C, 0x200D) or 0xE0020 <= o <= 0xE007F


def default_name(kind: str) -> str:
    return {"pad": "An iPad", "windows": "A Windows PC", "web": "A phone"}.get(kind, "A Mac")


def clean_name(name: str, kind: str) -> str:
    """Names are shown as plain text: whitespace becomes one space; invisible characters (controls, bidi
    overrides and marks, zero-width spaces, private-use and unassigned code points) go. Joiners and tag
    characters stay (joined emoji, flags)."""
    out = []
    for c in name if isinstance(name, str) else "":
        if c in _WHITE_SPACE:
            out.append(" ")
        elif _kept_format(c) or unicodedata.category(c) not in _HIDDEN:
            out.append(c)
    one = " ".join("".join(out).split(" "))
    one = " ".join(p for p in one.split(" ") if p)[:60]
    return one or default_name(kind)


def clamped(ms: float, now_ms: float) -> float:
    """A time that could be true: never before 1970, never more than a day ahead of this device's clock."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or not math.isfinite(ms):
        return 0.0
    return float(min(max(ms, 0), now_ms + 86_400_000))


@dataclass
class DeviceInfo:
    id: str
    name: str
    kind: str
    last_sync: float  # Unix ms
    this_device: bool = False

    def note(self) -> dict:
        """What goes up as deviceinfo/<id>.json."""
        return {"name": self.name, "kind": self.kind, "lastSync": self.last_sync}

    def shown(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "lastSync": self.last_sync,
            "thisDevice": self.this_device,
        }


def device(device_id: str, name: str, kind: str, last_sync: float, this_device: bool = False) -> DeviceInfo:
    return DeviceInfo(device_id, clean_name(name, kind), kind, last_sync, this_device)


def read_note(data: object, device_id: str, now_ms: float) -> DeviceInfo | None:
    """Another device's note (already parsed JSON): one sensible line of name, a time that could be true."""
    if not isinstance(data, dict):
        return None
    kind = data.get("kind") if data.get("kind") in KINDS else "mac"
    last = data.get("lastSync")
    last = float(last) if isinstance(last, (int, float)) and not isinstance(last, bool) else 0.0
    name = data.get("name") if isinstance(data.get("name"), str) else ""
    return device(device_id, name, kind, clamped(last, now_ms))


def unique_devices(devices: list[DeviceInfo]) -> list[DeviceInfo]:
    seen: set[str] = set()
    out = []
    for d in devices:
        if d.id not in seen:
            seen.add(d.id)
            out.append(d)
    return out


# The sync state's records (sync-state.json): what this device knows about one Google account's Drive.

RECORD_FIELDS = {
    "uploaded": dict,  # our own progress paths → the md5 we last saw there
    "attempted": dict,  # … → md5s sent there whose answer never came back (the last few)
    "retired": dict,  # progress paths under an id we gave up → the md5s we wrote there
    "sentLogs": dict,  # … → md5 → the study log in it
    "removed": set,  # books removed (here or on another device) in this account's library
    "removeFromDrive": set,  # removed here, still to be taken out of the Drive
    "sent": set,  # studying device: inbox paths uploaded
    "dropInbox": set,  # "Remove all books": inbox paths to take out of the Drive
    "dropInboxBefore": None,  # … and every inbox upload older than this (the Drive's clock, Unix ms)
    "dropInboxPending": bool,  # … the Drive couldn't be listed then: the next listing stands in
}


def account_key(email: str) -> str:
    """An address names one account however it's typed; only a hash of it is kept on disk."""
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:24]


def _records(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for name, kind in RECORD_FIELDS.items():
        value = raw.get(name)
        if kind is dict:
            out[name] = dict(value) if isinstance(value, dict) else {}
        elif kind is set:
            out[name] = {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()
        elif kind is bool:
            out[name] = bool(value) if isinstance(value, bool) else False
        else:
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            out[name] = float(value) if ok else None
    return out


def _plain(value: object) -> object:
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


@dataclass
class State:
    """sync-state.json. The records of the account signed in now are `records`; other accounts' are kept aside
    in `accounts` (signing in to one and back keeps each its own)."""

    hashes: dict = field(
        default_factory=dict
    )  # local path → {size, modified, md5} (big media isn't re-hashed)
    taken: set = field(default_factory=set)  # preparer: inbox paths already made into books
    records: dict = field(default_factory=lambda: _records({}))
    account: str | None = None
    accounts: dict = field(default_factory=dict)
    removed_ever: set = field(default_factory=set)  # removed under any account (ids never reused here)
    clashed: set = field(default_factory=set)  # ids given up after a clash: never retired
    untitled: set = field(default_factory=set)  # preparer: inbox books seen once without their sidecar
    tries: dict = field(default_factory=dict)  # preparer: inbox paths → {count, last}
    note_at: float | None = None
    note_name: str | None = None
    note_device: str | None = None
    notes: dict = field(default_factory=dict)  # other devices' notes: id → {md5, info}

    @classmethod
    def parse(cls, raw: object) -> "State":
        raw = raw if isinstance(raw, dict) else {}
        state = cls()
        state.hashes = {k: v for k, v in (raw.get("hashes") or {}).items() if isinstance(v, dict)}
        state.taken = set(_records({"removed": raw.get("taken")})["removed"])
        state.records = _records(raw)
        state.account = raw.get("account") if isinstance(raw.get("account"), str) else None
        accounts = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else {}
        state.accounts = {k: _records(v) for k, v in accounts.items()}
        ever = raw.get("removedEver")
        if isinstance(ever, list):
            state.removed_ever = {v for v in ever if isinstance(v, str)}
        else:
            state.removed_ever = set(state.records["removed"]).union(
                *(r["removed"] for r in state.accounts.values())
            )
        for name in ("clashed", "untitled"):
            setattr(state, name, _records({"removed": raw.get(name)})["removed"])
        tries = raw.get("tries") if isinstance(raw.get("tries"), dict) else {}
        state.tries = {k: v for k, v in tries.items() if isinstance(v, dict)}
        for name, key in (("note_at", "noteAt"), ("note_name", "noteName"), ("note_device", "noteDevice")):
            value = raw.get(key)
            setattr(
                state,
                name,
                value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None,
            )
        notes = raw.get("notes") if isinstance(raw.get("notes"), dict) else {}
        state.notes = {k: v for k, v in notes.items() if isinstance(v, dict)}
        return state

    def plain(self) -> dict:
        out = {k: _plain(v) for k, v in self.records.items()}
        out.update(
            {
                "hashes": self.hashes,
                "taken": sorted(self.taken),
                "account": self.account,
                "accounts": {k: _plain(v) for k, v in self.accounts.items()},
                "removedEver": sorted(self.removed_ever),
                "clashed": sorted(self.clashed),
                "untitled": sorted(self.untitled),
                "tries": self.tries,
                "noteAt": self.note_at,
                "noteName": self.note_name,
                "noteDevice": self.note_device,
                "notes": self.notes,
            }
        )
        return out

    # Accounts.

    def use_account(self, email: str | None, device_id: str) -> None:
        """Signed in to `email` (None: not known, nothing changes): another account's records are put aside
        and this one's brought back. Records from before accounts were noted belong to the first account
        seen."""
        if not email:
            return
        key = account_key(email)
        if key == self.account:
            return
        current = self.records
        if self.account is not None:
            self.accounts[self.account] = current
        brought = self.accounts.pop(key, None)
        self.records = brought if brought is not None else (current if self.account is None else _records({}))
        self.account = key
        self.retire_other_ids(device_id)

    def sent_anywhere(self) -> set[str]:
        """Inbox paths sent to any account (a book is never sent to a second account's preparer too)."""
        out = set(self.records["sent"])
        for r in self.accounts.values():
            out |= r["sent"]
        return out

    def forget_inbox(self, listed: list[SyncFile]) -> None:
        r = self.records
        r["dropInbox"] |= {f.path for f in listed if is_inbox(f.path)}
        times = [f.modified for f in listed if f.modified is not None]
        if times:
            r["dropInboxBefore"] = max(r["dropInboxBefore"] or 0.0, max(times))
        r["dropInboxPending"] = False

    def prune_logs(self, path: str) -> None:
        r = self.records
        known = set(r["attempted"].get(path, []))
        if path in r["uploaded"]:
            known.add(r["uploaded"][path])
        logs = {k: v for k, v in r["sentLogs"].get(path, {}).items() if k in known}
        if logs:
            r["sentLogs"][path] = logs
        else:
            r["sentLogs"].pop(path, None)

    def retire_other_ids(self, device_id: str) -> None:
        """Progress sent under any id but `device_id` is remembered as retired (ours: it leaves the Drive and
        is never counted as another device's), except under an id given up after a clash."""
        r = self.records
        sent: dict[str, list[str]] = {p: [m] for p, m in r["uploaded"].items()}
        for p, ms in r["attempted"].items():
            sent[p] = sent.get(p, []) + list(ms)
        for path, md5s in sent.items():
            owner = progress_device(path)
            if owner is None or owner == device_id or owner in self.clashed:
                continue
            r["retired"][path] = sorted(set(r["retired"].get(path, [])) | set(md5s))

        def mine(path: str) -> bool:
            return progress_device(path) == device_id

        r["uploaded"] = {p: m for p, m in r["uploaded"].items() if mine(p)}
        r["attempted"] = {p: m for p, m in r["attempted"].items() if mine(p)}
        r["sentLogs"] = {p: m for p, m in r["sentLogs"].items() if mine(p)}
        r["retired"] = {p: m for p, m in r["retired"].items() if (o := progress_device(p)) and o != device_id}
