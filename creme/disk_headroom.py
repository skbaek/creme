"""Free-space headroom and a latched stop for the WSL backing volume.

On WSL2 the distro's virtual disk grows monotonically inside a VHDX file that
lives on a Windows drive.  Linux `statvfs` on `/` reports the virtual disk, so
it can show plenty of space while the host drive underneath is nearly full.
The host drives are therefore measured too, from `disk.host_mounts` in the
host profile.  A configured mount that is absent or unreadable is never
skipped: the verdict becomes UNKNOWN, which enforcement treats as a refusal.

Keep the Linux filesystem and backing volume as independent constraints.
Neither filesystem's free space can be used to satisfy the other's floor.
"""

from __future__ import annotations

import json
import os
import platform
import stat
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .profile import DEFAULT_RELATIVE_PROFILE, disk_settings, load

GIB = 1024 ** 3
OK = "OK"
LOW = "LOW"
UNKNOWN = "UNKNOWN"
STOPPED = "STOPPED"
POLL_SECONDS = 2.0
MOUNT_TIMEOUT_SECONDS = 3.0
WARN_ABOVE_FLOOR_GIB = 10
RELATIVE_STOP = Path(".creme/disk-stop.json")
PROFILE_STATUSES_WITH_SETTINGS = {"VALID", "LIMITED", "STALE", "MISSING"}
_mount_lock = threading.Lock()
_mount_reads: dict[str, tuple[threading.Event, list[tuple[Optional[int], Optional[str]]]]] = {}


def _unknown(creme_root: str, detail: str) -> dict[str, Any]:
    return {
        "verdict": UNKNOWN,
        "free_gib": None,
        "free_bytes": None,
        "binding_path": None,
        "per_path": {},
        "floor_gib": None,
        "host_mounts": [],
        "profile": "INVALID",
        "detail": detail,
        "creme_root": creme_root,
    }


def is_wsl() -> bool:
    return platform.system() == "Linux" and "microsoft" in platform.release().lower()


def _measure(path: str, *, mount: bool) -> tuple[Optional[int], Optional[str]]:
    try:
        if mount and not os.path.ismount(path):
            # An empty mountpoint would report free space on the wrong volume.
            return None, "configured host mount is not mounted"
        filesystem = os.statvfs(path)
        return filesystem.f_bavail * filesystem.f_frsize, None
    except OSError as exc:
        return None, f"could not measure filesystem: {exc.strerror or exc}"


def _measure_host_mount(path: str) -> tuple[Optional[int], Optional[str]]:
    # A stuck Windows share must not block the watchdog. Reuse an outstanding
    # request, so a hung mount cannot create a new thread on every poll.
    with _mount_lock:
        request = _mount_reads.get(path)
        if request is None:
            done = threading.Event()
            result: list[tuple[Optional[int], Optional[str]]] = []
            request = _mount_reads[path] = done, result

            def measure() -> None:
                try:
                    result.append(_measure(path, mount=True))
                finally:
                    done.set()

            threading.Thread(target=measure, daemon=True).start()
    done, result = request
    if not done.wait(MOUNT_TIMEOUT_SECONDS):
        return None, "host mount measurement timed out"
    with _mount_lock:
        if _mount_reads.get(path) is request:
            del _mount_reads[path]
    return result[0] if result else (None, "host mount measurement failed")


def headroom(creme_root: Path, profile_path: Optional[Path] = None) -> dict[str, Any]:
    """Minimum free GiB over the Creme root's filesystem and each host mount.

    ``profile_path`` defaults to the canonical host profile beneath
    ``creme_root``.  The returned ``verdict`` is OK, LOW (binding free space is
    below the floor), or UNKNOWN (a host mount is missing or unreadable, or the
    profile is invalid).
    """
    root = Path(creme_root).expanduser().resolve()
    checked = load(profile_path or root / DEFAULT_RELATIVE_PROFILE)
    if checked.status not in PROFILE_STATUSES_WITH_SETTINGS:
        return _unknown(str(root), f"host profile is {checked.status.lower()} ({checked.detail}); disk settings cannot be read")
    mounts, floor = disk_settings(checked.profile)
    wsl = is_wsl()
    if wsl and not mounts:
        return _unknown(str(root), "WSL backing volume is unconfigured; set disk.host_mounts in the host profile")

    per_path: dict[str, dict[str, Any]] = {}
    readable: dict[str, int] = {}
    for index, path in enumerate([str(root), *mounts]):
        free, error = _measure_host_mount(path) if wsl and index else _measure(path, mount=index > 0)
        per_path[path] = {
            "free_gib": None if free is None else round(free / GIB, 2),
            "error": error,
        }

        if free is not None:
            readable[path] = free
    binding = min(readable, key=readable.__getitem__) if readable else None
    free_bytes = readable[binding] if binding is not None else None
    free_gib = free_bytes / GIB if free_bytes is not None else None
    errors = {path: entry["error"] for path, entry in per_path.items() if entry["error"]}
    if errors:
        verdict = UNKNOWN
        detail = "; ".join(f"{path}: {error}" for path, error in errors.items())
    elif free_bytes is not None and free_bytes < floor * GIB:
        verdict = LOW
        detail = f"binding path {binding} has {free_gib:.2f} GiB free, below the {floor} GiB floor"
    else:
        verdict = OK
        detail = f"binding path {binding} has {free_gib:.2f} GiB free; floor {floor} GiB"
    return {
        "verdict": verdict,
        "free_gib": round(free_gib, 2) if free_gib is not None else None,
        "free_bytes": free_bytes,
        "binding_path": binding,
        "per_path": per_path,
        "floor_gib": floor,
        "host_mounts": list(mounts),
        "profile": checked.status,
        "detail": detail,
        "creme_root": str(root),
    }


def read_stop(root: Path) -> Optional[str]:
    path = root / RELATIVE_STOP
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("stop record is not a regular file")
        with path.open(encoding="utf-8") as stream:
            record = json.loads(stream.read(4096))
        reason = record["detail"]
        if not isinstance(reason, str) or not reason:
            raise ValueError("stop reason is missing")
        return reason
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"cannot read disk stop record: {exc}"


def _latch(root: Path, reason: str) -> None:
    path = root / RELATIVE_STOP
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as stream:
        json.dump({"time": datetime.now(timezone.utc).isoformat(), "detail": reason}, stream)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, path)
        except FileExistsError:
            return
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def current(root: Path, *, latch: bool = False) -> dict[str, Any]:
    reading = dict(headroom(root))
    stopped = read_stop(root)
    if reading["verdict"] in {LOW, UNKNOWN} and latch and stopped is None:
        if reading["host_mounts"] or is_wsl():
            try:
                _latch(root, reading["detail"])
                stopped = read_stop(root)
            except OSError as exc:
                reading["detail"] += f"; could not persist stop: {exc}"
    reading["latched_stop"] = stopped
    if reading["verdict"] == OK and stopped:
        reading["verdict"] = STOPPED
        reading["detail"] = f"disk stop remains latched: {stopped}; review and acknowledge before resuming"
    return reading


def alert_level(reading: dict[str, Any]) -> str:
    verdict = reading["verdict"]
    if verdict == OK and reading["host_mounts"] and (
        reading["free_bytes"] < (reading["floor_gib"] + WARN_ABOVE_FLOOR_GIB) * GIB
    ):
        return "WARNING"
    return verdict


def acknowledge(root: Path) -> dict[str, Any]:
    """Clear a recorded stop only with a fresh, healthy measurement."""
    reading = headroom(root)
    if reading["verdict"] == OK:
        (root / RELATIVE_STOP).unlink(missing_ok=True)
    return reading


def inventory(root: Path) -> dict[str, Any]:
    """Read allocated sizes of managed work and runtime directories."""
    checked = load(root / DEFAULT_RELATIVE_PROFILE)
    if checked.profile is None:
        raise OSError(f"cannot read workspace profile: {checked.detail}")
    workspace = checked.profile["workspace"]
    parent = Path(workspace["root"]).expanduser()
    paths = [root / ".creme", root / ".worktrees"]
    for name in ("jaune", "blanc", "goal_store"):
        if workspace.get(name):
            paths.append(parent / workspace[name] / ".worktrees")
    folders = [str(path) for path in paths if path.is_dir() and not path.is_symlink()]
    if not folders:
        return {"locations": [], "detail": "no managed work or runtime directories"}
    try:
        result = subprocess.run(
            ["du", "-x", "-k", "-d", "1", *folders],
            capture_output=True, text=True, check=True, timeout=180,
        )
    except subprocess.SubprocessError as exc:
        raise OSError(f"managed disk inventory failed: {exc}") from exc
    rows = []
    for line in result.stdout.splitlines():
        size, sep, path = line.partition("\t")
        if sep and size.strip().isdigit():
            rows.append({"path": path, "allocated_bytes": int(size) * 1024, "total": path in folders})
    return {"locations": sorted(rows, key=lambda row: row["allocated_bytes"], reverse=True)}


def tree_bytes(source: Path) -> int:
    """Bytes a copy of ``source`` would write: every entry's size, no symlink following.

    Raises OSError when the tree cannot be walked, so the caller refuses rather
    than guessing.
    """
    total = 0

    def fail(exc: OSError) -> None:
        raise exc

    for directory, names, files in os.walk(source, onerror=fail, followlinks=False):
        for name in names + files:
            status = os.lstat(os.path.join(directory, name))
            if not stat.S_ISDIR(status.st_mode):
                total += status.st_size
    return total


def assess(reading: dict[str, Any], needed_bytes: int = 0) -> dict[str, Any]:
    """Judge a reading against a floor after a planned write of ``needed_bytes``.

    The projection subtracts the write from the binding (least-free) path, which
    is conservative: the destination may sit on any measured filesystem.  An
    UNKNOWN reading never allows a write.
    """
    needed_gib = needed_bytes / GIB
    result: dict[str, Any] = {
        "verdict": reading["verdict"],
        "binding_path": reading["binding_path"],
        "free_gib": reading["free_gib"],
        "floor_gib": reading["floor_gib"],
        "needed_gib": round(needed_gib, 2),
        "projected_free_gib": None,
        "per_path": reading["per_path"],
        "allowed": False,
    }
    if reading["verdict"] in {UNKNOWN, STOPPED}:
        result["detail"] = f"disk headroom {reading['verdict']}: {reading['detail']}"
        return result
    free_bytes = reading.get("free_bytes")
    if free_bytes is None:  # callers supplying a display-only reading
        free_bytes = round(reading["free_gib"] * GIB)
    projected_bytes = free_bytes - needed_bytes
    projected = projected_bytes / GIB
    result["projected_free_gib"] = round(projected, 2)
    if reading["verdict"] == LOW or projected_bytes < reading["floor_gib"] * GIB:
        result["verdict"] = LOW
        if needed_bytes:
            result["detail"] = (
                f"disk headroom LOW: binding path {reading['binding_path']} has "
                f"{reading['free_gib']:.2f} GiB free; a {needed_gib:.2f} GiB copy projects "
                f"{projected:.2f} GiB, below the {reading['floor_gib']} GiB floor"
            )
        else:
            result["detail"] = (
                f"disk headroom LOW: binding path {reading['binding_path']} has "
                f"{reading['free_gib']:.2f} GiB free, below the {reading['floor_gib']} GiB floor"
            )
        return result
    result["allowed"] = True
    result["detail"] = reading["detail"]
    return result


def describe(reading: dict[str, Any]) -> str:
    """One line for doctor: every path's free GiB, the binding one, and the floor."""
    parts = []
    for path, entry in reading["per_path"].items():
        if entry["error"]:
            parts.append(f"{path} unreadable ({entry['error']})")
        else:
            parts.append(f"{path} {entry['free_gib']:.2f} GiB free")
    if not parts:
        return "no readable path"
    binding = reading["binding_path"] or "none"
    return f"{'; '.join(parts)}; binding {binding}; floor {reading['floor_gib']} GiB"


def guard_build(creme_root: Optional[Path] = None, *, needed_bytes: int = 0) -> Optional[str]:
    """The refusal text for disk-writing work, or None when it may run."""
    from . import semaphore

    root = creme_root or semaphore.canonical_creme_root()
    verdict = assess(current(root, latch=True), needed_bytes)
    if verdict["allowed"]:
        return None
    return verdict["detail"]
