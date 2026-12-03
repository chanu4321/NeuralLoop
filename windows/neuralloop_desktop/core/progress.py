"""Study progress (progress.json) and merging copies of it without losing anything (Progress.swift).

Progress is a dict in progress.json's own shape: cards ("n:i" to {s, d, reps, last, due}), loop (chapter to
step to time), quiz, recall, remake, mapPos (id to [x, y]), mapSeen, last ({n, stage}), log (day to seconds),
updatedAt, stamps (key to time), watch (chapter to {audio, video} spans), reading (chapter to {pages, count,
last}). Reading it is lenient: one odd entry is skipped, never the rest. Times are Unix milliseconds.
"""

import contextlib
import json
import time
from pathlib import Path
from typing import Any

from neuralloop_books import portable

from . import coverage
from .jsonish import dumps, integer, number

FIELDS = (
    "cards",
    "loop",
    "quiz",
    "recall",
    "remake",
    "mapPos",
    "mapSeen",
    "last",
    "log",
    "updatedAt",
    "stamps",
)


def empty() -> dict:
    return {
        "cards": {},
        "loop": {},
        "quiz": {},
        "recall": {},
        "remake": {},
        "mapPos": {},
        "mapSeen": [],
        "last": None,
        "log": {},
        "updatedAt": 0.0,
        "stamps": {},
        "watch": {},
        "reading": {},
    }


def _plain_number(value: Any) -> float | None:
    return None if isinstance(value, bool) else number(value)


def _card(value: Any) -> dict | None:
    """A card's schedule; one with a missing or odd field is skipped (as the Swift app does)."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in ("s", "d", "last", "due"):
        n = _plain_number(value.get(key))
        if n is None:
            return None
        out[key] = n
    reps = integer(value.get("reps"))
    if reps is None:
        return None
    out["reps"] = reps
    return out


def _numbers(value: Any) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    return {k: n for k, v in value.items() if (n := _plain_number(v)) is not None}


def normalize(raw: Any) -> dict:
    """Lenient decoding: anything odd is skipped on its own."""
    p = empty()
    if not isinstance(raw, dict):
        return p
    if isinstance(raw.get("cards"), dict):
        p["cards"] = {k: c for k, v in raw["cards"].items() if (c := _card(v)) is not None}
    if isinstance(raw.get("loop"), dict):
        for chapter, steps in raw["loop"].items():
            if isinstance(steps, dict):
                p["loop"][chapter] = {k: n for k, v in steps.items() if (n := number(v)) is not None}
    for key in ("quiz", "recall", "remake"):
        if isinstance(raw.get(key), dict):
            p[key] = dict(raw[key])
    if isinstance(raw.get("mapPos"), dict):
        p["mapPos"] = {
            k: [float(v[0]), float(v[1])]
            for k, v in raw["mapPos"].items()
            if isinstance(v, list) and len(v) == 2 and all(_plain_number(x) is not None for x in v)
        }
    if isinstance(raw.get("mapSeen"), list):
        p["mapSeen"] = sorted({i for v in raw["mapSeen"] if (i := integer(v)) is not None})
    last = raw.get("last")
    if isinstance(last, dict) and integer(last.get("n")) is not None and isinstance(last.get("stage"), str):
        p["last"] = {"n": integer(last["n"]), "stage": last["stage"]}
    p["log"] = _numbers(raw.get("log"))
    p["updatedAt"] = _plain_number(raw.get("updatedAt")) or 0.0
    p["stamps"] = _numbers(raw.get("stamps"))
    if isinstance(raw.get("watch"), dict):
        p["watch"] = {k: coverage.watch(v) for k, v in raw["watch"].items() if k.lstrip("-").isdigit()}
    if isinstance(raw.get("reading"), dict):
        p["reading"] = {
            k: coverage.reading_record(v)
            for k, v in raw["reading"].items()
            if k.lstrip("-").isdigit() and isinstance(v, dict)
        }
    return p


def encode(p: dict) -> bytes:
    """Watching and reading are left out while empty (files from before them stay the same); keys sorted."""
    out = {k: p[k] for k in FIELDS if not (k == "last" and p["last"] is None)}
    out["watch"] = {k: coverage.encode_watch(v) for k, v in p["watch"].items()}
    out["reading"] = {k: coverage.encode_reading(v) for k, v in p["reading"].items()}
    for key in ("watch", "reading"):
        if not out[key]:
            del out[key]
    return dumps(out)


# Changes that carry their own time, so merging knows what's newest.


def _stamp(p: dict, key: str, now: float) -> None:
    p["stamps"][key] = max(p["stamps"].get(key, 0.0), now)
    p["updatedAt"] = max(p["updatedAt"], now)


def set_quiz(p: dict, key: str, value: Any, now: float) -> None:
    p["quiz"][key] = value
    _stamp(p, f"quiz.{key}", now)


def set_recall(p: dict, key: str, value: Any, now: float) -> None:
    p["recall"][key] = value
    _stamp(p, f"recall.{key}", now)


def set_remake(p: dict, key: str, value: Any, now: float) -> None:
    p["remake"][key] = value
    _stamp(p, f"remake.{key}", now)


def set_map_pos(p: dict, node: str, point: list[float], now: float) -> None:
    p["mapPos"][node] = [float(point[0]), float(point[1])]
    _stamp(p, f"mapPos.{node}", now)


def set_last(p: dict, n: int, stage: str, now: float) -> None:
    p["last"] = {"n": n, "stage": stage}
    _stamp(p, "last", now)


def merged(devices: list[dict]) -> dict:
    """Every device's progress in one.

    Cards: the latest review wins. Loop steps: done anywhere is done (earliest time). Watching: union.
    Reading: most seconds per page, furthest page. Study log: summed (each device's file holds only its own
    time). Quiz, recall, remake, map positions, where you left off: newest stamp wins (a tie goes to the most
    recently updated device).
    """
    out = empty()
    ordered = sorted(devices, key=lambda d: (d["updatedAt"], len(d["stamps"])))
    for device in ordered:
        for cid, card in device["cards"].items():
            if card["last"] >= out["cards"].get(cid, {"last": -1})["last"]:
                out["cards"][cid] = dict(card)
        for chapter, steps in device["loop"].items():
            mine = out["loop"].setdefault(chapter, {})
            for step, at in steps.items():
                mine[step] = min(mine[step], at) if step in mine else at
        for day, seconds in device["log"].items():
            out["log"][day] = out["log"].get(day, 0.0) + seconds
        for chapter, w in device["watch"].items():
            out["watch"][chapter] = (
                coverage.watch_union(out["watch"][chapter], w) if chapter in out["watch"] else w
            )
        for chapter, r in device["reading"].items():
            here = out["reading"].get(chapter)
            out["reading"][chapter] = coverage.reading_merged(here, r) if here else r
        for field in ("quiz", "recall", "remake", "mapPos"):
            for key, value in device[field].items():
                if device["stamps"].get(f"{field}.{key}", 0.0) >= out["stamps"].get(f"{field}.{key}", 0.0):
                    out[field][key] = value
        out["mapSeen"] = sorted(set(out["mapSeen"]) | set(device["mapSeen"]))
        if device["last"] is not None and device["stamps"].get("last", 0.0) >= out["stamps"].get("last", 0.0):
            out["last"] = dict(device["last"])
        for key, at in device["stamps"].items():
            out["stamps"][key] = max(out["stamps"].get(key, at), at)
        out["updatedAt"] = max(out["updatedAt"], device["updatedAt"])
    return out


def merged_same_device(a: dict, b: dict) -> dict:
    """Two copies of this device's own file: like devices, but each day keeps the larger study time."""
    out = merged([a, b])
    days = a["log"].keys() | b["log"].keys()
    out["log"] = {day: max(a["log"].get(day, 0.0), b["log"].get(day, 0.0)) for day in days}
    return out


# progress.json on disk.


def load(folder: Path, now: float | None = None) -> dict:
    """No file is a fresh start; one that isn't a JSON object is kept aside (progress.json.unreadable-<time>),
    never overwritten."""
    path = folder / "progress.json"
    try:
        data = path.read_bytes()
    except OSError:
        return empty()
    try:
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise ValueError("not an object")
        return normalize(parsed)
    except ValueError:
        stamp = int(now if now is not None else time.time())
        with contextlib.suppress(OSError):
            path.replace(folder / f"progress.json.unreadable-{stamp}")
        return empty()


def others(folder: Path) -> list[dict]:
    """Other devices' progress for this book (devices/<id>.json, downloaded by sync). When some of this
    device's study time is already counted under an id it gave up (`counted elsewhere`) and that id's file is
    here, one more entry takes that time back off, so merging counts it once."""
    found = []
    present: set[str] = set()
    with contextlib.suppress(OSError):
        for path in sorted((folder / "devices").glob("*.json")):
            with contextlib.suppress(OSError, ValueError):
                found.append(normalize(json.loads(path.read_bytes())))
                present.add(path.stem)
    counted = load_counted(folder)
    if counted:
        own = load(folder)["log"]
        correction = counted_correction(counted, own, present)
        if correction:
            fix = empty()
            fix["log"] = correction
            found.append(fix)
    return found


# Time counted under an id this device gave up (.counted-elsewhere.json: CountedElsewhere in Progress.swift).
# Two devices with one id (a copied PC, a restored backup) both carry the history up to the copy; after one
# takes a new id, only its time beyond what's counted under the old id (while that id's file is in the Drive)
# counts.

COUNTED_FILE = ".counted-elsewhere.json"


def load_counted(folder: Path) -> dict[str, dict[str, float]] | None:
    """id given up → day → seconds already counted under it (also reads the older {log, ids} shape)."""
    try:
        raw = json.loads((folder / COUNTED_FILE).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("byID"), dict):
        return {k: _numbers(v) for k, v in raw["byID"].items() if isinstance(v, dict)}
    log = _numbers(raw.get("log"))
    ids = [i for i in raw.get("ids") or [] if isinstance(i, str)] if isinstance(raw.get("ids"), list) else []
    out: dict[str, dict[str, float]] = {}
    for index, device in enumerate(ids):
        out.setdefault(device, dict(log) if index == 0 else {})
    return out


def save_counted(counted: dict[str, dict[str, float]], folder: Path) -> None:
    tmp = folder / (COUNTED_FILE + ".tmp")
    tmp.write_bytes(dumps({"byID": counted}))
    portable.replace(tmp, folder / COUNTED_FILE)


def counted_add(counted: dict[str, dict[str, float]], device: str, sent: dict[str, float]) -> None:
    """The time under `device` (just given up) joins what's counted elsewhere. An id already added changes
    nothing."""
    if device not in counted:
        counted[device] = {day: s for day, s in sent.items() if s > 0}


def counted_log(counted: dict[str, dict[str, float]], present: set[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for device, log in counted.items():
        if device in present:
            for day, seconds in log.items():
                out[day] = out.get(day, 0.0) + seconds
    return out


def counted_beyond(counted: dict, own: dict[str, float], present: set[str]) -> dict[str, float]:
    """This device's log beyond what's counted under the ids in `present` (days with nothing left go)."""
    already = counted_log(counted, present)
    return {day: left for day, s in own.items() if (left := s - already.get(day, 0.0)) > 0}


def counted_correction(counted: dict, own: dict[str, float], present: set[str]) -> dict[str, float]:
    """What merging takes off this device's own log: never more than the own log holds that day."""
    out = {}
    for day, seconds in counted_log(counted, present).items():
        off = min(seconds, own.get(day, 0.0))
        if off > 0:
            out[day] = -off
    return out


def uploadable(counted: dict, data: bytes, present: set[str]) -> bytes | None:
    """progress.json as it goes up under this device's new id: the same, with only the time beyond what's
    counted under the ids `present` in that Drive (every other field as it is); unchanged when none of them is
    there. None if it isn't a JSON object."""
    try:
        raw = json.loads(data)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    if not counted_log(counted, present):
        return data
    raw["log"] = counted_beyond(counted, normalize(raw)["log"], present)
    return dumps(raw)


def load_merged(folder: Path) -> tuple[dict, dict]:
    """(this device's own progress, the view with every other device's merged in)."""
    own = load(folder)
    rest = others(folder)
    return own, merged([own, *rest]) if rest else own


def save(p: dict, folder: Path, own_log: dict | None = None) -> None:
    """Writes this device's file atomically, with only its own study time when `own_log` is given."""
    mine = dict(p)
    if own_log is not None:
        mine["log"] = dict(own_log)
    tmp = folder / "progress.json.tmp"
    tmp.write_bytes(encode(mine))
    portable.replace(tmp, folder / "progress.json")
