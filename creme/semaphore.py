from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import math
import os
import sys
import subprocess
import re
import secrets
import signal
import socket
import stat
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional
from urllib.parse import unquote

from . import idle_workers
from .adapters import Adapter, get_adapter
from .adapters.session import valid_process_witness
from .profile import DEFAULT_RELATIVE_PROFILE, effective_policy, load as load_profile


SCHEMA_VERSION = 1
DEFAULT_LEASE_SECONDS = 1800
MAX_LEASE_SECONDS = 14400
MANUAL_LABEL = "manual-macos-session"
MANUAL_GRACE_SECONDS = 300
ADAPTIVE_LEASE_SECONDS = 600
NEUTRAL_STATE_RELATIVE = Path(".semaphore/state")
ADMISSION_NOTE_PREFIX = "@creme-admission:"
ADMISSION_CONTENTION = {"tolerant", "sensitive", "exclusive"}
# Launch-and-watch admission (decision launch-and-watch-admission-20260923).
# A unit is charged its best evidence of peak memory with no margin; the sum of
# admitted needs must fit what the host has available now, less this one fixed
# floor.  The owned-build watchdog, not a predicted margin, answers a unit
# that outgrows its evidence.
ADMISSION_FLOOR_GIB = 2.0
# Renewal only: a holder the wrapper does not watch drains below this
# aggregate free percentage, and yields to the oldest holder below the
# contention percentage.
ADMISSION_DRAIN_PERCENT = 20
ADMISSION_CONTENTION_PERCENT = 30
QUEUE_NAME = "queue.json"
QUEUE_SCHEMA_VERSION = 2
WAIT_POLL_SECONDS = 3.0
WAITER_STALE_SECONDS = 15.0
MAX_WAIT_SECONDS = MAX_LEASE_SECONDS
IDLE_HOLD_SECONDS = 120
# A Lean worker or server whose physical footprint reaches this is reported by
# `status` and in refusals, whether or not a hold covers it.  Warm narrow
# builds here peak at 2-3 GiB and idle workers hold about 3 GiB together; the
# 2026-09-19 language-server worker reached 25 GiB while RSS showed 3.9 GiB.
HEAVY_WORKER_GIB = 8.0
# At most one `worker_pressure` log row per window while heavy workers persist.
WORKER_PRESSURE_LOG_SECONDS = 300
WAITER_KEYS = {
    "id", "label", "pid", "uid", "contention",
    "memory_gib", "estimate_source", "enqueued_at", "heartbeat_at",
}
# Additive launch-and-watch waiter fields; an entry written before them lacks
# them and reads as a proven, unwatched need of `memory_gib`.
WAITER_OPTIONAL_KEYS = {"need_gib", "unproven", "watched"}
HOLD_KEYS = {
    "label", "pid", "uid", "note", "manual",
    "acquired_at", "renewed_at", "lease_seconds",
}


class SemaphoreError(Exception):
    pass


class MasterAuthorityRefused(SemaphoreError):
    """A direct holder could not enter a master-authorized transaction."""


def _now() -> float:
    return time.time()


def _iso(timestamp: Optional[float] = None) -> str:
    return datetime.fromtimestamp(timestamp or _now(), timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_creme_root(module_root: Optional[Path] = None) -> Path:
    """Return the shared checkout root, including from a linked worktree."""
    root = (module_root or Path(__file__).resolve().parents[1]).resolve()
    git_marker = root / ".git"
    if git_marker.is_dir() or not git_marker.is_file():
        return root
    try:
        marker = git_marker.read_text(encoding="utf-8").strip()
        prefix = "gitdir: "
        if not marker.startswith(prefix):
            raise ValueError("worktree .git file has an unexpected shape")
        git_dir = Path(marker[len(prefix):])
        if not git_dir.is_absolute():
            git_dir = git_marker.parent / git_dir
        common_reference = (git_dir.resolve() / "commondir").read_text(encoding="utf-8").strip()
        common_dir = Path(common_reference)
        if not common_dir.is_absolute():
            common_dir = git_dir / common_dir
        return common_dir.resolve().parent
    except (OSError, ValueError) as exc:
        raise SemaphoreError(f"cannot resolve canonical Creme root: {exc}")


def neutral_state_root() -> Path:
    return canonical_creme_root() / NEUTRAL_STATE_RELATIVE


def legacy_state_root() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home:
        return Path(state_home).expanduser() / "creme" / "host-semaphore"
    return Path.home() / ".local" / "state" / "creme" / "host-semaphore"


def _has_runtime_state(root: Path) -> bool:
    return any((root / name).exists() for name in ("state.json", "mutex", "log.jsonl"))


def _select_state_root(neutral: Path, legacy: Path) -> Path:
    if (neutral / "state.json").exists():
        return neutral
    if _has_runtime_state(legacy):
        return legacy
    return neutral


def state_root() -> Path:
    override = os.environ.get("CREME_SEMAPHORE_DIR")
    if override:
        return Path(override).expanduser()
    return _select_state_root(neutral_state_root(), legacy_state_root())


def _empty_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "hard": None, "soft": []}


def _validate(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or set(state) != {"schema_version", "hard", "soft"}:
        raise SemaphoreError("state has an unexpected shape")
    if state.get("schema_version") != SCHEMA_VERSION:
        raise SemaphoreError("state schema is unsupported")
    if state["hard"] is not None and not isinstance(state["hard"], dict):
        raise SemaphoreError("hard hold is malformed")
    if not isinstance(state["soft"], list) or not all(isinstance(item, dict) for item in state["soft"]):
        raise SemaphoreError("soft holds are malformed")
    holds = ([state["hard"]] if state["hard"] else []) + state["soft"]
    for hold in holds:
        if set(hold) != HOLD_KEYS:
            raise SemaphoreError("hold has an unexpected shape")
        if not isinstance(hold["label"], str) or not hold["label"]:
            raise SemaphoreError("hold label must be a non-empty string")
        if not isinstance(hold["note"], str):
            raise SemaphoreError("hold note must be a string")
        if not isinstance(hold["manual"], bool):
            raise SemaphoreError("hold manual flag must be boolean")
        if not isinstance(hold["pid"], int) or isinstance(hold["pid"], bool) or hold["pid"] < 1:
            raise SemaphoreError("hold pid must be a positive integer")
        if not isinstance(hold["uid"], int) or isinstance(hold["uid"], bool) or hold["uid"] < 0:
            raise SemaphoreError("hold uid must be a non-negative integer")
        for key in ("acquired_at", "renewed_at"):
            value = hold[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise SemaphoreError(f"hold {key} must be a positive finite number")
        lease = hold["lease_seconds"]
        if isinstance(lease, bool) or not isinstance(lease, int) or not 1 <= lease <= MAX_LEASE_SECONDS:
            raise SemaphoreError("hold lease_seconds is outside the supported range")
        if hold["renewed_at"] < hold["acquired_at"]:
            raise SemaphoreError("hold renewed_at predates acquired_at")
        if hold["manual"] != (hold["label"] == MANUAL_LABEL):
            raise SemaphoreError("manual hold flag and reserved label disagree")
    if state["hard"] and state["hard"]["manual"]:
        raise SemaphoreError("manual hold cannot be hard")
    labels = [hold["label"] for hold in holds]
    if len(labels) != len(set(labels)):
        raise SemaphoreError("hold labels must be unique non-empty strings")
    return state


@contextmanager
def _locked_root(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        root.chmod(0o700)
    except OSError as exc:
        raise SemaphoreError(f"cannot secure semaphore directory: {exc}")
    mutex = root / "mutex"
    with mutex.open("a+", encoding="utf-8") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty_state()
    try:
        return _validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, SemaphoreError) as exc:
        raise SemaphoreError(f"refusing to replace corrupt semaphore state: {exc}")


@contextmanager
def locked_state() -> Iterator[tuple[Path, dict[str, Any]]]:
    root = state_root()
    override = os.environ.get("CREME_SEMAPHORE_DIR")
    legacy = legacy_state_root()
    if not override and root == legacy:
        # A migration may activate neutral state while this invocation waits on
        # the legacy mutex. Re-check under that mutex instead of writing a stale
        # post-migration update back into the retained legacy copy.
        with _locked_root(root):
            refreshed = state_root()
            if refreshed == root:
                path = root / "state.json"
                yield path, _load_state(path)
                return
        root = refreshed
    with _locked_root(root):
        path = root / "state.json"
        yield path, _load_state(path)


def _save(path: Path, state: dict[str, Any]) -> None:
    _validate(state)
    _write_json(path, state)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically replace ``path`` with ``data`` as private, pretty JSON."""
    fd, temporary = tempfile.mkstemp(prefix=path.stem + "-", suffix=".json", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _log_to(root: Path, action: str, label: str, verdict: str, detail: str) -> None:
    record = {
        "time": _iso(), "action": action, "label": label,
        "verdict": verdict, "detail": detail,
    }
    path = root / "log.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")


def _log(action: str, label: str, verdict: str, detail: str) -> None:
    _log_to(state_root(), action, label, verdict, detail)


def log_path() -> Path:
    return state_root() / "log.jsonl"


def _valid_log_row(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(key), str) for key in ("time", "action", "label", "verdict", "detail"))
        and (
            row["verdict"] in {"OK", "REFUSED", "RETRACTED"}
            or (row["action"] == "hold-heartbeat" and row["verdict"] == "STOPPED")
        )
    )


def read_log(
    since: datetime,
    until: Optional[datetime] = None,
) -> tuple[list[dict[str, Any]], int, str]:
    """Return coordination rows in the window, corrupt-line count, and a status.

    The audit log is append-only host state written by every client.  A
    malformed line is skipped and counted rather than raised: a roll-up that
    dies on one bad line cannot be used to compare a return watch against a
    baseline.
    """
    path = log_path()
    if not path.exists():
        return [], 0, "MISSING"
    rows: list[dict[str, Any]] = []
    corrupt = 0
    try:
        with path.open(encoding="utf-8") as source:
            for line in source:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if not _valid_log_row(row):
                        raise ValueError("unsupported row")
                    when = datetime.fromisoformat(row["time"].replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        raise ValueError("naive timestamp")
                except (json.JSONDecodeError, TypeError, ValueError):
                    corrupt += 1
                    continue
                if when >= since and (until is None or when <= until):
                    rows.append({**row, "when": when})
    except OSError as exc:
        return [], corrupt, f"UNREADABLE: {exc}"
    rows.sort(key=lambda row: row["when"])
    return rows, corrupt, "OK"


def migrate_legacy_state(
    neutral_root: Optional[Path] = None,
    legacy_root: Optional[Path] = None,
) -> tuple[bool, str]:
    """Copy the legacy state into Creme without removing the legacy files."""
    if os.environ.get("CREME_SEMAPHORE_DIR") and neutral_root is None and legacy_root is None:
        return False, "state migration is unavailable while CREME_SEMAPHORE_DIR is set"
    neutral = (neutral_root or neutral_state_root()).expanduser().resolve()
    legacy = (legacy_root or legacy_state_root()).expanduser().resolve()
    if neutral == legacy:
        return False, "neutral and legacy state paths are identical"

    neutral_path = neutral / "state.json"
    if neutral_path.exists():
        with _locked_root(neutral):
            _load_state(neutral_path)
        return True, f"neutral state already active at {neutral}; legacy state retained at {legacy}"

    with _locked_root(legacy):
        with _locked_root(neutral):
            if neutral_path.exists():
                _load_state(neutral_path)
                return True, f"neutral state already active at {neutral}; legacy state retained at {legacy}"
            legacy_state = _load_state(legacy / "state.json")
            _save(neutral_path, legacy_state)

    detail = f"neutral state activated at {neutral}; legacy state retained at {legacy}"
    try:
        _log_to(neutral, "migrate-state", "host-semaphore", "OK", detail)
    except OSError:
        detail += "; audit log write failed"
    return True, detail


def queue_path(root: Optional[Path] = None) -> Path:
    return (root or state_root()) / QUEUE_NAME


def _empty_queue() -> dict[str, Any]:
    return {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "waiters": [],
        "activity": {},
        "workers": {},
    }


def _valid_waiter(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    keys = set(entry) - WAITER_OPTIONAL_KEYS
    if keys != WAITER_KEYS and keys != WAITER_KEYS - {"estimate_source"}:
        return False
    need = entry.get("need_gib")
    if need is not None and (
        isinstance(need, bool) or not isinstance(need, (int, float))
        or not math.isfinite(need) or need <= 0
    ):
        return False
    for flag in ("unproven", "watched"):
        if flag in entry and not isinstance(entry[flag], bool):
            return False
    if "estimate_source" in entry:
        source = entry["estimate_source"]
        if source is not None and not isinstance(source, str):
            return False
    if not isinstance(entry["id"], str) or not entry["id"]:
        return False
    if not isinstance(entry["label"], str) or not entry["label"]:
        return False
    if entry["contention"] not in ADMISSION_CONTENTION:
        return False
    for key in ("pid", "uid", "memory_gib"):
        value = entry[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
    for key in ("enqueued_at", "heartbeat_at"):
        value = entry[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if not math.isfinite(value) or value <= 0:
            return False
    return entry["memory_gib"] >= 1 and entry["pid"] >= 1


def _load_queue(root: Path) -> tuple[dict[str, Any], list[str]]:
    """Read the waiting queue beside the holds, reporting what it had to drop.

    The queue is scheduling state, never a safety verdict: an unreadable or
    partly invalid queue degrades waiting to independent polling instead of
    blocking work or rewriting the hold state that governs safety.  Nothing is
    discarded silently — a wholly unreadable file is preserved under a
    ``.corrupt`` name and the drop is reported.
    """
    path = queue_path(root)
    notes: list[str] = []
    if not path.exists():
        return _empty_queue(), notes
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        preserved = path.with_suffix(f".corrupt.{int(_now())}.json")
        try:
            os.replace(path, preserved)
            notes.append(f"unreadable queue preserved at {preserved.name}: {exc}")
        except OSError:
            notes.append(f"queue is unreadable and could not be preserved: {exc}")
        return _empty_queue(), notes
    if not isinstance(raw, dict) or raw.get("schema_version") not in (1, QUEUE_SCHEMA_VERSION):
        notes.append("queue schema is unsupported; waiting proceeds without arrival order")
        return _empty_queue(), notes
    waiters = raw.get("waiters")
    kept = []
    if isinstance(waiters, list):
        for entry in waiters:
            if not _valid_waiter(entry):
                continue
            if "estimate_source" not in entry:
                # Schema-1 entries predate the charge tier; they stay valid
                # and uniform, gaining the missing key on load.
                entry = {**entry, "estimate_source": None}
            kept.append(entry)
    dropped = (len(waiters) - len(kept)) if isinstance(waiters, list) else 0
    if dropped:
        notes.append(f"{dropped} malformed queue entr(y/ies) ignored")
    activity = raw.get("activity")
    if not isinstance(activity, dict):
        activity = {}
    clean_activity = {
        str(key): float(value)
        for key, value in activity.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    }
    workers = raw.get("workers")
    clean_workers = {
        str(key): value
        for key, value in (workers or {}).items()
        if isinstance(workers, dict) and idle_workers._valid_observation(value)
    }
    return {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "waiters": kept,
        "activity": clean_activity,
        "workers": clean_workers,
    }, notes


def _save_queue(root: Path, queue: dict[str, Any]) -> None:
    path = queue_path(root)
    fd, temporary = tempfile.mkstemp(prefix="queue-", suffix=".json", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(queue, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _pid_alive(pid: int) -> bool:
    """Report liveness without claiming a foreign or unreadable pid is gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _prune_waiters(
    waiters: list[dict[str, Any]], now: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    live = []
    dropped = []
    for entry in waiters:
        if (
            _pid_alive(int(entry["pid"]))
            and now - float(entry["heartbeat_at"]) <= WAITER_STALE_SECONDS
        ):
            live.append(entry)
        else:
            dropped.append(entry)
    return live, dropped


def _log_dropped_waiters(root: Path, dropped: list[dict[str, Any]], now: float) -> None:
    """One `wait-dropped` row per pruned waiter, so no enqueue is left open.

    Dropping is a decision about a queued request; without a row its enqueue
    would be indistinguishable in the roll-up from a wait that is still live.
    """
    for entry in dropped:
        waited = round(now - float(entry["enqueued_at"]), 1)
        try:
            _log_to(
                root, "wait-dropped", str(entry["label"]), "REFUSED",
                f"WAIT_DROPPED: the waiting process is gone or stopped heartbeating "
                f"(waited={waited}s); waiter={str(entry['id'])[:8]}; "
                f"memory={int(entry['memory_gib'])}GiB; contention={entry['contention']}",
            )
        except OSError:
            continue


def _ordered_waiters(waiters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(waiters, key=lambda entry: (float(entry["enqueued_at"]), str(entry["id"])))


def _encode_admission_note(
    note: str,
    memory_gib: int,
    contention: str,
    charged_gib: Optional[float] = None,
    *,
    unproven: bool = False,
    watched: bool = False,
) -> str:
    payload: dict[str, Any] = {"contention": contention, "memory_gib": memory_gib}
    if charged_gib is not None:
        # `charged_gib` is the unit's need: its best peak evidence, no margin.
        payload["charged_gib"] = charged_gib
    if unproven:
        payload["unproven"] = True
    if watched:
        payload["watched"] = True
    metadata = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"{ADMISSION_NOTE_PREFIX}{metadata} {note}"


def _admission_payload(note: str) -> Optional[dict[str, Any]]:
    if not note.startswith(ADMISSION_NOTE_PREFIX):
        return None
    encoded, separator, _user_note = note[len(ADMISSION_NOTE_PREFIX):].partition(" ")
    if not separator:
        return None
    try:
        metadata = json.loads(encoded)
    except json.JSONDecodeError:
        return None
    return metadata if isinstance(metadata, dict) else None


def _decode_admission_metadata(
    note: str,
    default_memory_gib: int,
) -> tuple[str, int, str, Optional[float]]:
    """Read additive admission metadata while preserving schema-v1 state.

    Encoding the reservation in the existing free-form note avoids an in-place
    state-schema cutover.  A hold written before launch-and-watch carries a
    margin-inflated `charged_gib`; it is read as that unit's need unchanged,
    which only over-counts it.
    """
    metadata = _admission_payload(note)
    if metadata is None:
        return note, default_memory_gib, "legacy", None
    user_note = note[len(ADMISSION_NOTE_PREFIX):].partition(" ")[2]
    memory_gib = metadata.get("memory_gib")
    contention = metadata.get("contention")
    charged_gib = metadata.get("charged_gib")
    if (
        not isinstance(memory_gib, int)
        or isinstance(memory_gib, bool)
        or memory_gib < 1
    ):
        return note, default_memory_gib, "legacy", None
    decoded_contention = str(contention) if contention in ADMISSION_CONTENTION else "legacy"
    valid_charge = (
        not isinstance(charged_gib, bool)
        and isinstance(charged_gib, (int, float))
        and math.isfinite(float(charged_gib))
        # A need is never more than a whole GiB below the estimate it was
        # rounded up into; a smaller charge is malformed.
        and float(charged_gib) > memory_gib - 1
    )
    # Malformed metadata must not erase the valid encoded estimate: the need
    # falls back to that estimate below.
    return user_note, memory_gib, decoded_contention, (
        float(charged_gib) if valid_charge else None
    )


def _decode_admission_note(
    note: str,
    default_memory_gib: int,
) -> tuple[str, int, str]:
    user_note, memory_gib, contention, _charged_gib = _decode_admission_metadata(
        note, default_memory_gib,
    )
    return user_note, memory_gib, contention


def hold_flags(hold: dict[str, Any]) -> dict[str, bool]:
    """Whether a hold's evidence is unproven and whether a wrapper watches it.

    A hold written before these flags existed reads as proven and unwatched:
    the old code serialized unmeasured work under a hard hold, and no
    watchdog can retract it.
    """
    metadata = _admission_payload(str(hold.get("note") or "")) or {}
    return {
        "unproven": metadata.get("unproven") is True,
        "watched": metadata.get("watched") is True,
    }


def _runtime_admission_policy(adapter: Adapter) -> dict[str, Any]:
    checked = load_profile(
        canonical_creme_root() / DEFAULT_RELATIVE_PROFILE,
        adapter,
    )
    if checked.status in {"VALID", "LIMITED"} and checked.profile:
        values = effective_policy(checked.profile, adapter)
        facts = checked.profile.get("facts", {})
    else:
        # A missing, invalid, or stale profile must not silently recover the
        # more permissive OS-derived worker count.
        values = {"task_memory_gib": 2, "heavy_workers": 1, "light_workers": 1}
        facts_result = adapter.static_facts()
        facts = facts_result.data if facts_result.status == "OK" and facts_result.data else {}
    physical_bytes = facts.get("physical_memory_bytes")
    physical_gib = (
        float(physical_bytes) / (1024 ** 3)
        if isinstance(physical_bytes, int) and not isinstance(physical_bytes, bool)
        else None
    )
    return {
        **values,
        "physical_memory_gib": physical_gib,
        "profile_status": checked.status,
    }


def _headroom_values(
    sample: Any,
    configured_total_gib: Optional[float],
) -> tuple[Optional[int], Optional[float], Optional[float]]:
    if sample.status != "OK" or not sample.data:
        return None, None, configured_total_gib
    free = sample.data.get("memory_free_percent")
    if isinstance(free, bool) or not isinstance(free, (int, float)) or not 0 <= free <= 100:
        return None, None, configured_total_gib
    total_bytes = sample.data.get("physical_memory_bytes")
    total_gib = configured_total_gib
    if isinstance(total_bytes, int) and not isinstance(total_bytes, bool) and total_bytes > 0:
        total_gib = total_bytes / (1024 ** 3)
    available_bytes = sample.data.get("memory_available_bytes")
    if isinstance(available_bytes, int) and not isinstance(available_bytes, bool) and available_bytes >= 0:
        available_gib = available_bytes / (1024 ** 3)
    elif total_gib is not None:
        available_gib = total_gib * float(free) / 100
    else:
        available_gib = None
    return int(free), available_gib, total_gib


def _pressure_cause(sample: Any) -> Optional[str]:
    """Swap/compressor exhaustion the adapter measured, which the free percentage hides.

    It is treated exactly like free memory below the drain floor: no new heavy
    start, and `DRAIN_HEAVY` on renewal.  An adapter that cannot measure it
    reports nothing, which leaves every earlier verdict unchanged.
    """
    if sample is None or sample.status != "OK" or not isinstance(sample.data, dict):
        return None
    cause = sample.data.get("memory_pressure_cause")
    return cause if isinstance(cause, str) and cause else None


def _drain_text(free_percent: Optional[int], cause: str) -> str:
    shown = f"{free_percent}% free by the aggregate probe" if free_percent is not None else "aggregate free unknown"
    return (
        f"swap/compressor pressure: {cause} ({shown}, which counts compressed and "
        f"swapped pages as free) — treated as below the {ADMISSION_DRAIN_PERCENT}% drain floor"
    )


def _hold_need(hold: dict[str, Any], default_memory_gib: int) -> float:
    """The memory an admitted hold may still claim: its recorded need."""
    _, memory_gib, _, charged_gib = _decode_admission_metadata(
        hold["note"], default_memory_gib,
    )
    return charged_gib if charged_gib is not None else float(memory_gib)


def _admitted_need_gib(holds: Iterable[dict[str, Any]], default_memory_gib: int) -> float:
    return round(sum(
        _hold_need(item, default_memory_gib) for item in holds if not item.get("manual")
    ), 2)


def fit_arithmetic(
    sample: Any,
    policy: dict[str, Any],
    need_gib: float,
    admitted_gib: float = 0.0,
) -> dict[str, Any]:
    """The numbers behind the fit test, deciding nothing.

    `_admission_decision` stays the only producer of a verdict.  A unit fits
    when its need plus the needs already admitted is at most what is
    available now less the floor.
    """
    configured_total = policy.get("physical_memory_gib")
    if isinstance(configured_total, bool) or not isinstance(configured_total, (int, float)):
        configured_total = None
    free_percent, available_gib, _total_gib = _headroom_values(sample, configured_total)
    needed_gib = round(float(need_gib) + float(admitted_gib) + ADMISSION_FLOOR_GIB, 2)
    return {
        "need_gib": round(float(need_gib), 2),
        "admitted_gib": round(float(admitted_gib), 2),
        "floor_gib": ADMISSION_FLOOR_GIB,
        "needed_gib": needed_gib,
        "available_gib": round(available_gib, 2) if available_gib is not None else None,
        "free_percent": free_percent,
        "largest_fitting_need_gib": (
            round(max(0.0, available_gib - ADMISSION_FLOOR_GIB - float(admitted_gib)), 2)
            if available_gib is not None else None
        ),
        "fits": None if available_gib is None else available_gib >= needed_gib,
    }


def fit_line(fit: dict[str, Any]) -> str:
    if fit["available_gib"] is None:
        return (
            f"fit: need {fit['need_gib']} GiB; memory headroom is unavailable, so heavy "
            "work serializes under a hard hold"
        )
    return (
        f"fit: need {fit['need_gib']} GiB + admitted {fit['admitted_gib']} GiB + floor "
        f"{fit['floor_gib']} GiB = {fit['needed_gib']} GiB; {fit['available_gib']} GiB "
        f"available now ({fit['free_percent']}% free) -> "
        + ("fits now" if fit["fits"] else "does not fit now")
    )


class Decision(NamedTuple):
    """One admission verdict plus whether waiting could still change it."""

    admitted: bool
    kind: Optional[str]
    verdict: str
    detail: str
    waitable: bool


def _refuse(verdict: str, detail: str, *, waitable: bool) -> Decision:
    return Decision(False, None, verdict, detail, waitable)


def _admission_decision(
    state: dict[str, Any],
    requested_kind: str,
    label: str,
    memory_gib: int,
    contention: str,
    adapter: Adapter,
    policy: dict[str, Any],
    sample: Any = None,
    idle_report: Optional[dict[str, Any]] = None,
    need_gib: Optional[float] = None,
    unproven: bool = False,
) -> Decision:
    """Refuse only the obviously infeasible; the watchdog handles the rest.

    ``need_gib`` is the unit's best peak evidence with no margin (the whole
    ``memory_gib`` when absent).  It fits when it plus every admitted need is
    at most available memory less `ADMISSION_FLOOR_GIB`, and it can never fit
    when it alone exceeds physical memory less that floor.  At most one
    unproven unit (a conservative default rather than evidence) runs at once.
    """
    hard = state["hard"]
    matching_soft = [item for item in state["soft"] if item["label"] == label]
    other_soft = [item for item in state["soft"] if item["label"] != label]
    if hard and hard["label"] != label:
        detail = f"hard hold {hard['label']} blocks acquisition; run light work until it releases"
        return _refuse("DEFER_HEAVY", detail, waitable=True)
    if hard and hard["label"] == label:
        return _refuse(
            "ALREADY_HELD", "label already owns the hard hold; use renew", waitable=False
        )
    if matching_soft and requested_kind != "hard":
        return _refuse(
            "ALREADY_HELD", "label already owns a soft hold; use renew", waitable=False
        )
    if any(item.get("manual") for item in other_soft):
        # A human decides when a manual session hold ends.  Waiting on it would
        # turn an immediate, actionable refusal into a silent stall.
        return _refuse(
            "LIGHT_ONLY",
            "a manual human-session hold is active; run light work until it is released",
            waitable=False,
        )
    if requested_kind == "hard" and other_soft:
        labels = ", ".join(item["label"] for item in other_soft)
        return _refuse(
            "DEFER_FOR_HARD", f"soft holds block hard acquisition: {labels}", waitable=True
        )

    default_gib = int(policy["task_memory_gib"])
    prior_memory = None
    if requested_kind == "hard" and matching_soft:
        _, prior_memory, _, _ = _decode_admission_metadata(matching_soft[0]["note"], default_gib)
    converting = (
        requested_kind == "hard"
        and bool(matching_soft)
        and prior_memory == memory_gib
    )
    need = float(need_gib) if need_gib is not None else float(memory_gib)
    if converting:
        need = _hold_need(matching_soft[0], default_gib)
    # A queue pass evaluates every waiter against one sample so arrival order
    # is decided from a single view of the host, not a drifting one.
    if sample is None:
        sample = adapter.memory_headroom()
    configured_total = policy.get("physical_memory_gib")
    if isinstance(configured_total, bool) or not isinstance(configured_total, (int, float)):
        configured_total = None
    free_percent, available_gib, total_gib = _headroom_values(sample, configured_total)
    requires_hard = requested_kind == "hard" or contention != "tolerant"
    reasons = []

    pressure_cause = _pressure_cause(sample)
    if not converting and pressure_cause is not None:
        return _refuse(
            "LIGHT_ONLY",
            f"{_drain_text(free_percent, pressure_cause)}; do not start heavy work; "
            "checkpoint or wind down heavy sessions and run light work"
            + _heavy_worker_note(idle_report),
            waitable=False,
        )

    if not converting and free_percent is None:
        requires_hard = True
        reasons.append(f"memory headroom unavailable ({sample.detail}); limited mode serializes heavy work")

    if not converting and total_gib is not None and need > total_gib - ADMISSION_FLOOR_GIB:
        largest = max(0.0, total_gib - ADMISSION_FLOOR_GIB)
        return _refuse(
            "NEVER_FITS",
            f"need {need:.1f} GiB exceeds the {total_gib:.0f} GiB host less the "
            f"{ADMISSION_FLOOR_GIB:.0f} GiB floor; largest fitting need is {largest:.1f} GiB; "
            "split or reduce the task",
            waitable=False,
        )

    live_others = [item for item in other_soft if not item.get("manual")]
    admitted_gib = _admitted_need_gib(live_others, default_gib)
    if (
        not converting
        and available_gib is not None
        and need + admitted_gib > available_gib - ADMISSION_FLOOR_GIB
    ):
        decision = "DEFER_FOR_HARD" if other_soft else "LIGHT_ONLY"
        action = (
            "wait for current heavy holds to wind down"
            if other_soft
            else "wait for memory to recover and run light work"
        )
        return _refuse(
            decision,
            f"{available_gib:.1f} GiB is available but need {need:.1f} GiB + admitted "
            f"{admitted_gib:.1f} GiB + floor {ADMISSION_FLOOR_GIB:.0f} GiB does not fit; {action}"
            + _reclaimable_note(idle_report)
            + _heavy_worker_note(idle_report),
            waitable=True,
        )

    if not converting and unproven:
        now = _now()
        running = [
            item["label"] for item in live_others
            if hold_flags(item)["unproven"] and not _stranded(item, now)
        ]
        if running:
            return _refuse(
                "DEFER_UNPROVEN",
                f"unproven unit {', '.join(running)} is already running and at most one "
                "unit without peak evidence runs at a time; wait for it to finish",
                waitable=True,
            )

    active_workers = len(live_others)
    if active_workers >= int(policy["heavy_workers"]):
        requires_hard = True
        reasons.append(
            f"{active_workers} soft heavy worker(s) already meet the configured limit "
            f"of {policy['heavy_workers']}"
        )

    if contention != "tolerant":
        reasons.append(f"contention={contention} requires host exclusivity")

    if requested_kind == "soft" and requires_hard:
        decision = "DEFER_FOR_HARD" if other_soft else "USE_HARD"
        action = (
            "run light work until the other holds release, then acquire hard"
            if other_soft
            else "use hard acquisition for this task"
        )
        return _refuse(decision, "; ".join(reasons + [action]), waitable=True)

    selected_kind = "hard" if requires_hard else "soft"
    if selected_kind == "hard" and other_soft:
        labels = ", ".join(item["label"] for item in other_soft)
        return _refuse(
            "DEFER_FOR_HARD",
            "; ".join(reasons + [f"soft holds still active: {labels}; run light work first"]),
            waitable=True,
        )

    headroom = (
        f"headroom={free_percent}%" if free_percent is not None else "headroom=unavailable"
    )
    rationale = "; ".join(reasons) if reasons else "need plus admitted needs fits above the floor"
    return Decision(
        True,
        selected_kind,
        f"ADMITTED_{selected_kind.upper()}",
        f"{headroom}; need={need:.1f} GiB{' (unproven)' if unproven else ''}; "
        f"admitted={admitted_gib:.1f} GiB; {rationale}",
        True,
    )


def _reclaimable_note(report: Optional[dict[str, Any]]) -> str:
    """Name reclaimable language-server memory instead of refusing blind."""
    idle = (report or {}).get("idle_workers") or []
    if not idle:
        return ""
    owners = ", ".join((report or {}).get("owners") or []) or "unattributed"
    return (
        f"; {(report or {}).get('idle_rss_gib')} GiB sits in {len(idle)} idle "
        f"lean --worker process(es) owned by {owners} — that owner can free it with "
        "`python3 -m creme reclaim --idle-workers MIN --goal GOAL`"
    )


def _hold(
    label: str,
    note: str,
    lease: int,
    manual: bool = False,
    *,
    memory_gib: Optional[int] = None,
    contention: str = "tolerant",
    charged_gib: Optional[float] = None,
    unproven: bool = False,
    watched: bool = False,
) -> dict[str, Any]:
    now = _now()
    return {
        "label": label,
        "pid": os.getpid(),
        "uid": os.getuid(),
        "note": (
            note
            if manual or memory_gib is None
            else _encode_admission_note(
                note, memory_gib, contention, charged_gib,
                unproven=unproven, watched=watched,
            )
        ),
        "manual": manual,
        "acquired_at": now,
        "renewed_at": now,
        "lease_seconds": lease,
    }


def _expired(hold: dict[str, Any], now: Optional[float] = None) -> bool:
    return (now or _now()) > float(hold["renewed_at"]) + int(hold["lease_seconds"])


# An elan toolchain binary by path: the one form a `lake`/`lean` command can
# take when a space in the path splits its first token.
_TOOLCHAIN_BINARY = re.compile(r"/\.elan/toolchains/[^/\s]+/bin/(lean|lake)(?=\s|$)")


def _is_elaborating(command: str) -> bool:
    """Is this process a `lake` or `lean` executable?

    The executable decides — its basename, or an elan toolchain path.  The
    substring `lean` decides nothing: Apple's `CleanupPreparePathService`
    contains it, and one such daemon left every hold on the host unattributed
    for a whole observation window.
    """
    first = command.split(None, 1)[0] if command.strip() else ""
    if os.path.basename(first) in {"lake", "lean"}:
        return True
    return _TOOLCHAIN_BINARY.search(command) is not None


class HostView(NamedTuple):
    """One process and working-directory sample shared by a refresh pass.

    Attribution has to run for every hold on every ``status`` and ``renew``,
    so the expensive parts — the process table and one ``lsof``/procfs sample
    bounded to the host's ``lake``/``lean`` pids — are taken once and reused.
    """

    table: Optional[dict[int, tuple[int, str]]]
    elaborating: tuple[int, ...]
    cwds: Optional[dict[int, str]]
    unattributed: tuple[int, ...]


def _host_view(adapter: Adapter) -> HostView:
    result = adapter.process_snapshot()
    if result.status != "OK" or not isinstance(result.data, dict):
        return HostView(None, (), None, ())
    rows = result.data.get("processes")
    if not isinstance(rows, list):
        return HostView(None, (), None, ())
    table: dict[int, tuple[int, str]] = {}
    for row in rows:
        try:
            table[int(row["pid"])] = (int(row["ppid"]), str(row["command"]))
        except (KeyError, TypeError, ValueError):
            continue
    elaborating = tuple(
        sorted(pid for pid, (_, command) in table.items() if _is_elaborating(command))
    )
    if not elaborating:
        return HostView(table, (), {}, ())
    sample = adapter.process_working_directories(list(elaborating))
    if sample.status != "OK" or not isinstance(sample.data, dict):
        return HostView(table, elaborating, None, elaborating)
    raw = sample.data.get("working_directories")
    cwds: dict[int, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            try:
                cwds[int(key)] = str(value)
            except (TypeError, ValueError):
                continue
    unattributed = tuple(pid for pid in elaborating if pid not in cwds)
    return HostView(table, elaborating, cwds, unattributed)


def _descendants(table: dict[int, tuple[int, str]], pid: int) -> set[int]:
    found = {pid}
    changed = True
    while changed:
        changed = False
        for child, (parent, _) in table.items():
            if parent in found and child not in found:
                found.add(child)
                changed = True
    found.discard(pid)
    return found


def _path_under(candidate: str, roots: tuple[Path, ...]) -> bool:
    current = Path(os.path.normpath(candidate))
    for root in roots:
        try:
            current.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _hold_is_working(
    hold: dict[str, Any],
    adapter: Adapter,
    scope_roots: Optional[tuple[Path, ...]] = (),
    view: Optional[HostView] = None,
) -> Optional[bool]:
    """Is this holder's gate elaborating right now, whoever started it?

    A hold taken by one shell call is not the parent of the gate launched by
    the next, so descent from the acquiring pid answers only the easy case.
    The truthful test adds the one the reclaim path already trusts: a
    ``lake``/``lean`` process whose working directory lies inside the goal's
    own worktrees is that goal's work.  ``None`` means attribution could not
    be completed, and an uninspectable holder is never reported idle.
    """
    sampled = view if view is not None else _host_view(adapter)
    if sampled.table is None:
        return None
    roots = [str(root) for root in (scope_roots or ())]
    for pid in _descendants(sampled.table, int(hold["pid"])):
        command = sampled.table[pid][1]
        if _is_elaborating(command) or any(root in command for root in roots):
            return True
    if not sampled.elaborating:
        return False
    if scope_roots is None:
        # The goal's boundary itself is unreadable, so a Lean process on this
        # host can be neither claimed nor excluded.
        return None
    if sampled.cwds is None or sampled.unattributed:
        return None
    if scope_roots:
        for pid in sampled.elaborating:
            if _path_under(sampled.cwds[pid], scope_roots):
                return True
    return False


def _goal_scope_roots(label: str, adapter: Adapter) -> Optional[tuple[Path, ...]]:
    """The goal's worktrees, ``()`` when it has none, ``None`` when unreadable."""
    from .task_wind_down import (
        NoGoalWorktreeError,
        WorktreeScopeError,
        _goal_worktree_roots,
    )

    try:
        return _goal_worktree_roots(label, adapter)
    except NoGoalWorktreeError:
        return ()
    except (OSError, WorktreeScopeError):
        return None


def _refresh_signals(
    root: Path,
    state: dict[str, Any],
    adapter: Adapter,
    now: float,
) -> dict[str, Any]:
    """Update idleness observations for holds and workers, and derive signals."""
    queue, _notes = _load_queue(root)
    activity = dict(queue.get("activity") or {})
    holds = ([state["hard"]] if state["hard"] else []) + state["soft"]
    labels = {hold["label"] for hold in holds}
    hold_signals: dict[str, dict[str, Any]] = {}
    view = _host_view(adapter) if any(not hold.get("manual") for hold in holds) else None
    for hold in holds:
        label = hold["label"]
        scope: Optional[tuple[Path, ...]] = ()
        if hold.get("manual"):
            working: Optional[bool] = None
        else:
            scope = _goal_scope_roots(label, adapter)
            working = _hold_is_working(hold, adapter, scope, view)
        alive = _pid_alive(int(hold["pid"]))
        if working:
            activity.pop(label, None)
        elif working is False:
            activity.setdefault(label, now)
        idle_since = activity.get(label)
        _note, _gib, hold_class = _decode_admission_note(str(hold.get("note", "")), 0)
        # A timing gate or a t8n/Python lane runs under `exclusive` with no
        # `lake`/`lean` process at all, so "no Lean work" is not idleness for
        # that class.  The observation is still made and still printed; it
        # is not turned into an IDLE_HOLD verdict.  STRANDED is unaffected:
        # a gone process and a lapsed lease is stranded whatever the lane.
        exempt = "exclusive" if hold_class == "exclusive" else None
        hold_signals[label] = {
            "pid_alive": alive,
            "working": working,
            "manual": bool(hold.get("manual")),
            "contention": hold_class,
            "idle_exempt": exempt,
            "scope_roots": None if scope is None else [str(root) for root in scope],
            "unattributed_pids": list((view.unattributed if view else ()) or ()),
            "idle_seconds": (now - float(idle_since)) if idle_since is not None else None,
            # Idleness is only ever claimed from a pass that could attribute
            # the host's Lean work; an uninspectable pass suspends the signal
            # without discarding the streak it had already measured.
            "idle_hold": (
                working is False
                and exempt is None
                and idle_since is not None
                and now - float(idle_since) > IDLE_HOLD_SECONDS
            ),
            # A hold acquired from the command line normally outlives the
            # process that took it, so a gone pid is not by itself a fault.
            # Stranded means gone pid, no Lean work in the owned tree, and a
            # lease nobody is renewing: nothing will ever release it.
            "stranded": alive is False and working is False and _expired(hold, now),
        }
    queue["activity"] = {
        label: value for label, value in activity.items() if label in labels
    }
    _audit_attribution(root, hold_signals, view)

    sample = adapter.lean_workers()
    if sample.status == "OK" and isinstance(sample.data, dict):
        workers = [
            worker for worker in (sample.data.get("workers") or [])
            if isinstance(worker, dict)
        ]
        previous = queue.get("workers")
        observations, derived = idle_workers.update_observations(
            workers, previous if isinstance(previous, dict) else {}, now
        )
        queue["workers"] = observations
        hold_pids = {int(hold["pid"]): hold["label"] for hold in holds}
        client_pattern = getattr(adapter, "client_pattern", _NEVER_MATCHES)
        worker_cwds = _worker_working_directories(adapter, workers, view)
        worker_report = {
            "status": "OK",
            "workers": [
                {
                    "pid": int(worker["pid"]),
                    "rss_gib": round(int(worker["rss_kib"]) / (1024 ** 2), 2),
                    "idle_seconds": (derived.get(int(worker["pid"])) or {}).get("idle_seconds"),
                    "cpu_percent": (derived.get(int(worker["pid"])) or {}).get("cpu_percent"),
                    "owner": idle_workers.owner_label(
                        worker, hold_pids, client_pattern, worker_cwds.get(int(worker["pid"]))
                    ),
                    "cwd": worker_cwds.get(int(worker["pid"])),
                }
                for worker in workers
            ],
            "detail": sample.detail,
        }
    else:
        queue.setdefault("workers", {})
        worker_report = {"status": sample.status, "workers": [], "detail": sample.detail}

    idle = [
        worker for worker in worker_report["workers"]
        if worker["idle_seconds"] is not None
    ]
    worker_report["idle_workers"] = idle
    worker_report["idle_rss_gib"] = round(sum(worker["rss_gib"] for worker in idle), 2)
    worker_report["owners"] = sorted({worker["owner"] for worker in idle})
    worker_report["heavy"] = (
        _heavy_lean_processes(adapter, sample.data, worker_report, labels, holds, view)
        if sample.status == "OK" and isinstance(sample.data, dict)
        else []
    )
    _audit_worker_pressure(root, worker_report["heavy"], now)
    try:
        _save_queue(root, queue)
    except OSError:
        pass
    return {"holds": hold_signals, "lean_workers": worker_report}


_FILE_URI = re.compile(r"file://(\S+)")


def _goal_of_command(command: str) -> Optional[str]:
    """The goal a Lean worker's document URI names, when its cwd names none."""
    for match in _FILE_URI.finditer(command):
        goal = idle_workers.goal_of_directory(unquote(match.group(1)))
        if goal is not None:
            return goal
    return None


def _heavy_lean_processes(
    adapter: Adapter,
    data: dict[str, Any],
    worker_report: dict[str, Any],
    labels: set[str],
    holds: list[dict[str, Any]],
    view: Optional[HostView],
) -> list[dict[str, Any]]:
    """Every `lean --worker`/`--server` at or above HEAVY_WORKER_GIB, by footprint.

    Report only: nothing here signals a process.  Footprint counts the pages
    the compressor holds, which RSS omits; when the adapter cannot sample it
    the row says `basis rss` so the reader knows the size may be understated.
    """
    processes: list[tuple[str, dict[str, Any]]] = []
    for kind, key in (("worker", "workers"), ("server", "servers")):
        for row in data.get(key) or []:
            if isinstance(row, dict) and "pid" in row and "rss_kib" in row:
                processes.append((kind, row))
    if not processes:
        return []
    pids = [int(row["pid"]) for _, row in processes]
    footprints: dict[str, Any] = {}
    sampled = adapter.process_footprints(pids)
    if sampled.status == "OK" and isinstance(sampled.data, dict):
        raw = sampled.data.get("footprints")
        if isinstance(raw, dict):
            footprints = raw
    known = {int(worker["pid"]): worker for worker in worker_report.get("workers") or []}
    heavy_rows = []
    for kind, row in processes:
        pid = int(row["pid"])
        measured = footprints.get(str(pid))
        if isinstance(measured, dict) and isinstance(measured.get("footprint_kib"), int):
            size_kib, basis = int(measured["footprint_kib"]), "footprint"
            compressed_kib = int(measured.get("compressed_kib") or 0)
        else:
            size_kib, basis, compressed_kib = int(row["rss_kib"]), "rss", None
        size_gib = size_kib / (1024 ** 2)
        if size_gib < HEAVY_WORKER_GIB:
            continue
        heavy_rows.append((kind, row, pid, size_gib, basis, compressed_kib))
    if not heavy_rows:
        return []
    cwds = _worker_working_directories(adapter, [row for _, row, *_ in heavy_rows], view)
    hold_pids = {int(hold["pid"]): hold["label"] for hold in holds}
    client_pattern = getattr(adapter, "client_pattern", _NEVER_MATCHES)
    report = []
    for kind, row, pid, size_gib, basis, compressed_kib in heavy_rows:
        cwd = cwds.get(pid)
        goal = idle_workers.goal_of_directory(cwd) or _goal_of_command(str(row.get("command", "")))
        owner = (
            f"goal {goal}"
            if goal is not None
            else idle_workers.owner_label(row, hold_pids, client_pattern, cwd)
        )
        owner_goal = owner[len("goal "):] if owner.startswith("goal ") else None
        prior = known.get(pid) or {}
        report.append({
            "pid": pid,
            "kind": kind,
            "size_gib": round(size_gib, 1),
            "basis": basis,
            "compressed_gib": (
                round(compressed_kib / (1024 ** 2), 1) if compressed_kib is not None else None
            ),
            "rss_gib": round(int(row["rss_kib"]) / (1024 ** 2), 1),
            "owner": owner,
            "covered_by": owner_goal if owner_goal in labels else None,
            "idle_seconds": prior.get("idle_seconds"),
            "cpu_percent": prior.get("cpu_percent"),
        })
    return sorted(report, key=lambda item: (-item["size_gib"], item["pid"]))


def _heavy_worker_text(item: dict[str, Any]) -> str:
    size = f"{item['size_gib']} GiB {item['basis']}"
    if item["basis"] == "footprint":
        size += f" ({item['compressed_gib']} GiB compressed; RSS {item['rss_gib']} GiB)"
    else:
        size += " (footprint unavailable; may be understated)"
    covered = (
        f"covered by hold {item['covered_by']}"
        if item.get("covered_by")
        else "no hold covers it"
    )
    if item.get("idle_seconds") is not None:
        activity = f"idle {int(item['idle_seconds'])}s"
    elif item.get("cpu_percent") is not None:
        activity = f"busy {item['cpu_percent']}% CPU"
    else:
        activity = "activity not yet measured"
    return f"pid {item['pid']} lean --{item['kind']} {size}, owner {item['owner']}, {covered}, {activity}"


def _heavy_worker_lines(report: Optional[dict[str, Any]]) -> list[str]:
    heavy = (report or {}).get("heavy") or []
    return [
        f"HEAVY_LEAN_WORKER: {_heavy_worker_text(item)}; report only — its owner should "
        "checkpoint and wind down (`python3 -m creme reclaim --wind-down GOAL`)"
        for item in heavy
    ]


def _heavy_worker_note(report: Optional[dict[str, Any]]) -> str:
    heavy = (report or {}).get("heavy") or []
    if not heavy:
        return ""
    return (
        f"; {len(heavy)} Lean process(es) at or above {HEAVY_WORKER_GIB:g} GiB: "
        + "; ".join(_heavy_worker_text(item) for item in heavy)
    )


def _audit_worker_pressure(root: Path, heavy: list[dict[str, Any]], now: float) -> None:
    """At most one `worker_pressure` row per window while heavy workers persist."""
    if not heavy:
        return
    last = _last_log_rows(root, "worker_pressure").get("host")
    if last is not None:
        try:
            logged = datetime.fromisoformat(str(last["time"]).replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError):
            logged = None
        if logged is not None and 0 <= now - logged < WORKER_PRESSURE_LOG_SECONDS:
            return
    detail = (
        f"WORKER_PRESSURE: {len(heavy)} Lean process(es) at or above {HEAVY_WORKER_GIB:g} GiB: "
        + "; ".join(_heavy_worker_text(item) for item in heavy)
    )
    try:
        _log_to(root, "worker_pressure", "host", "REFUSED", detail)
    except OSError:
        pass


def _worker_working_directories(
    adapter: Adapter, workers: list[dict[str, Any]], view: Optional[HostView]
) -> dict[int, str]:
    """Where each worker is working, from the pass's own sample when it has one."""
    pids: list[int] = []
    for worker in workers:
        try:
            pids.append(int(worker["pid"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not pids:
        return {}
    if view is not None and view.cwds is not None and all(pid in view.cwds for pid in pids):
        return {pid: view.cwds[pid] for pid in pids}
    sample = adapter.process_working_directories(pids)
    if sample.status != "OK" or not isinstance(sample.data, dict):
        return {}
    raw = sample.data.get("working_directories")
    cwds: dict[int, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            try:
                cwds[int(key)] = str(value)
            except (TypeError, ValueError):
                continue
    return cwds


def _attribution_failure(signal: dict[str, Any], view: Optional[HostView]) -> Optional[str]:
    """Why this hold could not be judged, naming the processes and the cause."""
    if signal.get("working") is not None or signal.get("manual"):
        return None
    if signal.get("scope_roots") is None:
        return "this goal's worktree scope is unreadable"
    if view is None or view.table is None:
        return "the process snapshot is unavailable"
    if view.cwds is None:
        listed = ", ".join(
            f"pid {pid} ({os.path.basename(view.table[pid][1].split(None, 1)[0]) if pid in view.table and view.table[pid][1].strip() else '?'})"
            for pid in view.elaborating
        )
        return f"the working-directory sample is unavailable for {listed}"
    if view.unattributed:
        listed = ", ".join(
            f"pid {pid} ({os.path.basename(view.table[pid][1].split(None, 1)[0]) if pid in view.table and view.table[pid][1].strip() else '?'})"
            for pid in view.unattributed
        )
        return (
            f"{len(view.unattributed)} lake/lean process(es) could not be placed: {listed}; "
            "the working-directory sample did not answer for them"
        )
    return "attribution could not be completed"


def _last_log_rows(root: Path, action: str, tail_bytes: int = 65536) -> dict[str, dict[str, Any]]:
    """The most recent row of one action per label, from the log's tail only."""
    path = root / "log.jsonl"
    latest: dict[str, dict[str, Any]] = {}
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - tail_bytes))
            chunk = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return latest
    lines = chunk.splitlines()
    if size > tail_bytes and lines:
        lines = lines[1:]
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("action") == action and isinstance(row.get("label"), str):
            latest[row["label"]] = row
    return latest


def _audit_attribution(
    root: Path, hold_signals: dict[str, dict[str, Any]], view: Optional[HostView]
) -> None:
    """Make ATTRIBUTION_UNAVAILABLE a logged, audited signal, not only a status line.

    One `attribution` row per change: when a hold first cannot be judged, or
    when the reason changes, a `REFUSED` row names the processes and the
    cause; when it can be judged again an `OK` row closes the episode.  A
    repeated `status` under the same condition writes nothing further.
    """
    previous = _last_log_rows(root, "attribution")
    for label, signal in hold_signals.items():
        failure = _attribution_failure(signal, view)
        last = previous.get(label)
        if failure is not None:
            detail = f"ATTRIBUTION_UNAVAILABLE: {failure}; this hold is not reported idle"
            if last is not None and last.get("verdict") == "REFUSED" and last.get("detail") == detail:
                continue
            try:
                _log_to(root, "attribution", label, "REFUSED", detail)
            except OSError:
                pass
        elif last is not None and last.get("verdict") == "REFUSED":
            try:
                _log_to(
                    root, "attribution", label, "OK",
                    "ATTRIBUTION_RESTORED: every lake/lean process on the host is placed again",
                )
            except OSError:
                pass


class _NeverMatches:
    @staticmethod
    def search(_text: str) -> None:
        return None


_NEVER_MATCHES = _NeverMatches()


def refresh_signals(adapter: Optional[Adapter] = None) -> dict[str, Any]:
    selected = adapter or get_adapter()
    with locked_state() as (path, state):
        return _refresh_signals(path.parent, state, selected, _now())


def _idle_worker_line(report: dict[str, Any]) -> Optional[str]:
    idle = report.get("idle_workers") or []
    if not idle:
        return None
    owners = ", ".join(report.get("owners") or []) or "unattributed"
    return (
        f"IDLE_WORKERS: {report['idle_rss_gib']} GiB across {len(idle)} idle "
        f"lean --worker process(es) (owner {owners}); "
        "reclaim your own with `python3 -m creme reclaim --idle-workers MIN --goal GOAL`"
    )


def snapshot() -> dict[str, Any]:
    with locked_state() as (_, state):
        return json.loads(json.dumps(state))


def _attribution_text(signal: dict[str, Any]) -> str:
    """Name what idleness looked for, so the reader can check the claim."""
    roots = signal.get("scope_roots")
    if roots is None:
        return "no lake or lean child process, and this goal's worktree scope is unreadable"
    if roots:
        listed = ", ".join(roots)
        return (
            "no lake or lean process among this hold's children or working in "
            f"{listed}"
        )
    return (
        "no lake or lean child process, and this goal has no Jaune/Blanc worktree "
        "for one to work in"
    )


def _signal_lines(label: str, signals: dict[str, dict[str, Any]], indent: str) -> list[str]:
    signal = signals.get(label) or {}
    lines = []
    if signal.get("stranded"):
        lines.append(
            f"{indent}STRANDED: the holding process is gone and {_attribution_text(signal)}; "
            f"run `python3 -m creme reclaim --wind-down {label}`"
        )
    elif signal.get("idle_hold"):
        seconds = int(signal.get("idle_seconds") or 0)
        lines.append(
            f"{indent}IDLE_HOLD: {_attribution_text(signal)} for {seconds}s; "
            "release between gates and reacquire with --wait for the next elaborating command"
        )
    elif (
        signal.get("idle_exempt")
        and signal.get("working") is False
        and (signal.get("idle_seconds") or 0) > IDLE_HOLD_SECONDS
    ):
        seconds = int(signal.get("idle_seconds") or 0)
        lines.append(
            f"{indent}IDLE_HOLD not judged: {_attribution_text(signal)} for {seconds}s, but the "
            f"hold is {signal['idle_exempt']} — timing and non-Lean lanes run under exclusivity "
            "with no lake or lean process; release it the moment the timed run ends"
        )
    elif signal.get("working") is None and not signal.get("manual"):
        unattributed = signal.get("unattributed_pids") or []
        if unattributed or signal.get("scope_roots") is None:
            detail = (
                f"{len(unattributed)} lake/lean process(es) could not be placed"
                if unattributed
                else "this goal's worktree scope is unreadable"
            )
            lines.append(
                f"{indent}ATTRIBUTION_UNAVAILABLE: {detail}; this hold is not reported idle"
            )
    return lines


def _waiter_need(waiter: dict[str, Any]) -> float:
    need = waiter.get("need_gib")
    return float(need) if need is not None else float(waiter["memory_gib"])


def _hold_line(hold: dict[str, Any], now: float, default_memory_gib: int) -> str:
    state_word = "expired-blocking" if _expired(hold, now) else "live"
    note, memory_gib, contention = _decode_admission_note(hold["note"], default_memory_gib)
    flags = hold_flags(hold)
    return (
        f"{hold['label']} ({state_word}) pid={hold['pid']} "
        f"need={_hold_need(hold, default_memory_gib):g}GiB contention={contention}"
        + (" unproven" if flags["unproven"] else "")
        + (" watched" if flags["watched"] else "")
        + f" held={int(now - float(hold['acquired_at']))}s note={note!r}"
    )


def status_text(adapter: Optional[Adapter] = None) -> str:
    selected = adapter or get_adapter()
    now = _now()
    with locked_state() as (path, state):
        root = path.parent
        state = json.loads(json.dumps(state))
        derived = _refresh_signals(root, state, selected, now)
        master_lines = _master_lines(root, now, selected)
        signals = derived["holds"]
        worker_report = derived["lean_workers"]
        queue, queue_notes = _load_queue(root)
        waiters, dropped = _prune_waiters(queue["waiters"], now)
        if dropped:
            queue["waiters"] = waiters
            _log_dropped_waiters(root, dropped, now)
            try:
                _save_queue(root, queue)
            except OSError:
                pass
        try:
            policy = _runtime_admission_policy(selected)
        except (KeyError, OSError, SemaphoreError, ValueError):
            policy = None
        sample = None
        if policy is not None:
            sample = selected.memory_headroom()
        would: dict[str, tuple[Decision, dict[str, Any]]] = {}
        if waiters and policy is not None:
            # One sample for every waiter, and the same decision function the
            # queue uses, so the printed verdict is the live one rather than a
            # second implementation that could drift from it.
            for waiter in waiters:
                decision = _admission_decision(
                    state, "adaptive", str(waiter["label"]), int(waiter["memory_gib"]),
                    str(waiter["contention"]), selected, policy, sample,
                    idle_report=worker_report,
                    need_gib=_waiter_need(waiter),
                    unproven=waiter.get("unproven") is True,
                )
                admitted = _admitted_need_gib(
                    (item for item in state["soft"] if item["label"] != waiter["label"]),
                    int(policy["task_memory_gib"]),
                )
                would[str(waiter["id"])] = (
                    decision,
                    fit_arithmetic(sample, policy, _waiter_need(waiter), admitted),
                )
    try:
        default_memory_gib = int((policy or {})["task_memory_gib"])
    except (KeyError, TypeError, ValueError):
        default_memory_gib = 2
    lines = list(master_lines)
    hard = state["hard"]
    if hard:
        lines.append(f"hard: {_hold_line(hard, now, default_memory_gib)}")
        lines.extend(_signal_lines(hard["label"], signals, "  "))
    else:
        lines.append("hard: free")
    lines.append(f"soft (S={len(state['soft'])}):")
    for hold in state["soft"]:
        lines.append(f"  {_hold_line(hold, now, default_memory_gib)}")
        lines.extend(_signal_lines(hold["label"], signals, "    "))
    if not state["soft"]:
        lines.append("  none")
    lines.append(f"waiting (W={len(waiters)}):")
    for index, waiter in enumerate(_ordered_waiters(waiters), start=1):
        lines.append(
            f"  {index}. {waiter['label']} pid={waiter['pid']} "
            f"need={_waiter_need(waiter):g}GiB contention={waiter['contention']} "
            + ("unproven " if waiter.get("unproven") is True else "")
            + f"waited={int(now - float(waiter['enqueued_at']))}s"
        )
        verdict = would.get(str(waiter["id"]))
        if verdict is not None:
            decision, fit = verdict
            lines.append(f"     would: {decision.verdict} — {decision.detail}")
            lines.append("     " + fit_line(fit))
    if not waiters:
        lines.append("  none")
    lines.extend(f"queue: {note}" for note in queue_notes)
    idle_line = _idle_worker_line(worker_report)
    if idle_line:
        lines.append(idle_line)
    pressure_cause = _pressure_cause(sample)
    if pressure_cause is not None:
        free_percent, _, _ = _headroom_values(sample, None)
        lines.append(
            f"SWAP_PRESSURE: {_drain_text(free_percent, pressure_cause)}; "
            "new heavy work is refused LIGHT_ONLY and holders drain on renewal"
        )
    lines.extend(_heavy_worker_lines(worker_report))
    return "\n".join(lines)


def _admit(
    requested_kind: str,
    label: str,
    note: str,
    lease: int,
    *,
    memory_gib: Optional[int],
    contention: str,
    adapter: Optional[Adapter],
    policy: Optional[dict[str, Any]],
    need_gib: Optional[float] = None,
    unproven: bool = False,
    watched: bool = False,
) -> tuple[bool, str]:
    invalid, selected, selected_policy, requested_memory = _validate_request(
        label, lease, contention, memory_gib, adapter, policy
    )
    if invalid:
        return False, invalid
    need = _request_need(need_gib, requested_memory)
    with locked_state() as (path, state):
        signals = _refresh_signals(path.parent, state, selected, _now())
        admitted, selected_kind, decision, detail, _ = _admission_decision(
            state,
            requested_kind,
            label,
            requested_memory,
            contention,
            selected,
            selected_policy,
            idle_report=signals["lean_workers"],
            need_gib=need,
            unproven=unproven,
        )
        if not admitted or selected_kind is None:
            _log(f"{requested_kind}-acquire", label, "REFUSED", f"{decision}: {detail}")
            return False, f"{decision} — {detail}"
        if requested_kind == "hard":
            prior = next((item for item in state["soft"] if item["label"] == label), None)
            if prior is not None:
                _, prior_memory, _, _ = _decode_admission_metadata(
                    prior["note"], int(selected_policy["task_memory_gib"]),
                )
                if prior_memory == requested_memory:
                    need = _hold_need(prior, int(selected_policy["task_memory_gib"]))
        _install_hold(
            state, selected_kind, label, note, lease, requested_memory, contention,
            need, unproven=unproven, watched=watched,
        )
        _save(path, state)
    _log(f"{requested_kind}-acquire", label, "OK", f"{decision}: {detail}")
    return True, f"{decision} — {detail}"


def _request_need(need_gib: Optional[float], memory_gib: int) -> float:
    if (
        need_gib is None or isinstance(need_gib, bool)
        or not isinstance(need_gib, (int, float))
        or not math.isfinite(float(need_gib)) or float(need_gib) <= 0
    ):
        return float(memory_gib)
    return round(float(need_gib), 2)


def _install_hold(
    state: dict[str, Any],
    kind: str,
    label: str,
    note: str,
    lease: int,
    memory_gib: int,
    contention: str,
    need: float,
    *,
    unproven: bool,
    watched: bool,
) -> None:
    hold = _hold(
        label, note, lease, memory_gib=memory_gib, contention=contention,
        charged_gib=need, unproven=unproven, watched=watched,
    )
    if kind == "soft":
        state["soft"].append(hold)
    else:
        state["soft"] = []
        state["hard"] = hold


def acquire(
    kind: str,
    label: str,
    note: str,
    lease: int = DEFAULT_LEASE_SECONDS,
    *,
    memory_gib: Optional[int] = None,
    adapter: Optional[Adapter] = None,
    policy: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    if kind not in {"soft", "hard"}:
        return False, f"unknown hold kind: {kind}"
    return _admit(
        kind,
        label,
        note,
        lease,
        memory_gib=memory_gib,
        contention="exclusive" if kind == "hard" else "tolerant",
        adapter=adapter,
        policy=policy,
    )


def largest_fitting_need(
    label: str,
    adapter: Optional[Adapter] = None,
    policy: Optional[dict[str, Any]] = None,
) -> Optional[float]:
    """The largest need admission would accept for ``label`` right now, or None.

    Read-only and advisory: it is the fit arithmetic (`fit_arithmetic`) with
    the other labels' admitted needs charged, so a caller that sizes a build to
    it asks for what the ordinary admission rule would then grant.  Nothing is
    reserved, and admission still decides.  ``None`` when the host cannot say
    (headroom unavailable, a drain-level pressure cause, or any read failure),
    which a caller must treat as "assume nothing".
    """
    try:
        selected = adapter or get_adapter()
        selected_policy = policy or _runtime_admission_policy(selected)
        sample = selected.memory_headroom()
        if _pressure_cause(sample) is not None:
            return None
        admitted = _admitted_need_gib(
            (item for item in snapshot()["soft"] if item["label"] != label),
            int(selected_policy["task_memory_gib"]),
        )
        return fit_arithmetic(sample, selected_policy, 0.0, admitted)["largest_fitting_need_gib"]
    except Exception:
        return None


def _validate_request(
    label: str,
    lease: int,
    contention: str,
    memory_gib: Optional[int],
    adapter: Optional[Adapter],
    policy: Optional[dict[str, Any]],
) -> tuple[Optional[str], Adapter, dict[str, Any], int]:
    if not label or label == MANUAL_LABEL:
        return "reserved or empty label", get_adapter(), {}, 0
    if lease < 1 or lease > MAX_LEASE_SECONDS:
        return f"lease must be 1..{MAX_LEASE_SECONDS} seconds", get_adapter(), {}, 0
    if contention not in ADMISSION_CONTENTION:
        return f"unknown contention class: {contention}", get_adapter(), {}, 0
    selected = adapter or get_adapter()
    selected_policy = policy or _runtime_admission_policy(selected)
    requested = memory_gib if memory_gib is not None else int(selected_policy["task_memory_gib"])
    if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
        return (
            "memory estimate must be a positive whole number of GiB",
            selected,
            selected_policy,
            0,
        )
    return None, selected, selected_policy, requested


class _WaitCancelled(BaseException):
    """A signal ended the wait before the queue decided it."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _dominant(tally: dict[str, dict[str, float]]) -> Optional[str]:
    if not tally:
        return None
    return max(
        tally,
        key=lambda verdict: (tally[verdict]["seconds"], tally[verdict]["passes"], verdict),
    )


def _wait_summary(
    tally: dict[str, dict[str, float]],
    tightest: Optional[tuple[float, float]],
) -> str:
    """Say which verdict actually held the request, not which one closed it."""
    dominant = _dominant(tally)
    if dominant is None:
        return "no queue pass completed"
    passes = int(sum(record["passes"] for record in tally.values()))
    breakdown = ", ".join(
        f"{verdict} {int(record['passes'])}"
        for verdict, record in sorted(tally.items(), key=lambda item: -item[1]["passes"])
    )
    summary = (
        f"dominant verdict {dominant} over {int(tally[dominant]['passes'])} pass(es) "
        f"and {tally[dominant]['seconds']:.1f}s of {passes} pass(es) ({breakdown})"
    )
    if tightest is not None:
        summary += (
            f"; tightest headroom margin: needed {tightest[0]:.1f} GiB; "
            f"most available {tightest[1]:.2f} GiB"
        )
    return summary


def _waiting_admit(
    label: str,
    note: str,
    lease: int,
    *,
    memory_gib: Optional[int],
    contention: str,
    adapter: Optional[Adapter],
    policy: Optional[dict[str, Any]],
    wait_seconds: int,
    poll_seconds: float = WAIT_POLL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    announce: Optional[Callable[[str], None]] = None,
    estimate_source: Optional[str] = None,
    need_gib: Optional[float] = None,
    unproven: bool = False,
    watched: bool = False,
) -> tuple[bool, str]:
    """Enqueue one request and return only when it is decided.

    Waiting can postpone a request; it can never admit one past a floor. Every
    pass re-evaluates the live decision under the mutex, so the floor, the
    pressure drain, the one-unproven rule, and manual human holds behave
    exactly as they do without ``--wait``.  Only the queue decides *which* fitting waiter
    goes first, and only one log row is written per enqueue and per outcome.

    Every pass is also *observed*: the verdict it produced and the seconds it
    held are tallied so a timeout can report what actually kept the request
    out, and a cancelled wait still writes its one outcome row.
    """
    invalid, selected, selected_policy, requested_memory = _validate_request(
        label, lease, contention, memory_gib, adapter, policy
    )
    if invalid:
        return False, invalid
    if wait_seconds < 1 or wait_seconds > MAX_WAIT_SECONDS:
        return False, f"--wait must be 1..{MAX_WAIT_SECONDS} seconds"
    need = _request_need(need_gib, requested_memory)

    waiter_id = uuid.uuid4().hex
    holder: Optional[str] = None
    enqueued_at = _now()
    deadline = enqueued_at + wait_seconds
    announced = False
    registered = False
    decided = False
    tally: dict[str, dict[str, float]] = {}
    tightest: Optional[tuple[float, float]] = None
    cancelled: Optional[BaseException] = None

    if announce is not None:
        admitted_now = _admitted_need_gib(
            (item for item in snapshot()["soft"] if item["label"] != label),
            int(selected_policy["task_memory_gib"]),
        )
        fit = fit_arithmetic(selected.memory_headroom(), selected_policy, need, admitted_now)
        announce(fit_line(fit))
        if fit["fits"] is False and fit["largest_fitting_need_gib"] is not None:
            announce(
                f"fit: at this instant a need of at most {fit['largest_fitting_need_gib']} GiB "
                "would fit; a larger one is queued in arrival order but passed over by "
                "every request that fits"
            )
        # Where the number came from decides what a starved waiter should do
        # about it, so the line says derived or explicit in so many words.  A
        # caller that passes no source is the command line, whose estimate is
        # explicit exactly when it was given.
        source = estimate_source
        if source is None and memory_gib is not None:
            source = "explicit --memory-gib"
        explicit = source is not None and source.startswith("explicit")
        if source is not None:
            announce(
                f"fit: need {need:g} GiB is "
                + ("explicit" if explicit else "derived, not explicit")
                + (", unproven" if unproven else "")
                + f" ({source})"
            )
        default_gib = int(selected_policy["task_memory_gib"])
        if explicit and requested_memory > default_gib:
            announce(
                f"fit: an explicit --memory-gib {requested_memory} exceeds this host's default "
                f"estimate of {default_gib} GiB and is charged in full; state it only when you "
                "know the build is cold or broad"
            )

    def entry(now: float) -> dict[str, Any]:
        return {
            "id": waiter_id,
            "label": label,
            "pid": os.getpid(),
            "uid": os.getuid(),
            "contention": contention,
            "memory_gib": requested_memory,
            "estimate_source": estimate_source,
            "enqueued_at": enqueued_at,
            "heartbeat_at": now,
            "need_gib": need,
            "unproven": unproven,
            "watched": watched,
        }

    def deregister() -> None:
        if not registered:
            return
        try:
            with locked_state() as (path, _):
                _drop_waiter(path.parent, waiter_id)
        except (OSError, SemaphoreError):
            # A stale entry is dropped by the next pass's liveness pruning.
            pass

    def on_signal(signum: int, _frame: Any) -> None:
        raise _WaitCancelled(signum)

    prior_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for signum in (signal.SIGTERM, signal.SIGHUP):
            try:
                prior_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, on_signal)
            except (OSError, ValueError):
                prior_handlers.pop(signum, None)

    try:
        while True:
            with locked_state() as (path, state):
                root = path.parent
                queue, notes = _load_queue(root)
                now = _now()
                queue["waiters"], dropped = _prune_waiters(queue["waiters"], now)
                _log_dropped_waiters(root, dropped, now)
                queue["waiters"] = [
                    item for item in queue["waiters"] if item["id"] != waiter_id
                ]
                sample = selected.memory_headroom()
                queue["waiters"].append(entry(now))
                registered = True
                _save_queue(root, queue)

                signals = _refresh_signals(root, state, selected, now)
                decisions = {
                    item["id"]: _admission_decision(
                        state, "adaptive", item["label"], int(item["memory_gib"]),
                        str(item["contention"]), selected, selected_policy, sample,
                        idle_report=signals["lean_workers"],
                        need_gib=_waiter_need(item),
                        unproven=item.get("unproven") is True,
                    )
                    for item in _ordered_waiters(queue["waiters"])
                }
                winner = next(
                    (
                        item["id"]
                        for item in _ordered_waiters(queue["waiters"])
                        if decisions[item["id"]].admitted
                    ),
                    None,
                )
                mine = decisions[waiter_id]
                hard = state["hard"]
                if hard:
                    # Enough to size a requeue: which class is ahead, and how
                    # long it has been running. No note text.
                    _note, _gib, holder_class = _decode_admission_note(
                        hard["note"], int(selected_policy["task_memory_gib"])
                    )
                    holder = (
                        f"{hard['label']} contention={holder_class} "
                        f"held={int(now - float(hard['acquired_at']))}s"
                    )
                else:
                    holder = None
                record = tally.setdefault(mine.verdict, {"passes": 0.0, "seconds": 0.0})
                record["passes"] += 1
                if not mine.admitted:
                    fit = fit_arithmetic(
                        sample, selected_policy, need,
                        _admitted_need_gib(
                            (item for item in state["soft"] if item["label"] != label),
                            int(selected_policy["task_memory_gib"]),
                        ),
                    )
                    if (
                        fit["fits"] is False
                        and fit["needed_gib"] is not None
                        and fit["available_gib"] is not None
                        and (tightest is None or fit["available_gib"] > tightest[1])
                    ):
                        tightest = (float(fit["needed_gib"]), float(fit["available_gib"]))

                if not announced:
                    detail = "; ".join(
                        [
                            f"position={_position(queue['waiters'], waiter_id)}",
                            f"waiter={waiter_id[:8]}",
                            f"need={need:g}GiB" + (" unproven" if unproven else ""),
                            f"contention={contention}",
                            *notes,
                        ]
                    )
                    _log_to(root, "wait-enqueue", label, "OK", detail)
                    announced = True

                if mine.admitted and winner == waiter_id:
                    passed = [
                        f"{item['label']}({decisions[item['id']].verdict})"
                        for item in _ordered_waiters(queue["waiters"])
                        if item["id"] != waiter_id
                        and float(item["enqueued_at"]) < enqueued_at
                    ]
                    _install_hold(
                        state, str(mine.kind), label, note, lease, requested_memory,
                        contention, need, unproven=unproven, watched=watched,
                    )
                    _drop_waiter(root, waiter_id)
                    _save(path, state)
                    registered = False
                    decided = True
                    waited = round(_now() - enqueued_at, 1)
                    passed_note = (
                        f"; passed {len(passed)} older waiter(s): " + ", ".join(passed)
                        if passed else ""
                    )
                    _log_to(
                        root, "wait-acquire", label, "OK",
                        f"{mine.verdict}: waited={waited}s; waiter={waiter_id[:8]}; "
                        f"{mine.detail}{passed_note}",
                    )
                    return True, (
                        f"{mine.verdict} — waited {waited}s; {mine.detail}{passed_note}"
                    )

                if not mine.admitted and not mine.waitable:
                    _drop_waiter(root, waiter_id)
                    registered = False
                    decided = True
                    _log_to(
                        root, "wait-acquire", label, "REFUSED",
                        f"{mine.verdict}: waiting cannot change this verdict; "
                        f"waiter={waiter_id[:8]}; {mine.detail}",
                    )
                    return False, f"{mine.verdict} — {mine.detail}"

            remaining = deadline - _now()
            if remaining <= 0:
                decided = True
                waited = round(_now() - enqueued_at, 1)
                detail = (
                    f"WAIT_TIMEOUT: no admission within {wait_seconds}s "
                    f"(waited={waited}s); waiter={waiter_id[:8]}; "
                    f"{_wait_summary(tally, tightest)}"
                    + (f"; holder at timeout: {holder}" if holder else "")
                    + f"; last verdict {mine.verdict}: {mine.detail}"
                )
                _log("wait-acquire", label, "REFUSED", detail)
                return False, f"WAIT_TIMEOUT — {detail.split(': ', 1)[1]}"
            slept_from = _now()
            sleep(min(poll_seconds, remaining))
            tally[mine.verdict]["seconds"] += _now() - slept_from
    except (_WaitCancelled, KeyboardInterrupt) as exc:
        cancelled = exc
    finally:
        for signum, handler in prior_handlers.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        if not decided and announced:
            waited = round(_now() - enqueued_at, 1)
            try:
                _log(
                    "wait-acquire", label, "REFUSED",
                    f"WAIT_CANCELLED: the waiting process ended before the queue decided "
                    f"(waited={waited}s); waiter={waiter_id[:8]}; "
                    f"{_wait_summary(tally, tightest)}",
                )
            except OSError:
                pass
        deregister()
    if isinstance(cancelled, _WaitCancelled):
        signal.signal(cancelled.signum, signal.SIG_DFL)
        signal.raise_signal(cancelled.signum)
    raise cancelled if cancelled is not None else SemaphoreError("wait ended without a decision")


def _drop_waiter(root: Path, waiter_id: str) -> None:
    """Remove one entry from the freshest queue, preserving other updates."""
    queue, _notes = _load_queue(root)
    queue["waiters"] = [item for item in queue["waiters"] if item["id"] != waiter_id]
    _save_queue(root, queue)


def _position(waiters: list[dict[str, Any]], waiter_id: str) -> int:
    ordered = _ordered_waiters(waiters)
    return next(
        (index + 1 for index, item in enumerate(ordered) if item["id"] == waiter_id),
        len(ordered),
    )


def adaptive_acquire(
    label: str,
    note: str,
    lease: int = ADAPTIVE_LEASE_SECONDS,
    *,
    memory_gib: Optional[int] = None,
    contention: str = "tolerant",
    adapter: Optional[Adapter] = None,
    policy: Optional[dict[str, Any]] = None,
    wait_seconds: Optional[int] = None,
    poll_seconds: float = WAIT_POLL_SECONDS,
    announce: Optional[Callable[[str], None]] = None,
    estimate_source: Optional[str] = None,
    need_gib: Optional[float] = None,
    unproven: bool = False,
    watched: bool = False,
) -> tuple[bool, str]:
    """Admit a unit on its need (best peak evidence, no margin).

    ``unproven`` marks a need that is a conservative default rather than
    evidence; ``watched`` marks a hold whose owner runs the launch-and-watch
    watchdog and may therefore be retracted under pressure.
    """
    flags = {"need_gib": need_gib, "unproven": unproven, "watched": watched}
    if wait_seconds is not None:
        return _waiting_admit(
            label,
            note,
            lease,
            memory_gib=memory_gib,
            contention=contention,
            adapter=adapter,
            policy=policy,
            wait_seconds=wait_seconds,
            poll_seconds=poll_seconds,
            announce=announce,
            estimate_source=estimate_source,
            **flags,
        )
    return _admit(
        "adaptive",
        label,
        note,
        lease,
        memory_gib=memory_gib,
        contention=contention,
        adapter=adapter,
        policy=policy,
        **flags,
    )


def release(kind: str, label: str) -> tuple[bool, str]:
    if label == MANUAL_LABEL:
        return False, "manual hold requires manual-release"
    with locked_state() as (path, state):
        if kind == "hard":
            if not state["hard"] or state["hard"]["label"] != label:
                return False, "matching hard hold not found"
            state["hard"] = None
        elif kind == "soft":
            before = len(state["soft"])
            state["soft"] = [item for item in state["soft"] if item["label"] != label]
            if len(state["soft"]) == before:
                return False, "matching soft hold not found"
        else:
            return False, f"unknown hold kind: {kind}"
        _save(path, state)
    _log(f"{kind}-release", label, "OK", "released")
    return True, f"{kind} hold released"


def adaptive_release(label: str) -> tuple[bool, str]:
    """Release the matching agent hold without guessing adaptive hold kind."""
    if not label or label == MANUAL_LABEL:
        return False, "reserved or empty label"
    with locked_state() as (path, state):
        if state["hard"] and state["hard"]["label"] == label:
            state["hard"] = None
            released = "hard"
        else:
            before = len(state["soft"])
            state["soft"] = [item for item in state["soft"] if item["label"] != label]
            if len(state["soft"]) == before:
                return False, "matching agent hold not found"
            released = "soft"
        _save(path, state)
    _log("adaptive-release", label, "OK", f"{released} hold released")
    return True, f"{released} hold released"


def release_after_cleanup(
    label: str,
    cleanup: Callable[[], tuple[bool, str]],
    *,
    goal_scoped: bool = False,
) -> tuple[bool, str]:
    """Run verified cleanup and release ``label`` without an acquisition race.

    The semaphore mutex stays held while ``cleanup`` runs.  This is deliberately
    reserved for task wind-down: ordinary releases must remain fast and must not
    discard a useful language-server cache at an intermediate boundary. Other
    holds may coexist only when the caller has established a validated per-goal
    worktree scope for both cleanup and verification.
    """
    if not label or label == MANUAL_LABEL:
        return False, "reserved or empty label"
    with locked_state() as (path, state):
        holds = ([state["hard"]] if state["hard"] else []) + state["soft"]
        other_labels = [item["label"] for item in holds if item["label"] != label]
        if other_labels and not goal_scoped:
            detail = "other holds block task wind-down: " + ", ".join(other_labels)
            _log("wind-down", label, "REFUSED", detail)
            return False, detail
        try:
            cleaned, cleanup_detail = cleanup()
        except Exception:
            detail = "cleanup raised an exception; matching hold retained"
            _log("wind-down", label, "REFUSED", detail)
            return False, detail
        if not cleaned:
            detail = f"cleanup not verified; matching hold retained: {cleanup_detail}"
            _log("wind-down", label, "REFUSED", detail)
            return False, detail

        released = None
        if state["hard"] and state["hard"]["label"] == label:
            state["hard"] = None
            released = "hard"
        else:
            before = len(state["soft"])
            state["soft"] = [item for item in state["soft"] if item["label"] != label]
            if len(state["soft"]) != before:
                released = "soft"
        if released:
            _save(path, state)

    detail = (
        f"cleanup verified and {released} hold released"
        if released
        else "cleanup verified; no matching hold remained"
    )
    try:
        _log("wind-down", label, "OK", detail)
    except OSError:
        # Cleanup and the atomic state update have already succeeded.  A log
        # failure must not misreport the hold as retained or invite a retry
        # that races with a newly acquired hold.
        detail += "; audit log write failed"
    return True, detail


def renew(
    label: str,
    lease: int = DEFAULT_LEASE_SECONDS,
    *,
    adapter: Optional[Adapter] = None,
    policy: Optional[dict[str, Any]] = None,
    watched: bool = False,
    acquired_at: Optional[float] = None,
) -> tuple[bool, str]:
    """Extend a hold's lease, or refuse with DRAIN_HEAVY/YIELD_HEAVY.

    ``acquired_at`` binds the renewal to one acquisition: a hold released and
    re-acquired under the same label is a different hold and is not renewed.

    ``watched`` is the owned-build wrapper renewing a hold its watchdog
    governs: memory pressure is answered by that watchdog's retraction, so
    the memory-derived drain and yield refusals do not apply; a manual human
    hold still yields it.
    """
    if label == MANUAL_LABEL:
        return False, "manual hold has no heartbeat"
    if lease < 1 or lease > MAX_LEASE_SECONDS:
        return False, f"lease must be 1..{MAX_LEASE_SECONDS} seconds"
    selected = adapter or get_adapter()
    selected_policy = policy or _runtime_admission_policy(selected)
    with locked_state() as (path, state):
        candidates = ([state["hard"]] if state["hard"] else []) + state["soft"]
        hold = next((item for item in candidates if item["label"] == label), None)
        if hold is None:
            return False, "hold not found"
        if acquired_at is not None and float(hold["acquired_at"]) != float(acquired_at):
            return False, "hold not found (the label was released and acquired again)"
        sample = selected.memory_headroom()
        configured_total = selected_policy.get("physical_memory_gib")
        if isinstance(configured_total, bool) or not isinstance(configured_total, (int, float)):
            configured_total = None
        free_percent, _, total_gib = _headroom_values(sample, configured_total)
        soft = sorted(
            (item for item in state["soft"] if not item.get("manual")),
            key=lambda item: (item["acquired_at"], item["label"]),
        )
        manual_active = any(item.get("manual") for item in state["soft"])
        live_soft = [item for item in soft if not _expired(item)]
        priority_pool = live_soft or soft
        priority_label = priority_pool[0]["label"] if priority_pool else None
        over_worker_limit = len(soft) > int(selected_policy["heavy_workers"])
        over_reservation_budget = False
        if total_gib is not None:
            charged = _admitted_need_gib(soft, int(selected_policy["task_memory_gib"]))
            over_reservation_budget = charged > max(0.0, total_gib - ADMISSION_FLOOR_GIB)
        if watched and not manual_active:
            hold["renewed_at"] = _now()
            hold["lease_seconds"] = lease
            _save(path, state)
            detail = (
                "CONTINUE_WATCHED — hold renewed; the wrapper's watchdog answers pressure"
                + (f"; headroom={free_percent}%" if free_percent is not None else "")
            )
            _log("renew", label, "OK", f"lease={lease}; {detail}")
            return True, detail
        if free_percent is not None and free_percent < ADMISSION_DRAIN_PERCENT:
            detail = (
                f"DRAIN_HEAVY — available memory is {free_percent}% "
                f"(<{ADMISSION_DRAIN_PERCENT}%); do not launch another heavy step; "
                "checkpoint, wind down, and run light work"
            )
            _log("renew", label, "REFUSED", detail)
            return False, detail
        pressure_cause = _pressure_cause(sample)
        if pressure_cause is not None:
            detail = (
                f"DRAIN_HEAVY — {_drain_text(free_percent, pressure_cause)}; "
                "do not launch another heavy step; checkpoint, wind down, and run light work"
            )
            _log("renew", label, "REFUSED", detail)
            return False, detail
        if manual_active:
            detail = (
                "YIELD_HEAVY — a manual human-session hold is active; checkpoint, "
                "wind down, and run light work"
            )
            _log("renew", label, "REFUSED", detail)
            return False, detail
        pressure_requires_serialization = (
            len(soft) > 1
            and (free_percent is None or free_percent < ADMISSION_CONTENTION_PERCENT)
        )
        budget_requires_serialization = over_worker_limit or over_reservation_budget
        if label != priority_label and (
            pressure_requires_serialization or budget_requires_serialization
        ):
            pressure = (
                f"available memory is {free_percent}%"
                if free_percent is not None
                else f"memory headroom is unavailable ({sample.detail})"
            )
            budget = []
            if over_worker_limit:
                budget.append(
                    f"{len(soft)} holders exceed worker limit {selected_policy['heavy_workers']}"
                )
            if over_reservation_budget:
                budget.append("admitted needs exceed physical memory less the floor")
            trigger = "; ".join([pressure, *budget])
            detail = (
                f"YIELD_HEAVY — {trigger}; priority hold {priority_label} keeps the next "
                "coherent unit; checkpoint, wind down, and run light work"
            )
            _log("renew", label, "REFUSED", detail)
            return False, detail
        hold["renewed_at"] = _now()
        hold["lease_seconds"] = lease
        _save(path, state)
        signals = _refresh_signals(path.parent, state, selected, _now())
    pressure = (
        f"headroom={free_percent}%"
        if free_percent is not None
        else f"headroom unavailable ({sample.detail}); checkpoint frequently"
    )
    detail = f"CONTINUE_HEAVY — hold renewed; {pressure}"
    detail += "".join(
        "\n  " + line for line in _signal_lines(label, signals["holds"], "")
    )
    idle_line = _idle_worker_line(signals["lean_workers"])
    if idle_line:
        detail += "\n  " + idle_line
    detail += "".join("\n  " + line for line in _heavy_worker_lines(signals["lean_workers"]))
    _log("renew", label, "OK", f"lease={lease}; {detail}")
    return True, detail


def _stranded(hold: dict[str, Any], now: Optional[float] = None) -> bool:
    """A hold whose lease lapsed and whose recorded process is gone.

    The one-unproven rule and the watchdog's retraction order both ignore it:
    it can run nothing, so it neither blocks an unproven unit nor ranks.
    """
    if not _expired(hold, now):
        return False
    try:
        return not _pid_alive(int(hold["pid"]))
    except (KeyError, TypeError, ValueError):
        return False


def retraction_order() -> list[dict[str, Any]]:
    """Watched holds in the order the watchdog retracts them.

    Unproven units go first, then proven ones; within each, the youngest
    admission first.  Unwatched holds (language-server loops, gate runners)
    are never retracted and do not appear.
    """
    with locked_state() as (_path, state):
        holds = ([state["hard"]] if state["hard"] else []) + list(state["soft"])
    now = _now()
    watched = []
    for hold in holds:
        if hold.get("manual") or _stranded(hold, now):
            continue
        flags = hold_flags(hold)
        if not flags["watched"]:
            continue
        watched.append({
            "label": hold["label"],
            "acquired_at": float(hold["acquired_at"]),
            "unproven": flags["unproven"],
        })
    return sorted(watched, key=lambda item: (not item["unproven"], -item["acquired_at"], item["label"]))


def record_retraction(label: str, detail: str) -> None:
    _log("retract", label, "RETRACTED", detail)


def manual_acquire(note: str = "human using another macOS account") -> tuple[bool, str]:
    adapter = get_adapter()
    if adapter.system != "Darwin":
        return False, "UNAVAILABLE — manual GUI-session holds are macOS-only"
    with locked_state() as (path, state):
        if state["hard"]:
            return False, "REFUSED — hard hold is active; no manual hold acquired"
        if any(item["label"] == MANUAL_LABEL for item in state["soft"]):
            return False, "manual hold already exists"
        state["soft"].append(_hold(MANUAL_LABEL, note, MANUAL_GRACE_SECONDS, manual=True))
        _save(path, state)
    _log("manual-acquire", MANUAL_LABEL, "OK", note)
    return True, "manual soft hold acquired"


def manual_release() -> tuple[bool, str]:
    with locked_state() as (path, state):
        before = len(state["soft"])
        state["soft"] = [item for item in state["soft"] if item["label"] != MANUAL_LABEL]
        if len(state["soft"]) == before:
            return False, "manual hold not found"
        _save(path, state)
    _log("manual-release", MANUAL_LABEL, "OK", "released by human")
    return True, "manual hold released"


def break_expired(label: str, reason: str, adapter: Optional[Adapter] = None) -> tuple[bool, str]:
    selected = adapter or get_adapter()
    with locked_state() as (path, state):
        candidates = ([state["hard"]] if state["hard"] else []) + state["soft"]
        hold = next((item for item in candidates if item["label"] == label), None)
        if hold is None:
            return False, "hold not found"
        if not _expired(hold):
            return False, "hold lease is still live"
        if hold.get("manual"):
            sessions = selected.gui_sessions(int(hold["uid"]))
            if sessions.status != "OK":
                return False, f"manual-session scan unavailable: {sessions.detail}"
            if sessions.data and sessions.data.get("sessions"):
                return False, "another human GUI session is still logged in"
        quiet = selected.quiet_host()
        if quiet.status != "OK":
            return False, f"quiet-host certification refused: {quiet.detail}"
        if state["hard"] and state["hard"]["label"] == label:
            state["hard"] = None
        else:
            state["soft"] = [item for item in state["soft"] if item["label"] != label]
        _save(path, state)
    _log("break", label, "OK", reason)
    return True, "expired hold broken after fail-closed quiet-host certification"


# ---------------------------------------------------------------------------
# Master lease
#
# One session at a time represents the user for all sibling work on a host
# (docs/guides/master.md).  The lease lives in ``master.json`` beside the hold
# state, under the same mutex, and is never read by admission: it charges no
# memory and changes no verdict.  It is a separate file for the reason the
# queue is — hold-state validation rejects unknown keys, and a pre-update
# reader must still validate ``state.json``.
# ---------------------------------------------------------------------------

MASTER_NAME = "master.json"
MASTER_SCHEMA_VERSION = 4
MASTER_LEASE_SECONDS = 1800
MASTER_V1_KEYS = {
    "client", "client_pid", "pid", "uid", "note",
    "acquired_at", "renewed_at", "lease_seconds",
}
MASTER_V2_KEYS = MASTER_V1_KEYS | {
    "session_digest", "liveness_digest", "lease_id",
    "heartbeat_renewals", "direct_activity_at", "legacy_unbound",
}
MASTER_V3_KEYS = MASTER_V2_KEYS | {
    "heartbeat_launch_digest", "heartbeat_launch_expires_at",
}
MASTER_KEYS = MASTER_V3_KEYS | {"process_witness"}
MASTER_SESSION_DIGEST_DOMAIN = b"creme-master-session-v1\0"
MASTER_CODEX_ALIAS_DIGEST_DOMAIN = b"creme-master-codex-aliases-v2\0"
MASTER_ANTIGRAVITY_ALIAS_DIGEST_DOMAIN = b"creme-master-antigravity-aliases-v1\0"
MASTER_LIVENESS_DIGEST_DOMAIN = b"creme-master-liveness-v1\0"
MASTER_HEARTBEAT_LAUNCH_DIGEST_DOMAIN = b"creme-master-heartbeat-launch-v1\0"
MASTER_HEARTBEAT_LAUNCH_SECONDS = 30
MASTER_HEARTBEAT_CHILD_ENV = "CREME_MASTER_HEARTBEAT_CHILD"
MASTER_UNVERIFIED_HEARTBEAT_RENEWALS = 2
MASTER_UNVERIFIED_HEARTBEAT_GRACE_SECONDS = 3000
MASTER_LIVENESS_FAILURE_LIMIT = 3
CLIENT_LABEL = re.compile(r"[A-Za-z0-9_.-]{1,32}")
HEX_32 = re.compile(r"[0-9a-f]{32}")
HEX_64 = re.compile(r"[0-9a-f]{64}")


def master_path(root: Optional[Path] = None) -> Path:
    return (root or state_root()) / MASTER_NAME


def _empty_master() -> dict[str, Any]:
    return {"schema_version": MASTER_SCHEMA_VERSION, "lease": None}


def _upgrade_master_v1(data: dict[str, Any]) -> dict[str, Any]:
    lease = data["lease"]
    if lease is None:
        return _empty_master()
    identity = json.dumps(lease, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {
        "schema_version": MASTER_SCHEMA_VERSION,
        "lease": {
            **lease,
            "session_digest": None,
            "liveness_digest": None,
            "lease_id": hashlib.sha256(b"creme-master-lease-v1\0" + identity).hexdigest()[:32],
            "heartbeat_renewals": 0,
            # Schema 1 had no helper/direct distinction.  Its last renewal is
            # therefore the only safe anchor until its verified holder writes.
            "direct_activity_at": lease["renewed_at"],
            "legacy_unbound": True,
            "heartbeat_launch_digest": None,
            "heartbeat_launch_expires_at": None,
            "process_witness": None,
        },
    }


def _upgrade_master_v2(data: dict[str, Any]) -> dict[str, Any]:
    lease = data["lease"]
    if lease is None:
        return _empty_master()
    return {
        "schema_version": MASTER_SCHEMA_VERSION,
        "lease": {
            **lease,
            "heartbeat_launch_digest": None,
            "heartbeat_launch_expires_at": None,
            "process_witness": None,
        },
    }


def _validate_master(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"schema_version", "lease"}:
        raise SemaphoreError("master lease state has an unexpected shape")
    version = data["schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise SemaphoreError("master lease schema must be a non-boolean integer")
    if version not in {1, 2, 3, MASTER_SCHEMA_VERSION}:
        raise SemaphoreError("master lease schema is unsupported")
    lease = data["lease"]
    if lease is None:
        return _empty_master() if version in {1, 2, 3} else data
    expected_keys = (
        MASTER_V1_KEYS if version == 1
        else MASTER_V2_KEYS if version == 2
        else MASTER_V3_KEYS if version == 3
        else MASTER_KEYS
    )
    if not isinstance(lease, dict) or set(lease) != expected_keys:
        raise SemaphoreError("master lease has an unexpected shape")
    if not isinstance(lease["client"], str) or CLIENT_LABEL.fullmatch(lease["client"]) is None:
        raise SemaphoreError("master lease client must be a short label")
    client_pid = lease["client_pid"]
    if client_pid is not None and (
        isinstance(client_pid, bool) or not isinstance(client_pid, int) or client_pid < 1
    ):
        raise SemaphoreError("master lease client_pid must be a positive integer or null")
    if not isinstance(lease["pid"], int) or isinstance(lease["pid"], bool) or lease["pid"] < 1:
        raise SemaphoreError("master lease pid must be a positive integer")
    if not isinstance(lease["uid"], int) or isinstance(lease["uid"], bool) or lease["uid"] < 0:
        raise SemaphoreError("master lease uid must be a non-negative integer")
    if not isinstance(lease["note"], str):
        raise SemaphoreError("master lease note must be a string")
    for key in ("acquired_at", "renewed_at"):
        value = lease[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise SemaphoreError(f"master lease {key} must be a positive finite number")
    window = lease["lease_seconds"]
    if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= MAX_LEASE_SECONDS:
        raise SemaphoreError("master lease lease_seconds is outside the supported range")
    if lease["renewed_at"] < lease["acquired_at"]:
        raise SemaphoreError("master lease renewed_at predates acquired_at")
    if version == 1:
        return _upgrade_master_v1(data)
    if version == 2:
        data = _upgrade_master_v2(data)
        lease = data["lease"]
    elif version == 3:
        data = {"schema_version": MASTER_SCHEMA_VERSION, "lease": {**lease, "process_witness": None}}
        lease = data["lease"]
    witness = lease["process_witness"]
    if witness is not None and (not valid_process_witness(witness) or witness["uid"] != lease["uid"]):
        raise SemaphoreError("master lease process_witness is malformed or disagrees with owner UID")
    for key in ("session_digest", "liveness_digest"):
        digest = lease[key]
        if digest is not None and (
            not isinstance(digest, str) or HEX_64.fullmatch(digest) is None
        ):
            raise SemaphoreError(f"master lease {key} must be a SHA-256 digest or null")
    if not isinstance(lease["lease_id"], str) or HEX_32.fullmatch(lease["lease_id"]) is None:
        raise SemaphoreError("master lease lease_id must be a 128-bit hexadecimal identifier")
    renewals = lease["heartbeat_renewals"]
    if isinstance(renewals, bool) or not isinstance(renewals, int) or renewals < 0:
        raise SemaphoreError("master lease heartbeat_renewals must be a non-negative integer")
    direct_activity = lease["direct_activity_at"]
    if (
        isinstance(direct_activity, bool)
        or not isinstance(direct_activity, (int, float))
        or not math.isfinite(direct_activity)
        or direct_activity <= 0
    ):
        raise SemaphoreError("master lease direct_activity_at must be a positive finite number")
    if not lease["acquired_at"] <= direct_activity <= lease["renewed_at"]:
        raise SemaphoreError(
            "master lease direct_activity_at must be between acquisition and renewal"
        )
    if not isinstance(lease["legacy_unbound"], bool):
        raise SemaphoreError("master lease legacy_unbound must be boolean")
    launch_digest = lease["heartbeat_launch_digest"]
    launch_expires = lease["heartbeat_launch_expires_at"]
    if launch_digest is not None and (
        not isinstance(launch_digest, str) or HEX_64.fullmatch(launch_digest) is None
    ):
        raise SemaphoreError(
            "master lease heartbeat_launch_digest must be a SHA-256 digest or null"
        )
    if launch_expires is not None and (
        isinstance(launch_expires, bool)
        or not isinstance(launch_expires, (int, float))
        or not math.isfinite(launch_expires)
        or launch_expires <= 0
    ):
        raise SemaphoreError(
            "master lease heartbeat_launch_expires_at must be a positive finite number or null"
        )
    if (launch_digest is None) != (launch_expires is None):
        raise SemaphoreError("master lease heartbeat launch fields must both be set or null")
    return data


def _load_master(root: Path) -> dict[str, Any]:
    path = master_path(root)
    if not path.exists():
        return _empty_master()
    try:
        return _validate_master(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, SemaphoreError) as exc:
        raise SemaphoreError(f"refusing to replace corrupt master lease state: {exc}")


def _save_master(root: Path, data: dict[str, Any]) -> None:
    validated = _validate_master(data)
    _write_json(master_path(root), validated)


def master_snapshot() -> dict[str, Any]:
    with locked_state() as (path, _state):
        return _load_master(path.parent)


def _client_process(
    adapter: Adapter,
    start_pid: Optional[int] = None,
) -> tuple[Optional[int], Optional[str], str]:
    """Find the agent client above this invocation: ``(pid, family, detail)``.

    The launcher's own pid dies with the command, so the lease records the
    client process — the agent session above the launcher — found by walking the
    process table upwards from the launcher's parent.  A snapshot the sandbox
    denies leaves the client unknown; the lease then degrades toward
    take-over once its window passes, never toward two masters.
    """
    result = adapter.process_snapshot()
    if result.status != "OK" or not isinstance(result.data, dict):
        return None, None, f"no client identified (process snapshot unavailable: {result.detail})"
    rows = result.data.get("processes")
    if not isinstance(rows, list):
        return None, None, "no client identified (process snapshot carried no process table)"
    table: dict[int, tuple[int, str]] = {}
    for row in rows:
        try:
            table[int(row["pid"])] = (int(row["ppid"]), str(row["command"]))
        except (KeyError, TypeError, ValueError):
            continue
    pattern = getattr(adapter, "client_pattern", _NEVER_MATCHES)
    pid = os.getppid() if start_pid is None else start_pid
    seen: set[int] = set()
    while pid and pid not in seen and pid in table:
        seen.add(pid)
        ppid, command = table[pid]
        family = _client_family(command, pattern)
        if family:
            return pid, family, f"client {family} pid {pid}"
        pid = ppid
    return None, None, "no client identified above this invocation"


def _client_family(command: str, pattern: Any) -> Optional[str]:
    """Name the agent client a process command belongs to, or ``None``.

    A snapshot may carry a full command line (Linux ``ps -o args``) or only
    the executable name (Darwin ``ps -o comm``), so the adapter's path-shaped
    pattern is tried first and the bare executable name second.
    """
    match = pattern.search(command)
    matched = match.group(0).lower() if match else ""
    if not matched:
        first = command.split(None, 1)[0] if command.strip() else ""
        matched = os.path.basename(first).lower()
        if matched not in {"claude", "codex", "chatgpt", "antigravity", "agy", "muse"} and not matched.startswith("muse-bin-"):
            return None
    if "claude" in matched:
        return "claude"
    if "codex" in matched or "chatgpt" in matched:
        return "codex"
    if "antigravity" in matched or os.path.basename(matched.strip().split()[0]) == "agy":
        return "antigravity"
    if "muse" in matched:
        return "muse"
    return "agent"


class _ClientSession(NamedTuple):
    digest: Optional[str]
    liveness_digest: Optional[str]
    liveness_socket: Optional[str]
    detail: str


def _digest_session_value(domain: bytes, value: str) -> str:
    return hashlib.sha256(domain + value.encode("utf-8")).hexdigest()


def _client_session(client: Optional[str]) -> _ClientSession:
    """Return an opaque session identity and optional liveness socket.

    Client adapters inject high-entropy identifiers through the environment.
    The generic lease stores only domain-separated digests and never returns or
    logs the raw identifier or socket path. ``CREME_MASTER_*`` is the stable
    neutral interface. Codex's internal task-id aliases are accepted only as
    identity hints; they have no public lifetime contract. In particular, the
    Desktop app-tools pipe is app-global and must never be treated as task
    liveness.
    """
    raw_identity = os.environ.get("CREME_MASTER_SESSION_ID", "")
    raw_socket = os.environ.get("CREME_MASTER_LIVENESS_SOCKET", "")
    source = "client adapter"
    digest_domain = MASTER_SESSION_DIGEST_DOMAIN
    if not raw_identity and client in {None, "codex"}:
        aliases = [os.environ.get("CODEX_SESSION_ID", ""), os.environ.get("CODEX_THREAD_ID", "")]
        raw_identity = json.dumps(aliases, separators=(",", ":")) if any(aliases) else ""
        digest_domain = MASTER_CODEX_ALIAS_DIGEST_DOMAIN
        source = "Codex compatibility alias"
    if not raw_identity and client in {None, "antigravity"}:
        aliases = [
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
            os.environ.get("ANTIGRAVITY_PROJECT_ID", ""),
        ]
        raw_identity = json.dumps(aliases, separators=(",", ":")) if any(aliases) else ""
        digest_domain = MASTER_ANTIGRAVITY_ALIAS_DIGEST_DOMAIN
        source = "Antigravity compatibility alias"
    if not raw_identity:
        return _ClientSession(None, None, None, "no stable session identity available")
    digest = _digest_session_value(digest_domain, raw_identity)
    liveness_digest = None
    liveness_socket = None
    if raw_socket and os.path.isabs(raw_socket):
        try:
            mode = os.stat(raw_socket).st_mode
        except OSError:
            mode = 0
        if stat.S_ISSOCK(mode):
            liveness_digest = _digest_session_value(MASTER_LIVENESS_DIGEST_DOMAIN, raw_socket)
            liveness_socket = raw_socket
    suffix = " with liveness socket" if liveness_digest else ""
    return _ClientSession(digest, liveness_digest, liveness_socket, f"{source} identity{suffix}")


def _session_socket_live(path: Optional[str]) -> bool:
    """Conservatively prove that an explicitly task-owned listener accepts."""
    if not path or not os.path.isabs(path):
        return False
    try:
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.25)
            probe.connect(path)
            return True
        finally:
            probe.close()
    except OSError:
        return False


def _process_witness(adapter: Adapter, family: Optional[str]) -> Optional[dict[str, Any]]:
    result = adapter.master_process_witness(family)
    return result.data if result.status == "OK" and valid_process_witness(result.data) else None


def _master_process_alive(lease: dict[str, Any], adapter: Adapter) -> Optional[bool]:
    witness = lease.get("process_witness")
    if witness is None:
        return None
    result = adapter.master_process_alive(witness)
    alive = result.data.get("alive") if result.status == "OK" and isinstance(result.data, dict) else None
    return alive if type(alive) is bool else None


def _master_view(lease: Optional[dict[str, Any]], now: float, adapter: Optional[Adapter] = None) -> dict[str, Any]:
    """Classify the lease: ``none``, ``live``, ``lapsed``, or ``stranded``."""
    if lease is None:
        return {"lease": None, "state": "none"}
    expired = _expired(lease, now)
    client_pid = _trusted_master_client_pid(lease)
    client_alive = _pid_alive(int(client_pid)) if client_pid is not None else None
    process_alive = _master_process_alive(lease, adapter or get_adapter())
    if process_alive is False:
        client_alive = False
    # A shared app's surviving guard is not proof that its owning task lives.
    # Keep the upstream task-liveness/expiry rules when True or unobservable.
    if client_alive is False:
        # The session that took the lease is gone: nothing legitimate can
        # renew it, so a successor may take over at once.
        state = "stranded"
    elif not expired:
        state = "live"
    elif client_alive:
        # The window passed but the session that took the lease is still a
        # process: an idle tab nobody wound down, or a master that stopped
        # renewing.  Either way it is not a second master's to assume.
        state = "lapsed"
    else:
        state = "stranded"
    return {
        "lease": lease,
        "state": state,
        "expired": expired,
        "client_alive": client_alive,
        "process_alive": process_alive,
        "held": now - float(lease["acquired_at"]),
        "since_renewal": now - float(lease["renewed_at"]),
        "remaining": float(lease["renewed_at"]) + int(lease["lease_seconds"]) - now,
    }


def _master_holder_text(lease: dict[str, Any]) -> str:
    client_pid = lease["client_pid"]
    where = f"client_pid={client_pid}" if client_pid is not None else "client process unknown"
    if lease["session_digest"] is not None:
        where += ", session identity recorded"
    return f"client {lease['client']} ({where}, taken by pid {lease['pid']}, note={lease['note']!r})"


def _same_client(
    lease: dict[str, Any],
    client_pid: Optional[int],
    session_digest: Optional[str],
    client_family: Optional[str] = None,
    adapter: Optional[Adapter] = None,
) -> Optional[bool]:
    """Is this invocation the lease holder's session? ``None`` when unverifiable."""
    witness = lease.get("process_witness")
    if witness is not None and _process_witness(adapter or get_adapter(), "codex") != witness:
        return False
    recorded_digest = lease["session_digest"]
    if recorded_digest is not None:
        if session_digest is None:
            return False
        return hmac.compare_digest(recorded_digest, session_digest)
    recorded_pid = _trusted_master_client_pid(lease, client_family)
    if client_pid is None or recorded_pid is None:
        return None
    return int(client_pid) == int(recorded_pid)


def _trusted_master_client_pid(
    lease: dict[str, Any],
    current_family: Optional[str] = None,
) -> Optional[int]:
    """Return a task-scoped holder pid, never an app-global Codex/Antigravity ancestor."""
    if (
        lease["client"].casefold() in {"codex", "chatgpt", "antigravity"}
        or current_family in {"codex", "antigravity"}
    ):
        return None
    client_pid = lease["client_pid"]
    return int(client_pid) if client_pid is not None else None


def _bounded_master_heartbeat(lease: dict[str, Any]) -> bool:
    """Whether renewal lacks independently task-scoped liveness evidence."""
    return (
        lease["liveness_digest"] is None
        and _trusted_master_client_pid(lease) is None
    )


def _master_lines(root: Path, now: float, adapter: Optional[Adapter] = None) -> list[str]:
    try:
        data = _load_master(root)
    except SemaphoreError as exc:
        return [f"master: {exc}"]
    view = _master_view(data["lease"], now, adapter)
    if view["state"] == "none":
        return ["master: none"]
    lease = view["lease"]
    lines = [
        f"master: {lease['client']} ({view['state']}) client_pid={lease['client_pid']} "
        f"pid={lease['pid']} held={int(view['held'])}s "
        f"renewed={int(view['since_renewal'])}s ago lease={lease['lease_seconds']}s "
        f"identity={'session' if lease['session_digest'] else 'process' if lease['client_pid'] else 'unverified'} "
        f"process_witness={'recorded' if lease['process_witness'] else 'unavailable'} "
        f"note={lease['note']!r}"
    ]
    if view["state"] == "lapsed":
        lines.append(
            "  LAPSED: the lease window passed but the client process is alive; "
            "wind that session down and run `master-release` from it, or replace "
            "it with `~/creme/.semaphore/semaphore master-acquire --take-over "
            "--client CLIENT --note \"...\"`"
        )
    elif view["state"] == "stranded":
        lines.append(
            "  STRANDED: the original process is gone, or the window passed without task liveness; "
            "run `~/creme/.semaphore/semaphore master-acquire --take-over "
            "--client CLIENT --note \"...\"`"
        )
    return lines


def master_acquire(
    client: Optional[str],
    note: str,
    lease: int = MASTER_LEASE_SECONDS,
    *,
    take_over: bool = False,
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str]:
    if lease < 1 or lease > MAX_LEASE_SECONDS:
        return False, f"lease must be 1..{MAX_LEASE_SECONDS} seconds"
    if not isinstance(note, str) or not note.strip():
        return False, "a non-empty --note is required"
    selected = adapter or get_adapter()
    client_pid, family, found = _client_process(selected)
    # Process discovery determines the adapter family even when --client is a
    # cosmetic label.  Preserve its compatibility identity while keeping the
    # user-supplied label as the public lease label.
    session = _client_session(family or client)
    if family is None and session.digest is not None and (
        os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    ):
        family = "codex"
    if family is None and session.digest is not None and (
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("ANTIGRAVITY_PROJECT_ID")
    ):
        family = "antigravity"
    if client is None:
        client = family
    if client is None or CLIENT_LABEL.fullmatch(client) is None:
        return False, (
            f"the agent client could not be identified ({found}); "
            "pass --client claude, codex, muse, antigravity, or human"
        )
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_master(root)
        now = _now()
        view = _master_view(data["lease"], now, selected)
        replaced: Optional[tuple[str, str]] = None
        if data["lease"] is not None:
            holder = _master_holder_text(data["lease"])
            if view["state"] == "live":
                same = _same_client(
                    data["lease"],
                    client_pid,
                    session.digest,
                    family,
                    selected,
                )
                if same is True:
                    current = data["lease"]
                    detail = (
                        f"master lease already held by this session for client "
                        f"{current['client']}; acquisition identity, holder label, "
                        f"note, and {current['lease_seconds']}s lease policy unchanged; "
                        "use `master-renew` to renew it"
                    )
                    _log("master-acquire", current["client"], "OK", detail)
                    return True, detail
                detail = (
                    f"the master lease is live: {holder}, renewed "
                    f"{int(view['since_renewal'])}s ago with {int(view['remaining'])}s left; "
                    "end it from that session with `master-release`, or wait for the "
                    "lease to lapse; never edit master.json"
                )
                _log("master-acquire", client, "REFUSED", detail)
                return False, detail
            if not take_over:
                detail = (
                    f"the master lease is {view['state'].upper()}: {holder}; replace it "
                    f"with `master-acquire --take-over --client {client} --note ...`"
                )
                _log("master-acquire", client, "REFUSED", detail)
                return False, detail
            replaced = (view["state"], holder)
        # A Codex or Antigravity task may share its visible app ancestor with
        # other tasks. Retain process discovery for diagnostics, but never persist
        # that shared pid as holder identity or liveness evidence.
        shared_app_process = (
            family in {"codex", "antigravity"}
            or client.casefold() in {"codex", "chatgpt", "antigravity"}
        )
        recorded_client_pid = None if shared_app_process else client_pid
        data["lease"] = {
            "client": client,
            "client_pid": recorded_client_pid,
            "pid": os.getpid(),
            "uid": os.getuid(),
            "note": note,
            "acquired_at": now,
            "renewed_at": now,
            "lease_seconds": lease,
            "session_digest": session.digest,
            "liveness_digest": (
                session.liveness_digest
                if _session_socket_live(session.liveness_socket)
                else None
            ),
            "lease_id": uuid.uuid4().hex,
            "heartbeat_renewals": 0,
            "direct_activity_at": now,
            "legacy_unbound": False,
            "heartbeat_launch_digest": None,
            "heartbeat_launch_expires_at": None,
            "process_witness": _process_witness(selected, family or client),
        }
        _save_master(root, data)
    if replaced:
        state_word, holder = replaced
        _log("master-take-over", client, "OK", f"replaced {state_word} lease of {holder}; {found}; {note}")
        return True, (
            f"master lease taken over from {holder} ({state_word}); this session is "
            f"the master as {found}; renew within {lease}s"
        )
    identity = session.detail if session.digest else found
    _log("master-acquire", client, "OK", f"{found}; {identity}; lease={lease}; {note}")
    return True, f"master lease acquired by client {client} ({identity}); renew within {lease}s"


class _HeartbeatBinding(NamedTuple):
    lease_id: str
    client: str
    client_pid: Optional[int]
    session_digest: Optional[str]
    liveness_digest: Optional[str]
    liveness_socket: Optional[str]


class _PreparedHeartbeatLaunch(NamedTuple):
    lease_id: str
    client: str
    capability: str
    capability_digest: str


def _heartbeat_binding(
    current: dict[str, Any],
    session: _ClientSession,
) -> tuple[Optional[_HeartbeatBinding], Optional[str]]:
    recorded_session_digest = current["session_digest"]
    if recorded_session_digest is not None and (
        session.digest is None
        or not hmac.compare_digest(recorded_session_digest, session.digest)
    ):
        return None, "heartbeat session identity does not match the master lease"
    session_digest = recorded_session_digest
    liveness_digest = current["liveness_digest"]
    liveness_socket = None
    if liveness_digest is not None:
        if session.liveness_digest is None or not hmac.compare_digest(
            liveness_digest, session.liveness_digest
        ):
            return None, "heartbeat liveness identity does not match the master lease"
        liveness_socket = session.liveness_socket
    elif current["legacy_unbound"] and session.digest is not None:
        # A process-authenticated schema-1 holder may bind the same adapter
        # identity a direct verified renewal would bind on its first beat.
        session_digest = session.digest
        liveness_digest = session.liveness_digest
        liveness_socket = session.liveness_socket
    return _HeartbeatBinding(
        current["lease_id"],
        current["client"],
        _trusted_master_client_pid(current),
        session_digest,
        liveness_digest,
        liveness_socket,
    ), None


class _MasterRenewalRejected(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _RenewedMaster(NamedTuple):
    snapshot: dict[str, Any]
    detail: str
    client: str
    lease_seconds: int
    verified: str


@contextmanager
def _master_renewal_transaction(
    lease: Optional[int],
    *,
    adapter: Optional[Adapter],
    heartbeat_binding: Optional[_HeartbeatBinding],
) -> Iterator[_RenewedMaster]:
    if lease is not None and (lease < 1 or lease > MAX_LEASE_SECONDS):
        raise _MasterRenewalRejected(
            f"lease must be 1..{MAX_LEASE_SECONDS} seconds"
        )
    selected = adapter or get_adapter()
    if heartbeat_binding is None:
        client_pid, client_family, found = _client_process(selected)
        session = _client_session(client_family)
        session_digest = session.digest
    else:
        client_pid = heartbeat_binding.client_pid
        client_family = None
        found = "parent-authorized heartbeat"
        session_digest = heartbeat_binding.session_digest
        session = _ClientSession(
            session_digest,
            heartbeat_binding.liveness_digest,
            heartbeat_binding.liveness_socket,
            found,
        )
    renewal: Optional[_RenewedMaster] = None
    try:
        with locked_state() as (path, _state):
            root = path.parent
            data = _load_master(root)
            current = data["lease"]
            if current is None:
                raise _MasterRenewalRejected(
                    "no master lease exists; run master-acquire"
                )
            if heartbeat_binding is not None and not hmac.compare_digest(
                current["lease_id"], heartbeat_binding.lease_id
            ):
                raise _MasterRenewalRejected(
                    "the master lease changed; this heartbeat belongs to its predecessor"
                )
            now = _now()
            view = _master_view(current, now, selected)
            holder = _master_holder_text(current)
            same = _same_client(current, client_pid, session_digest, client_family, selected)
            heartbeat = heartbeat_binding is not None
            authorized = heartbeat or same is True
            if view["process_alive"] is False:
                raise _MasterRenewalRejected(
                    "the original client process lifetime witness is gone"
                )
            if heartbeat and client_pid is not None and not _pid_alive(int(client_pid)):
                raise _MasterRenewalRejected("the holding client process is gone")
            if view["state"] == "live" and not authorized:
                detail = f"the master lease belongs to {holder}; this invocation: {found}"
                _log("master-renew", current["client"], "REFUSED", detail)
                raise _MasterRenewalRejected(detail)
            if view["state"] != "live" and not authorized:
                detail = (
                    f"the master lease is {view['state'].upper()} and this invocation "
                    f"({found}) is not its holder; use `master-acquire --take-over`"
                )
                _log("master-renew", current["client"], "REFUSED", detail)
                raise _MasterRenewalRejected(detail)
            if heartbeat and _bounded_master_heartbeat(current):
                if now > (
                    current["direct_activity_at"]
                    + MASTER_UNVERIFIED_HEARTBEAT_GRACE_SECONDS
                ):
                    raise _MasterRenewalRejected(
                        "unverified heartbeat direct-activity deadline passed"
                    )
                if current["heartbeat_renewals"] >= MASTER_UNVERIFIED_HEARTBEAT_RENEWALS:
                    raise _MasterRenewalRejected(
                        "unverified heartbeat self-renewal budget exhausted"
                    )
            if current["legacy_unbound"] and authorized:
                current["legacy_unbound"] = False
                current["session_digest"] = session_digest
                if session_digest is not None and _session_socket_live(
                    session.liveness_socket
                ):
                    current["liveness_digest"] = session.liveness_digest
            current["renewed_at"] = now
            if lease is not None:
                current["lease_seconds"] = lease
            if heartbeat:
                current["heartbeat_renewals"] += 1
            else:
                current["heartbeat_renewals"] = 0
                # Reaching this branch required same=True.  Only this direct,
                # verified holder action advances the absolute fallback anchor;
                # helper renewals never do.
                current["direct_activity_at"] = now
                if (
                    authorized
                    and session_digest is not None
                    and current["session_digest"] is not None
                    and hmac.compare_digest(session_digest, current["session_digest"])
                    and _session_socket_live(session.liveness_socket)
                ):
                    current["liveness_digest"] = session.liveness_digest
            _save_master(root, data)
            verified = "holder verified" if authorized else "holder unverified"
            detail = (
                f"master lease renewed for client {current['client']} ({verified}); "
                f"{current['lease_seconds']}s window"
            )
            renewal = _RenewedMaster(
                json.loads(json.dumps(data)),
                detail,
                current["client"],
                current["lease_seconds"],
                verified,
            )
            yield renewal
    finally:
        if renewal is not None:
            _log(
                "master-renew",
                renewal.client,
                "OK",
                f"lease={renewal.lease_seconds}; {renewal.verified}",
            )


def _renew_master(
    lease: Optional[int],
    *,
    adapter: Optional[Adapter],
    heartbeat_binding: Optional[_HeartbeatBinding],
) -> tuple[bool, str]:
    try:
        with _master_renewal_transaction(
            lease,
            adapter=adapter,
            heartbeat_binding=heartbeat_binding,
        ) as renewal:
            detail = renewal.detail
    except _MasterRenewalRejected as exc:
        return False, exc.detail
    return True, detail


def master_renew(
    lease: Optional[int] = None,
    *,
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str]:
    """Renew only after authenticating this direct invocation as the holder."""
    return _renew_master(lease, adapter=adapter, heartbeat_binding=None)


@contextmanager
def master_authority_transaction(
    *,
    adapter: Optional[Adapter] = None,
) -> Iterator[dict[str, Any]]:
    """Renew a direct holder and retain the lease mutex through its mutation.

    The yielded current-schema snapshot is loaded, authenticated, renewed, and saved
    under the same mutex that excludes release and succession.  Callers must
    acquire their private record lock before entering this context so the
    cross-subsystem lock order remains record then semaphore.
    """
    try:
        with _master_renewal_transaction(
            None,
            adapter=adapter,
            heartbeat_binding=None,
        ) as renewal:
            yield renewal.snapshot
    except _MasterRenewalRejected as exc:
        raise MasterAuthorityRefused(exc.detail) from exc


def _renew_master_heartbeat(
    binding: _HeartbeatBinding,
    *,
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str]:
    """Renew for one exact lease after its heartbeat start was authenticated."""
    return _renew_master(None, adapter=adapter, heartbeat_binding=binding)


def master_release(
    *,
    force: bool = False,
    reason: str = "",
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str]:
    selected = adapter or get_adapter()
    client_pid, family, found = _client_process(selected)
    session = _client_session(family)
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_master(root)
        current = data["lease"]
        if current is None:
            return False, "no master lease exists"
        view = _master_view(current, _now(), selected)
        holder = _master_holder_text(current)
        same = _same_client(current, client_pid, session.digest, family, selected)
        if view["state"] == "live" and same is not True and not force:
            detail = (
                f"the master lease is live and belongs to {holder}; this invocation: "
                f"{found}; release it from that session, wait for it to lapse, or pass "
                "--force with --reason"
            )
            _log("master-release", current["client"], "REFUSED", detail)
            return False, detail
        data["lease"] = None
        _save_master(root, data)
    if same:
        how = "by its holder"
    elif force and view["state"] == "live":
        how = "by force"
    else:
        how = f"after it {view['state']}"
    _log("master-release", current["client"], "OK", f"released {how}; {found}; {reason}")
    return True, f"master lease of {holder} released {how}"


def _master_heartbeat_starter_authorized(
    current: dict[str, Any],
    client_pid: Optional[int],
    session_digest: Optional[str],
    client_family: Optional[str],
    adapter: Optional[Adapter] = None,
) -> bool:
    """Return true only when the direct parent/foreground caller is the holder."""
    return _same_client(current, client_pid, session_digest, client_family, adapter) is True


def _authenticate_master_heartbeat_start(
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str, Optional[_HeartbeatBinding]]:
    """Authenticate a foreground starter before adopting recorded holder data."""
    selected = adapter or get_adapter()
    client_pid, family, found = _client_process(selected)
    session = _client_session(family)
    with locked_state() as (path, _state):
        current = _load_master(path.parent)["lease"]
        if current is None:
            return False, "no master lease exists; run master-acquire first", None
        if not _master_heartbeat_starter_authorized(
            current, client_pid, session.digest, family, selected
        ):
            detail = (
                f"the master lease belongs to {_master_holder_text(current)}; "
                f"heartbeat start from this invocation is not authorized: {found}"
            )
            _log("master-heartbeat", current["client"], "REFUSED", detail)
            return False, detail, None
        binding, error = _heartbeat_binding(current, session)
        if binding is None:
            detail = error or "heartbeat binding could not be established"
            _log("master-heartbeat", current["client"], "REFUSED", detail)
            return False, detail, None
    return True, "heartbeat starter verified as the holder", binding


def _prepare_master_heartbeat_launch(
    adapter: Optional[Adapter] = None,
) -> tuple[bool, str, Optional[_PreparedHeartbeatLaunch]]:
    """Persist a one-time digest after authenticating the detached parent."""
    selected = adapter or get_adapter()
    client_pid, family, found = _client_process(selected)
    session = _client_session(family)
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_master(root)
        current = data["lease"]
        if current is None:
            return False, "no master lease exists; run master-acquire first", None
        if not _master_heartbeat_starter_authorized(
            current, client_pid, session.digest, family, selected
        ):
            detail = (
                f"the master lease belongs to {_master_holder_text(current)}; "
                f"detached heartbeat start from this invocation is not authorized: {found}"
            )
            _log("master-heartbeat", current["client"], "REFUSED", detail)
            return False, detail, None
        now = _now()
        if (
            current["heartbeat_launch_digest"] is not None
            and current["heartbeat_launch_expires_at"] is not None
            and now <= current["heartbeat_launch_expires_at"]
        ):
            detail = "another detached heartbeat launch is still pending"
            _log("master-heartbeat", current["client"], "REFUSED", detail)
            return False, detail, None
        capability = secrets.token_hex(32)
        capability_digest = _digest_session_value(
            MASTER_HEARTBEAT_LAUNCH_DIGEST_DOMAIN, capability
        )
        current["heartbeat_launch_digest"] = capability_digest
        current["heartbeat_launch_expires_at"] = now + MASTER_HEARTBEAT_LAUNCH_SECONDS
        if current["legacy_unbound"]:
            # Persisting launch authority is a holder-authenticated write.  It
            # may bind a verified legacy process, but it is not a renewal and
            # therefore never advances the direct-activity deadline.
            current["legacy_unbound"] = False
            current["session_digest"] = session.digest
            if session.digest is not None and _session_socket_live(session.liveness_socket):
                current["liveness_digest"] = session.liveness_digest
        _save_master(root, data)
        prepared = _PreparedHeartbeatLaunch(
            current["lease_id"],
            current["client"],
            capability,
            capability_digest,
        )
    return True, "one-time detached heartbeat launch prepared", prepared


def _clear_master_heartbeat_launch(prepared: _PreparedHeartbeatLaunch) -> None:
    """Invalidate an unconsumed capability after a parent-side launch failure."""
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_master(root)
        current = data["lease"]
        if current is None or not hmac.compare_digest(
            current["lease_id"], prepared.lease_id
        ):
            return
        digest = current["heartbeat_launch_digest"]
        if digest is None or not hmac.compare_digest(digest, prepared.capability_digest):
            return
        current["heartbeat_launch_digest"] = None
        current["heartbeat_launch_expires_at"] = None
        _save_master(root, data)


def _consume_master_heartbeat_launch(
    capability: str,
) -> tuple[bool, str, Optional[_HeartbeatBinding]]:
    """Atomically consume one exact lease's launch capability in the child."""
    if not isinstance(capability, str) or HEX_64.fullmatch(capability) is None:
        return False, "heartbeat launch capability is malformed", None
    supplied_digest = _digest_session_value(
        MASTER_HEARTBEAT_LAUNCH_DIGEST_DOMAIN, capability
    )
    session = _client_session(None)
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_master(root)
        current = data["lease"]
        if current is None:
            return False, "no master lease exists; run master-acquire first", None
        recorded_digest = current["heartbeat_launch_digest"]
        expires_at = current["heartbeat_launch_expires_at"]
        if recorded_digest is None or expires_at is None:
            return False, "no detached heartbeat launch is pending", None
        if not hmac.compare_digest(recorded_digest, supplied_digest):
            return False, "heartbeat launch capability is not authorized", None
        current["heartbeat_launch_digest"] = None
        current["heartbeat_launch_expires_at"] = None
        _save_master(root, data)
        if _now() > expires_at:
            return False, "heartbeat launch capability expired before child startup", None
        binding, error = _heartbeat_binding(current, session)
        if binding is None:
            return False, error or "heartbeat binding could not be established", None
    return True, "one-time detached heartbeat launch consumed", binding


def read_master_heartbeat_launch_capability() -> tuple[bool, str]:
    """Read the detached child's one-time capability from inherited stdin."""
    try:
        payload = sys.stdin.buffer.read(65)
        capability = payload.decode("ascii")
    except (AttributeError, OSError, UnicodeDecodeError):
        return False, "heartbeat launch capability pipe could not be read"
    if len(payload) != 64 or HEX_64.fullmatch(capability) is None:
        return False, "heartbeat launch capability pipe was malformed"
    return True, capability


HEARTBEAT_SLICE_SECONDS = 60


def master_heartbeat(
    interval: int,
    *,
    adapter: Optional[Adapter] = None,
    launch_capability: Optional[str] = None,
    sleep: Callable[[float], None] = time.sleep,
    max_beats: Optional[int] = None,
    clock: Callable[[], float] = time.time,
) -> tuple[bool, str]:
    """Renew the master lease every ``interval`` seconds from a background process.

    The loop is the sanctioned heartbeat: it exits when a renewal is refused,
    when the lease is gone, or when the client process that holds it is no
    longer alive — an orphaned heartbeat must never make a dead master look
    live to the next session.  Every loop is bound to one lease id and one
    opaque session identity.  When process liveness is unavailable, a
    task-owned listener proves liveness; without that or a task-scoped process,
    the heartbeat has a small persisted self-renewal budget plus an absolute
    deadline anchored to the last verified direct holder activity.  It never
    advances that anchor.  A foreground caller must authenticate directly.
    A detached child instead atomically consumes the one-time launch capability
    prepared by its authenticated parent before it may adopt holder data.

    It sleeps in short slices and judges "due" by the wall clock.  A system
    sleep freezes the process, and a frozen ``nanosleep`` resumes with its
    remaining time on wake, while the lease window is wall-clock and has
    already passed; slicing means the lease is renewed within a minute of
    waking instead of up to a whole interval later.  The liveness check runs
    every slice too, so a closed session is noticed within a minute.
    """
    if interval < 1 or interval > MAX_LEASE_SECONDS:
        return False, f"interval must be 1..{MAX_LEASE_SECONDS} seconds"
    selected = adapter or get_adapter()
    try:
        if launch_capability is None:
            ok, detail, binding = _authenticate_master_heartbeat_start(selected)
        else:
            ok, detail, binding = _consume_master_heartbeat_launch(launch_capability)
    except SemaphoreError as exc:
        return False, str(exc)
    if not ok or binding is None:
        return False, detail
    lease_id = binding.lease_id
    client_pid = binding.client_pid
    liveness_socket = binding.liveness_socket
    beats = 0
    liveness_failures = 0
    last: Optional[float] = None
    while True:
        try:
            data = master_snapshot()
        except SemaphoreError as exc:
            return False, str(exc)
        lease = data["lease"]
        if lease is None:
            return True, f"heartbeat stopped after {beats} renewal(s): no master lease exists"
        if not hmac.compare_digest(lease["lease_id"], lease_id):
            return True, f"heartbeat stopped after {beats} renewal(s): the master lease changed"
        if _master_process_alive(lease, selected) is False:
            return True, f"heartbeat stopped after {beats} renewal(s): original process lifetime witness is gone"
        if client_pid is not None and not _pid_alive(int(client_pid)):
            return True, (
                f"heartbeat stopped after {beats} renewal(s): the holding client "
                f"pid {client_pid} is gone; the lease will read STRANDED"
            )
        if lease["liveness_digest"] is not None:
            if liveness_socket is None:
                refreshed_session = _client_session(lease["client"])
                if (
                    refreshed_session.liveness_digest is not None
                    and hmac.compare_digest(
                        lease["liveness_digest"], refreshed_session.liveness_digest
                    )
                ):
                    liveness_socket = refreshed_session.liveness_socket
            if not _session_socket_live(liveness_socket):
                liveness_failures += 1
                if liveness_failures >= MASTER_LIVENESS_FAILURE_LIMIT:
                    return True, (
                        f"heartbeat stopped after {beats} renewal(s): the holding "
                        "session listener is gone; the lease will lapse"
                    )
                sleep(float(HEARTBEAT_SLICE_SECONDS))
                continue
            liveness_failures = 0
        elif (
            _bounded_master_heartbeat(lease)
            and lease["heartbeat_renewals"] >= MASTER_UNVERIFIED_HEARTBEAT_RENEWALS
        ):
            # Stay alive but stop extending the lease.  A direct, identity-
            # checked renewal proves holder activity and resets the persisted
            # budget; a successor take-over changes lease_id and ends us.
            sleep(float(HEARTBEAT_SLICE_SECONDS))
            continue
        now = clock()
        if last is None or now - last >= interval:
            ok, detail = _renew_master_heartbeat(binding, adapter=selected)
            if not ok:
                return False, f"heartbeat stopped after {beats} renewal(s): {detail}"
            beats += 1
            last = now
            if max_beats is not None and beats >= max_beats:
                return True, f"heartbeat stopped after {beats} renewal(s): beat limit reached"
        remaining = interval - (clock() - last)
        sleep(max(1.0, min(float(HEARTBEAT_SLICE_SECONDS), remaining)))


def master_heartbeat_detached(interval: int) -> tuple[bool, str]:
    """Start the heartbeat in its own process session, detached from the caller.

    A client's tool call is reaped when it ends or times out, and macOS has no
    ``setsid`` binary, so the launcher detaches itself: the child starts a new
    session and logs to ``heartbeat.log`` beside the lease state.  The parent
    first authenticates directly, then persists only a short-lived digest and
    sends the raw one-time capability over the child's inherited stdin pipe.
    Neither the capability nor the random lease id, session identity, or
    liveness path appears in argv.  The child consumes the capability under
    the mutex before adopting holder data, and still exits when the holding
    process is gone, the lease id changes, or a renewal is refused.
    """
    if interval < 1 or interval > MAX_LEASE_SECONDS:
        return False, f"interval must be 1..{MAX_LEASE_SECONDS} seconds"
    try:
        ok, detail, prepared = _prepare_master_heartbeat_launch()
    except SemaphoreError as exc:
        return False, str(exc)
    if not ok or prepared is None:
        return False, detail
    root = state_root()
    launcher = canonical_creme_root() / NEUTRAL_STATE_RELATIVE.parent / "semaphore"
    log = root / "heartbeat.log"
    log_fd: Optional[int] = None
    read_fd: Optional[int] = None
    write_fd: Optional[int] = None
    try:
        read_fd, write_fd = os.pipe()
        payload = prepared.capability.encode("ascii")
        written = 0
        while written < len(payload):
            written += os.write(write_fd, payload[written:])
        os.close(write_fd)
        write_fd = None
        log_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(log_fd, 0o600)
        child_environment = os.environ.copy()
        child_environment[MASTER_HEARTBEAT_CHILD_ENV] = "1"
        process = subprocess.Popen(
            [
                sys.executable,
                str(launcher),
                "master-renew",
                "--heartbeat",
                str(interval),
            ],
            stdin=read_fd, stdout=log_fd, stderr=log_fd,
            start_new_session=True, close_fds=True,
            env=child_environment,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _clear_master_heartbeat_launch(prepared)
        detail = f"could not start detached heartbeat: {exc}"
        _log("master-heartbeat", prepared.client, "REFUSED", detail)
        return False, detail
    finally:
        for descriptor in (write_fd, read_fd, log_fd):
            if descriptor is not None:
                os.close(descriptor)
    _log(
        "master-heartbeat",
        prepared.client,
        "OK",
        f"detached pid {process.pid}; interval={interval}; one-time launch authorized",
    )
    return True, (
        f"heartbeat detached as pid {process.pid}, renewing every {interval}s for "
        f"client {prepared.client}; log: {log}"
    )


# -- goal-hold heartbeat -------------------------------------------------------
#
# A language-server proof loop holds a manual ``adaptive-acquire`` hold for
# far longer than one lease.  The heartbeat renews it on the owner's behalf,
# bound to the agent client process above the acquiring invocation (the same
# ancestry walk that binds the master lease), and ends by itself when the hold
# is released or replaced, when that client is gone, or on the first renewal
# verdict it may not override.  It never signals or kills anything.
#
# One heartbeat per hold: ``heartbeats.json`` beside the holds names the one
# process that owns each label's heartbeat, written under the semaphore mutex.
# A heartbeat that finds another pid named there stops.  The file is
# scheduling state, never a safety verdict; readers that predate it ignore it.

HOLD_HEARTBEATS_NAME = "heartbeats.json"
HOLD_HEARTBEAT_SCHEMA_VERSION = 1
HOLD_HEARTBEAT_LOG_NAME = "hold-heartbeat.log"
HOLD_HEARTBEAT_CLAIM_SECONDS = 10.0


def hold_heartbeats_path(root: Optional[Path] = None) -> Path:
    return (root or state_root()) / HOLD_HEARTBEATS_NAME


def _valid_hold_heartbeat(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for key in ("pid", "owner_pid", "interval", "beats"):
        value = entry.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False
    for key in ("hold_acquired_at", "started_at"):
        value = entry.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
    return entry.get("stopped_at") is None or isinstance(entry.get("stopped_at"), (int, float))


def _load_hold_heartbeats(root: Path) -> dict[str, Any]:
    path = hold_heartbeats_path(root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    beats = raw.get("heartbeats") if isinstance(raw, dict) else None
    clean = {
        str(label): entry
        for label, entry in (beats.items() if isinstance(beats, dict) else ())
        if _valid_hold_heartbeat(entry)
    }
    return {"schema_version": HOLD_HEARTBEAT_SCHEMA_VERSION, "heartbeats": clean}


def _find_hold(state: dict[str, Any], label: str) -> Optional[dict[str, Any]]:
    holds = ([state["hard"]] if state["hard"] else []) + state["soft"]
    return next((item for item in holds if item["label"] == label), None)


def _hold_heartbeat_running(entry: Optional[dict[str, Any]], hold: dict[str, Any]) -> bool:
    return (
        entry is not None
        and entry.get("stopped_at") is None
        and float(entry["hold_acquired_at"]) == float(hold["acquired_at"])
        and _pid_alive(int(entry["pid"]))
    )


def hold_heartbeat_entry(label: str) -> Optional[dict[str, Any]]:
    """The recorded heartbeat for ``label``, running or last stopped."""
    with locked_state() as (path, _state):
        return _load_hold_heartbeats(path.parent)["heartbeats"].get(label)


def _hold_heartbeat_precheck(
    label: str, interval: int,
) -> tuple[Optional[bool], str, Optional[dict[str, Any]]]:
    """``(None, "", hold)`` to proceed, or a final ``(ok, detail, None)``."""
    if interval < 1 or interval > MAX_LEASE_SECONDS:
        return False, f"heartbeat interval must be 1..{MAX_LEASE_SECONDS} seconds", None
    if not label or label == MANUAL_LABEL:
        return False, "manual hold has no heartbeat", None
    with locked_state() as (path, state):
        hold = _find_hold(state, label)
        if hold is None:
            return False, "hold not found; acquire it before starting its heartbeat", None
        if interval >= int(hold["lease_seconds"]):
            return False, (
                f"heartbeat interval {interval}s must be shorter than the hold's "
                f"lease of {hold['lease_seconds']}s"
            ), None
        entry = _load_hold_heartbeats(path.parent)["heartbeats"].get(label)
        if _hold_heartbeat_running(entry, hold):
            return True, (
                f"heartbeat for {label} already runs as pid {entry['pid']}; "
                "no second heartbeat started"
            ), None
        return None, "", dict(hold)


def _record_hold_heartbeat_stop(label: str, pid: int, reason: str) -> None:
    with locked_state() as (path, _state):
        root = path.parent
        data = _load_hold_heartbeats(root)
        entry = data["heartbeats"].get(label)
        if entry is None or entry["pid"] != pid:
            return
        entry["stopped_at"] = _now()
        entry["stop_reason"] = reason
        _write_json(hold_heartbeats_path(root), data)
    _log("hold-heartbeat", label, "STOPPED", reason)


def hold_heartbeat(
    label: str,
    interval: int,
    *,
    owner_pid: int,
    adapter: Optional[Adapter] = None,
    policy: Optional[dict[str, Any]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    max_beats: Optional[int] = None,
) -> tuple[bool, str]:
    """Renew ``label``'s hold every ``interval`` seconds while ``owner_pid`` lives.

    Stops, recording why, when the hold is released or replaced, when the
    owner is gone, when another heartbeat has taken the label over, or on a
    refused renewal (YIELD_HEAVY, DRAIN_HEAVY): the heartbeat then stops
    renewing so the hold lapses, and leaves stopping the work to its owner.
    Like the master heartbeat it sleeps in short wall-clock slices, so a host
    sleep delays a renewal by at most one slice after waking.
    """
    if isinstance(owner_pid, bool) or not isinstance(owner_pid, int) or owner_pid < 1:
        return False, "heartbeat owner pid must be a positive integer"
    try:
        verdict, detail, hold = _hold_heartbeat_precheck(label, interval)
    except SemaphoreError as exc:
        return False, str(exc)
    if verdict is not None or hold is None:
        return bool(verdict), detail
    selected = adapter or get_adapter()
    me = os.getpid()
    acquired_at = float(hold["acquired_at"])
    lease = int(hold["lease_seconds"])
    with locked_state() as (path, state):
        # Claim under the mutex: a concurrent starter that got here first owns it.
        current = _find_hold(state, label)
        if current is None or float(current["acquired_at"]) != acquired_at:
            return False, "hold not found; it was released before its heartbeat started"
        root = path.parent
        data = _load_hold_heartbeats(root)
        entry = data["heartbeats"].get(label)
        if _hold_heartbeat_running(entry, current) and entry["pid"] != me:
            return True, (
                f"heartbeat for {label} already runs as pid {entry['pid']}; "
                "no second heartbeat started"
            )
        data["heartbeats"][label] = {
            "pid": me, "owner_pid": owner_pid, "hold_acquired_at": acquired_at,
            "interval": interval, "started_at": _now(), "beats": 0,
            "renewed_at": None, "stopped_at": None, "stop_reason": None,
        }
        _write_json(hold_heartbeats_path(root), data)
    _log("hold-heartbeat", label, "OK",
         f"pid {me} renews every {interval}s (lease={lease}) while owner pid {owner_pid} lives")
    beats = 0
    last = clock()

    def stopped(ok: bool, reason: str) -> tuple[bool, str]:
        text = f"heartbeat stopped after {beats} renewal(s): {reason}"
        try:
            _record_hold_heartbeat_stop(label, me, reason)
        except (OSError, SemaphoreError):
            pass
        return ok, text

    while True:
        try:
            with locked_state() as (path, state):
                current = _find_hold(state, label)
                entry = _load_hold_heartbeats(path.parent)["heartbeats"].get(label)
        except SemaphoreError as exc:
            return stopped(False, f"state unreadable: {exc}")
        if entry is None or entry["pid"] != me:
            return True, f"heartbeat stopped after {beats} renewal(s): another heartbeat owns {label}"
        if current is None:
            return stopped(True, "the hold was released")
        if float(current["acquired_at"]) != acquired_at:
            return stopped(True, "the hold was released and acquired again")
        if not _pid_alive(owner_pid):
            return stopped(True, f"the owning client pid {owner_pid} is gone; the hold will lapse")
        now = clock()
        if now - last >= interval:
            ok, detail = renew(label, lease, adapter=selected, policy=policy, acquired_at=acquired_at)
            if not ok:
                first = detail.splitlines()[0] if detail else "renewal refused"
                return stopped(False, f"renewal refused, renewing stopped: {first}")
            beats += 1
            last = now
            try:
                with locked_state() as (path, _state):
                    data = _load_hold_heartbeats(path.parent)
                    entry = data["heartbeats"].get(label)
                    if entry is not None and entry["pid"] == me:
                        entry["beats"] = beats
                        entry["renewed_at"] = _now()
                        _write_json(hold_heartbeats_path(path.parent), data)
            except (OSError, SemaphoreError):
                pass
            if max_beats is not None and beats >= max_beats:
                return stopped(True, "beat limit reached")
        remaining = interval - (clock() - last)
        sleep(max(1.0, min(float(HEARTBEAT_SLICE_SECONDS), remaining)))


def hold_heartbeat_owner(adapter: Optional[Adapter] = None) -> tuple[Optional[int], str]:
    """The agent client above this invocation, which a hold heartbeat outlives never."""
    pid, _family, found = _client_process(adapter or get_adapter())
    return pid, found


def hold_heartbeat_detached(
    label: str,
    interval: int,
    owner_pid: int,
    *,
    claim_seconds: float = HOLD_HEARTBEAT_CLAIM_SECONDS,
    poll: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    """Start ``hold_heartbeat`` in its own process session and confirm its claim.

    The child runs ``renew LABEL --heartbeat SECS --owner-pid PID`` through the
    canonical launcher and logs to ``hold-heartbeat.log`` beside the holds.
    Returns once the child has recorded itself as the label's heartbeat, or
    with the child's own verdict if it exits first.
    """
    try:
        verdict, detail, _hold = _hold_heartbeat_precheck(label, interval)
    except SemaphoreError as exc:
        return False, str(exc)
    if verdict is not None:
        return verdict, detail
    root = state_root()
    launcher = canonical_creme_root() / NEUTRAL_STATE_RELATIVE.parent / "semaphore"
    log = root / HOLD_HEARTBEAT_LOG_NAME
    log_fd: Optional[int] = None
    try:
        log_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(log_fd, 0o600)
        process = subprocess.Popen(
            [
                sys.executable, str(launcher), "renew", label,
                "--heartbeat", str(interval), "--owner-pid", str(owner_pid),
            ],
            stdin=subprocess.DEVNULL, stdout=log_fd, stderr=log_fd,
            start_new_session=True, close_fds=True, env=os.environ.copy(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = f"could not start detached heartbeat: {exc}"
        _log("hold-heartbeat", label, "REFUSED", detail)
        return False, detail
    finally:
        if log_fd is not None:
            os.close(log_fd)
    deadline = time.monotonic() + claim_seconds
    while True:
        entry = hold_heartbeat_entry(label)
        if entry is not None and entry["pid"] == process.pid and entry.get("stopped_at") is None:
            return True, (
                f"heartbeat detached as pid {process.pid}, renewing {label} every {interval}s "
                f"while client pid {owner_pid} lives; log: {log}"
            )
        code = process.poll()
        if code is not None:
            if entry is not None and entry["pid"] != process.pid and entry.get("stopped_at") is None:
                return True, f"heartbeat for {label} already runs as pid {entry['pid']}; no second heartbeat started"
            reason = (entry or {}).get("stop_reason") if (entry or {}).get("pid") == process.pid else None
            return False, (
                f"detached heartbeat exited with status {code} before renewing"
                + (f": {reason}" if reason else f"; see {log}")
            )
        if time.monotonic() >= deadline:
            return False, (
                f"detached heartbeat pid {process.pid} has not claimed {label} after "
                f"{claim_seconds:.0f}s; see {log} and renew manually until it does"
            )
        poll(0.05)
