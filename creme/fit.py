"""Model and effort selection: one shared live table, one journal and one
assessment per agent.

The live table (``config/live-models.json``, tracked in Creme) says which
models exist now and which efforts each takes.  Each agent (the client that
holds the master lease: claude, codex or antigravity) keeps, in the goal
store under ``model-fit/``, a journal of the dispatches it made in the last
``WINDOW_DAYS`` days and a short assessment it writes for itself.  The
writing agent is always read from the master lease, never from an argument,
so this tool cannot write another agent's journal or assessment.
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

AGENTS = ("claude", "codex", "antigravity")
VERDICTS = ("clean", "repaired", "redone", "failed")
FELT = ("easy", "fitting", "strained")
TASKS = {
    "recon": "read-only fact-finding",
    "design": "statements, interfaces, architecture",
    "proof": "a new Lean proof",
    "proof-repair": "repairing or diagnosing an existing proof",
    "code": "non-Lean code with tests",
    "mechanical": "mechanical edits, controls, gate runs",
    "docs": "documents",
    "review": "hostile review or audit",
}
WINDOW_DAYS = 30
ASSESSMENT_MAX_BYTES = 8000
LIVE_TABLE = Path("config") / "live-models.json"
_TIME = "%Y-%m-%dT%H:%M:%SZ"


class FitError(RuntimeError):
    pass


# ---------------------------------------------------------------- live table

def load_live(creme_root: Path) -> list[dict[str, Any]]:
    path = creme_root / LIVE_TABLE
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["models"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise FitError(f"live table {path} is unreadable: {exc}") from exc
    seen = set()
    for row in rows:
        key = (row.get("harness"), row.get("model"))
        efforts = row.get("efforts")
        if (not all(isinstance(part, str) and part for part in key) or key in seen
                or not isinstance(row.get("name"), str)
                or not isinstance(efforts, list) or not efforts
                or not all(isinstance(effort, str) for effort in efforts)):
            raise FitError(f"live table {path}: bad or duplicate row {row!r}")
        seen.add(key)
    return rows


def find_model(rows: list[dict[str, Any]], harness: str, text: str) -> dict[str, Any]:
    wanted = text.strip().lower()
    mine = [row for row in rows if row["harness"] == harness]
    if not mine:
        raise FitError(f"the live table has no harness {harness!r}; it has "
                       f"{', '.join(sorted({row['harness'] for row in rows}))}")
    for row in mine:
        if wanted in {row["model"].lower(), row["name"].lower(), str(row.get("alias", "")).lower()} - {""}:
            return row
    for row in mine:
        if wanted in {old.lower() for old in row.get("replaces", [])}:
            raise FitError(f"{text} is retired; the live model is {row['name']} ({row['model']})")
    raise FitError(f"{text!r} is not a live {harness} model; live: "
                   f"{', '.join(row['model'] for row in mine)}")


def render_live(rows: list[dict[str, Any]], harness: Optional[str] = None) -> str:
    lines = []
    for row in rows:
        if harness and row["harness"] != harness:
            continue
        extra = [row[key] for key in ("tier", "note") if row.get(key)]
        if row.get("replaces"):
            extra.append("replaces " + ", ".join(row["replaces"]))
        lines.append(f"{row['harness']:<13}{row['model']:<20}{' '.join(row['efforts']):<28}"
                     f"{row['name']}" + (f"  ({'; '.join(extra)})" if extra else ""))
    return "\n".join(lines)


# ------------------------------------------------------------------- storage

def journal_path(fit_dir: Path, agent: str, host: str) -> Path:
    return fit_dir / "journal" / f"{agent}-{host}.jsonl"


def assessment_path(fit_dir: Path, agent: str) -> Path:
    return fit_dir / "assessments" / f"{agent}.md"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _recent(entries: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    cutoff = (now - timedelta(days=WINDOW_DAYS)).strftime(_TIME)
    return [entry for entry in entries if entry.get("at", "") >= cutoff]


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_journal(fit_dir: Path, agent: str, now: datetime) -> list[dict[str, Any]]:
    """The agent's dispatches in the window, from every host's file."""
    entries: list[dict[str, Any]] = []
    for path in sorted((fit_dir / "journal").glob(f"{agent}-*.jsonl")):
        entries.extend(_read(path))
    return sorted(_recent(entries, now), key=lambda entry: entry["at"])


# -------------------------------------------------------------------- writes

def normalize_agent(client: Optional[str]) -> str:
    name = (client or "").strip().lower()
    name = {"claude-code": "claude", "agy": "antigravity"}.get(name, name)
    if name not in AGENTS:
        raise FitError(f"the master lease names client {client!r}; expected one of {', '.join(AGENTS)}")
    return name


def log(fit_dir: Path, rows: list[dict[str, Any]], *, agent: str, host: str, now: datetime,
        model: str, effort: str, task: str, verdict: str, harness: Optional[str] = None,
        trial: bool = False, goal: str = "", tokens: Optional[int] = None,
        minutes: Optional[float] = None, felt: str = "", note: str = "") -> dict[str, Any]:
    """Append one returned dispatch to this agent's journal on this host."""
    harness = harness or agent
    row = find_model(rows, harness, model)
    if effort not in row["efforts"]:
        raise FitError(f"{row['name']} takes efforts {', '.join(row['efforts'])}, not {effort!r}")
    if task not in TASKS:
        raise FitError(f"unknown task kind {task!r}; kinds: {', '.join(TASKS)}")
    if verdict not in VERDICTS:
        raise FitError(f"unknown verdict {verdict!r}; verdicts: {', '.join(VERDICTS)}")
    if felt and felt not in FELT:
        raise FitError(f"unknown --felt {felt!r}; values: {', '.join(FELT)}")
    note = " ".join(note.split())
    if verdict != "clean" and not note:
        raise FitError("a result that was not clean needs --note saying what went wrong")
    entry: dict[str, Any] = {
        "at": now.strftime(_TIME), "agent": agent, "host": host, "harness": harness,
        "model": row["model"], "effort": effort, "task": task, "verdict": verdict,
    }
    for key, value in (("trial", trial), ("goal", goal), ("tokens", tokens),
                       ("minutes", minutes), ("felt", felt), ("note", note)):
        if value not in (None, "", False):
            entry[key] = value
    path = journal_path(fit_dir, agent, host)
    kept = _recent(_read(path), now) + [entry]
    _write(path, "".join(json.dumps(item, sort_keys=True) + "\n" for item in kept))
    return entry


def assess(fit_dir: Path, agent: str, text: str) -> Path:
    """Replace this agent's assessment with ``text``."""
    if not text.strip():
        raise FitError("the assessment is empty")
    size = len(text.encode("utf-8"))
    if size > ASSESSMENT_MAX_BYTES:
        raise FitError(f"the assessment is {size} bytes; the limit is {ASSESSMENT_MAX_BYTES}. "
                       "Replace old judgments instead of appending to them.")
    path = assessment_path(fit_dir, agent)
    _write(path, text.rstrip("\n") + "\n")
    return path


# ---------------------------------------------------------------------- read

def _median(values: list[float]) -> Optional[float]:
    return statistics.median(values) if values else None


def digest(entries: list[dict[str, Any]], rows: list[dict[str, Any]], agent: str,
           task: Optional[str] = None) -> str:
    """What each setting did in the window, by task kind, and what is untried."""
    live = {(row["harness"], row["model"]): row for row in rows}
    lines = []
    if task:
        entries = [entry for entry in entries if entry["task"] == task]
    hosts: dict[str, int] = {}
    for entry in entries:
        hosts[entry["host"]] = hosts.get(entry["host"], 0) + 1
    where = ", ".join(f"{host} {count}" for host, count in sorted(hosts.items()))
    lines.append(f"{agent}: {len(entries)} dispatches in the last {WINDOW_DAYS} days"
                 + (f" ({where})" if where else ""))
    for kind in TASKS:
        cells: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for entry in entries:
            if entry["task"] == kind:
                cells.setdefault((entry["harness"], entry["model"], entry["effort"]), []).append(entry)
        if not cells:
            continue
        lines.append(f"\n{kind}")
        for (harness, model, effort), group in sorted(cells.items(), key=lambda item: -len(item[1])):
            row = live.get((harness, model))
            label = f"{(row.get('alias') if row else None) or model}/{effort}"
            if harness != agent:
                label = f"{harness}:{label} (pseudo-subagent)"
            if row is None:
                label += " (retired)"
            counts = " ".join(f"{verdict} {sum(entry['verdict'] == verdict for entry in group)}"
                              for verdict in VERDICTS
                              if any(entry["verdict"] == verdict for entry in group))
            parts = [f"n={len(group)}", counts]
            trials = sum(bool(entry.get("trial")) for entry in group)
            if trials:
                parts.append(f"trials {trials}")
            tokens = _median([entry["tokens"] for entry in group if entry.get("tokens")])
            minutes = _median([entry["minutes"] for entry in group if entry.get("minutes")])
            if tokens:
                parts.append(f"median {tokens / 1000:.0f}k tokens")
            if minutes:
                parts.append(f"median {minutes:.0f} min")
            felt = [entry["felt"] for entry in group if entry.get("felt")]
            if felt:
                parts.append("felt " + " ".join(f"{value} {felt.count(value)}"
                                                for value in FELT if value in felt))
            lines.append(f"  {label:<28}{'  '.join(parts)}")
            noted = [entry for entry in group if entry.get("note")]
            for entry in (noted[-5:] if task else noted[-1:]):
                lines.append(f"      {entry['at'][:10]} {entry['verdict']}: {entry['note'][:200]}")
    used = {(entry["harness"], entry["model"], entry["effort"]) for entry in entries}
    untried = []
    for row in rows:
        if row["harness"] != agent:
            continue
        missing = [effort for effort in row["efforts"] if (agent, row["model"], effort) not in used]
        if missing:
            untried.append(f"  {row.get('alias') or row['model']}: {' '.join(missing)}")
    if untried:
        scope = f" for {task}" if task else ""
        lines.append(f"\nnot tried in the window{scope}\n" + "\n".join(untried))
    return "\n".join(lines)


def show(fit_dir: Path, rows: list[dict[str, Any]], agent: str, now: datetime,
         task: Optional[str] = None) -> str:
    path = assessment_path(fit_dir, agent)
    if path.is_file():
        written = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%d")
        head = f"assessment by {agent} (written {written})\n\n{path.read_text(encoding='utf-8').rstrip()}"
    else:
        head = f"{agent} has written no assessment yet"
    return f"{head}\n\n{digest(read_journal(fit_dir, agent, now), rows, agent, task)}"


# ------------------------------------------------------------------ location

def default_dir(creme_root: Path) -> Path:
    from . import semaphore
    from .profile import DEFAULT_RELATIVE_PROFILE, load as load_profile

    checked = load_profile(semaphore.canonical_creme_root(creme_root) / DEFAULT_RELATIVE_PROFILE)
    if checked.status != "VALID" or checked.profile is None:
        raise FitError(f"host profile is not VALID ({checked.status})")
    workspace = checked.profile["workspace"]
    if not workspace.get("goal_store"):
        raise FitError("no goal store is configured")
    return Path(workspace["root"]).expanduser() / workspace["goal_store"] / "model-fit"


def writing_agent() -> str:
    """The agent holding the master lease, authenticated as this invocation."""
    from . import semaphore

    renewed, detail = semaphore.master_renew()
    if not renewed:
        raise FitError(f"only the master writes its journal and assessment: {detail}")
    return normalize_agent((semaphore.master_snapshot().get("lease") or {}).get("client"))


def reading_agent() -> str:
    """The lease holder's agent for a read; no authentication is needed."""
    from . import semaphore

    return normalize_agent((semaphore.master_snapshot().get("lease") or {}).get("client"))
