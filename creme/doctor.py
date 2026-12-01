from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from . import git_urls
from .adapters import Adapter, get_adapter
from .codex_approvals import approval_checks
from .guidance import GuidanceValidation
from .guidance import default_path as default_guidance_path
from .guidance import load as load_guidance
from .host_wrappers import (
    RULES_FILENAME,
    bundle_install_issues,
    default_output_dir,
    default_rules_dir,
    render_host_wrappers,
)
from .profile import DEFAULT_RELATIVE_PROFILE, ProfileValidation, effective_policy, host_name, load
from .semaphore import canonical_creme_root


STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
    )


def _normalize_origin(url: str) -> str:
    """Display form of an origin URL (shared canonicaliser in ``git_urls``)."""
    return git_urls.display(url)


def _repo_root_from_cwd(cwd: Path) -> Optional[Path]:
    found = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    return Path(found.stdout.strip()).resolve() if found.returncode == 0 else None


def check_launch_root(creme_root: Path, cwd: Path) -> list[Check]:
    active = _repo_root_from_cwd(cwd)
    if active == creme_root:
        return [Check("launch root", STATUS_OK, str(creme_root))]
    detail = (
        f"WRONG_ROOT: active Git root is {active or '<none>'}; launch from {creme_root}. "
        "Sibling permission alone does not load Creme instructions, skills, or MCP config."
    )
    return [Check("launch root", STATUS_FAIL, detail)]


def check_profile(path: Path, adapter: Adapter) -> tuple[list[Check], ProfileValidation]:
    validated = load(path, adapter)
    if validated.status == "VALID":
        status = STATUS_OK
    elif validated.status in {"MISSING", "LIMITED"}:
        status = STATUS_WARN
    else:
        status = STATUS_FAIL
    detail = validated.detail
    if validated.status == "MISSING":
        detail += "; conservative defaults are active until `python3 -m creme init --write` is reviewed"
    return [Check("host profile", status, f"{validated.status}: {detail}")], validated


def check_host_guidance(path: Path) -> tuple[list[Check], GuidanceValidation]:
    checked = load_guidance(path)
    if checked.status == "OK":
        checks = [Check(
            "host guidance",
            STATUS_OK,
            f"{checked.detail}; read with `python3 -m creme host-guidance`",
        )]
    elif checked.status == "MISSING":
        checks = [Check("host guidance", STATUS_WARN, checked.detail)]
    else:
        checks = [Check("host guidance", STATUS_FAIL, checked.detail)]
    return checks, checked


def _tracked_top_names(repo: Path) -> set[str]:
    result = _git(repo, "ls-files")
    if result.returncode:
        return set()
    return {line.split("/", 1)[0] for line in result.stdout.splitlines() if line}


def check_sibling(name: str, repo: Path, expected_origin: str) -> list[Check]:
    checks: list[Check] = []
    if not repo.is_dir():
        return [Check(f"{name}: repository", STATUS_FAIL, f"missing: {repo}")]
    git_probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    if git_probe.returncode or git_probe.stdout.strip() != "true":
        return [Check(f"{name}: repository", STATUS_FAIL, f"not a Git worktree: {repo}")]
    checks.append(Check(f"{name}: repository", STATUS_OK, str(repo)))
    access = []
    if os.access(repo, os.R_OK):
        access.append("read")
    if os.access(repo, os.W_OK):
        access.append("write")
    status = STATUS_OK if {"read", "write"}.issubset(access) else STATUS_FAIL
    checks.append(Check(f"{name}: access", status, "/".join(access) or "none"))
    origin = _git(repo, "remote", "get-url", "origin")
    if origin.returncode:
        checks.append(Check(f"{name}: origin", STATUS_WARN, "origin remote is absent"))
    else:
        normalized = _normalize_origin(origin.stdout)
        checks.append(Check(
            f"{name}: origin",
            STATUS_OK if normalized == expected_origin else STATUS_FAIL,
            normalized,
        ))
    agent_names = {"AGENTS.md", "CLAUDE.md", ".agents", ".codex", ".claude", ".mcp.json"}
    found = sorted(_tracked_top_names(repo).intersection(agent_names))
    checks.append(Check(
        f"{name}: standalone agent boundary",
        STATUS_FAIL if found else STATUS_OK,
        f"unexpected tracked agent surfaces: {found}" if found else "no tracked Creme/client surfaces",
    ))
    return checks


def _extract_pin(text: str) -> Optional[str]:
    match = re.search(r"lean-lsp-mcp==([0-9][0-9.]*)", text)
    return match.group(1) if match else None


def _load_mcp_surface(path: Path) -> dict[str, Any]:
    """Parse the one MCP entry we own instead of accepting stray text tokens."""
    if path.suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        server = payload["mcpServers"]["lean-lsp-mcp"]
        if not isinstance(server, dict):
            raise ValueError("lean-lsp-mcp entry is not an object")
        return server

    section: Optional[str] = None
    values: dict[str, dict[str, Any]] = {"server": {}, "env": {}}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1]
            section = {
                "mcp_servers.lean-lsp-mcp": "server",
                "mcp_servers.lean-lsp-mcp.env": "env",
            }.get(header)
            continue
        if section is None or "=" not in line:
            continue
        key, encoded = (piece.strip() for piece in line.split("=", 1))
        if key not in {"command", "args", "LEAN_MCP_DISABLED_TOOLS", "LEAN_LSP_MAX_OPEN_FILES", "LEAN_LSP_TEST_MODE"}:
            continue
        try:
            values[section][key] = json.loads(encoded)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid TOML value for {key}: {exc}") from exc
    return {**values["server"], "env": values["env"]}


def check_goal_store(workspace: Path, profile: Optional[dict[str, Any]]) -> list[Check]:
    """Report the configured goal store and validate master-state privacy.

    The store is optional and never a runtime dependency.  When it is named,
    the master role keeps host-local durable state under ``master/`` there.
    If the store is a Git worktree, that entire runtime directory must be
    ignored and untracked; reusable protocol and any templates belong in Creme.
    """
    name = (profile or {}).get("workspace", {}).get("goal_store") if profile else None
    if not name:
        return [Check(
            "goal store",
            STATUS_OK,
            "not configured (optional; persistent master state unavailable; "
            "set with `init --goal-store NAME`)",
        )]
    store = (workspace / name).resolve()
    if not store.is_dir():
        return [Check("goal store", STATUS_FAIL, f"configured but missing: {store}")]

    master = store / "master"
    boards = (master / "board.json", master / "board.md")
    present = any(board.is_file() for board in boards)
    state = f"master state {'present' if present else 'absent'}: {master}"
    git_probe = _git(store, "rev-parse", "--is-inside-work-tree")
    if git_probe.returncode or git_probe.stdout.strip() != "true":
        return [Check("goal store", STATUS_OK, f"{store} ({state}; not a Git worktree)")]

    tracked = _git(store, "ls-files", "--", "master")
    if tracked.returncode:
        return [Check(
            "goal store",
            STATUS_FAIL,
            f"{store} ({state}; could not inspect tracked master state: {tracked.stderr.strip()})",
        )]
    tracked_paths = [line for line in tracked.stdout.splitlines() if line]
    if tracked_paths:
        preview = tracked_paths[:5]
        suffix = " ..." if len(tracked_paths) > len(preview) else ""
        return [Check(
            "goal store",
            STATUS_FAIL,
            f"{store} ({state}; master/ is Git-tracked: {preview}{suffix}; "
            "remove it from the index without deleting the local files)",
        )]

    ignored = _git(
        store,
        "check-ignore",
        "-q",
        "--no-index",
        "--",
        "master/.creme-ignore-probe",
    )
    if ignored.returncode:
        return [Check(
            "goal store",
            STATUS_FAIL,
            f"{store} ({state}; master/ is not ignored; add `/master/` to the "
            "goal store's .gitignore before creating runtime state)",
        )]

    detail = f"{store} ({state}; master/ is ignored and untracked)"
    if (store / "master-archive").exists():
        # The archive of retired legacy-migration nodes is as private as the
        # record it came from.
        archive_tracked = _git(store, "ls-files", "--", "master-archive")
        archive_ignored = _git(
            store,
            "check-ignore",
            "-q",
            "--no-index",
            "--",
            "master-archive/.creme-ignore-probe",
        )
        if archive_tracked.returncode or archive_tracked.stdout.strip() or archive_ignored.returncode:
            return [Check(
                "goal store",
                STATUS_FAIL,
                f"{store} ({state}; master-archive/ must be ignored and untracked; "
                "add `/master-archive/` to the goal store's .gitignore)",
            )]
        detail = f"{store} ({state}; master/ and master-archive/ are ignored and untracked)"
        staging = sorted(
            path.name
            for path in (store / "master-archive").iterdir()
            if path.name.startswith(".staging-")
        ) if (store / "master-archive").is_dir() else []
        if staging:
            return [Check(
                "goal store",
                STATUS_WARN,
                f"{detail[:-1]}; interrupted retirement staging remains: {staging[:3]}; "
                "rerun `master retire-migration --apply` to remove it)",
            )]
    return [Check("goal store", STATUS_OK, detail)]


def check_client_surface(root: Path) -> list[Check]:
    checks: list[Check] = []
    versions_path = root / "scripts" / "versions.json"
    try:
        versions = json.loads(versions_path.read_text(encoding="utf-8"))
        expected_pin = versions["lean_lsp_mcp"]
    except (OSError, json.JSONDecodeError, KeyError) as exc:
        return [Check("client surface", STATUS_FAIL, f"invalid versions manifest: {exc}")]
    surfaces = [
        root / ".codex" / "config.toml",
        root / ".mcp.json",
        root / ".agents" / "mcp_config.json",
    ]
    pins: dict[str, Optional[str]] = {}
    configs: dict[str, dict[str, Any]] = {}
    parse_errors: dict[str, str] = {}
    for surface in surfaces:
        relative = str(surface.relative_to(root))
        try:
            config = _load_mcp_surface(surface)
            configs[relative] = config
            args = config.get("args")
            pins[relative] = _extract_pin(" ".join(args)) if isinstance(args, list) and all(isinstance(arg, str) for arg in args) else None
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            configs[relative] = {}
            pins[relative] = None
            parse_errors[relative] = str(exc)
    mismatches = {path: pin for path, pin in pins.items() if pin != expected_pin}
    checks.append(Check(
        "client: MCP pin",
        STATUS_FAIL if mismatches else STATUS_OK,
        f"expected {expected_pin}; mismatches={mismatches}" if mismatches else f"all shims pin {expected_pin}",
    ))
    expected_args = ["-m", "creme", "lean-mcp", "--", "uvx", f"lean-lsp-mcp=={expected_pin}"]
    launcher_bad = [
        path for path, config in configs.items()
        if config.get("command") != "/usr/bin/python3" or config.get("args") != expected_args
    ]
    checks.append(Check(
        "client: guarded MCP launcher",
        STATUS_FAIL if launcher_bad else STATUS_OK,
        f"unguarded shims={launcher_bad}; parse_errors={parse_errors}" if launcher_bad else "all shims launch through Creme's Lake guard",
    ))
    try:
        from .build_ownership import trusted_uvx
        uvx_detail = str(trusted_uvx())
        uvx_status = STATUS_OK
    except (OSError, RuntimeError) as exc:
        uvx_detail = str(exc)
        uvx_status = STATUS_FAIL
    checks.append(Check("client: uvx identity", uvx_status, uvx_detail))
    required_env = {
        "LEAN_MCP_DISABLED_TOOLS": "lean_build,lean_profile_proof",
        "LEAN_LSP_MAX_OPEN_FILES": "2",
        "LEAN_LSP_TEST_MODE": "1",
    }
    env_bad: dict[str, list[str]] = {}
    for path, config in configs.items():
        env = config.get("env") if isinstance(config.get("env"), dict) else {}
        missing = [
            f"{key}={value}"
            for key, value in required_env.items()
            if env.get(key) != value
        ]
        if missing:
            env_bad[path] = missing
    checks.append(Check(
        "client: Lean build ownership",
        STATUS_FAIL if env_bad else STATUS_OK,
        f"missing or invalid settings={env_bad}" if env_bad else
        "lean_build and lean_profile_proof disabled, startup cache get suppressed, file workers capped at 2",
    ))
    claude = root / "CLAUDE.md"
    checks.append(Check(
        "client: Claude instruction shim",
        STATUS_OK if claude.is_file() and claude.read_text(encoding="utf-8").strip() == "@AGENTS.md" else STATUS_FAIL,
        "CLAUDE.md imports AGENTS.md" if claude.is_file() else "CLAUDE.md missing",
    ))
    skills = ["lean-inspector", "lean-prover"]
    missing_agents = [name for name in skills if not (root / ".agents" / "skills" / name / "SKILL.md").is_file()]
    missing_claude = [name for name in skills if not (root / ".claude" / "skills" / name / "SKILL.md").is_file()]
    checks.append(Check(
        "client: skills",
        STATUS_FAIL if missing_agents or missing_claude else STATUS_OK,
        f"missing canonical={missing_agents}, Claude={missing_claude}" if missing_agents or missing_claude else "canonical and Claude skill paths resolve",
    ))
    settings_path = root / ".claude" / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        directories = settings["permissions"]["additionalDirectories"]
        portable = directories == ["../jaune/", "../blanc/"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        portable = False
        directories = None
    checks.append(Check(
        "client: Claude sibling access",
        STATUS_OK if portable else STATUS_FAIL,
        f"relative additionalDirectories={directories!r}",
    ))
    gemini_mcp = Path.home() / ".gemini" / "config" / "mcp_config.json"
    if gemini_mcp.is_file():
        try:
            gemini_payload = json.loads(gemini_mcp.read_text(encoding="utf-8"))
            gemini_server = gemini_payload.get("mcpServers", {}).get("lean-lsp-mcp", {})
            gemini_pin = _extract_pin(" ".join(gemini_server.get("args", [])))
            gemini_ok = (
                gemini_pin == expected_pin
                and gemini_server.get("command") == "/usr/bin/python3"
                and gemini_server.get("args") == expected_args
            )
            checks.append(Check(
                "client: Antigravity global MCP",
                STATUS_OK if gemini_ok else STATUS_WARN,
                f"pinned {gemini_pin} through Creme Lake guard" if gemini_ok else f"drift or unconfigured in {gemini_mcp}",
            ))
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            checks.append(Check("client: Antigravity global MCP", STATUS_WARN, f"unreadable: {gemini_mcp}"))
    muse_settings = Path.home() / ".config" / "muse" / "settings.json"
    if muse_settings.is_file():
        try:
            muse_payload = json.loads(muse_settings.read_text(encoding="utf-8"))
            if not isinstance(muse_payload, dict):
                muse_payload = {}
            muse_servers = muse_payload.get("mcpServers")
            muse_server = muse_servers.get("lean-lsp-mcp") if isinstance(muse_servers, dict) else None
            if not isinstance(muse_server, dict):
                muse_server = {}
            if not muse_server:
                checks.append(Check(
                    "client: Muse global MCP",
                    STATUS_WARN,
                    f"lean-lsp-mcp is not configured in {muse_settings}",
                ))
            else:
                muse_args = muse_server.get("args", [])
                muse_pin = _extract_pin(" ".join(muse_args)) if isinstance(muse_args, list) and all(isinstance(arg, str) for arg in muse_args) else None
                muse_env = muse_server.get("env") if isinstance(muse_server.get("env"), dict) else {}
                muse_env_ok = all(muse_env.get(key) == value for key, value in required_env.items())
                creme_root = root.resolve()
                from .muse import creme_import_failure
                import_failure = creme_import_failure(muse_server.get("command"), muse_env, creme_root,
                                                      {**os.environ, "HOME": str(Path.home())})
                pythonpath_ok = import_failure is None
                muse_ok = (
                    muse_server.get("transport", "stdio") == "stdio"
                    and muse_pin == expected_pin
                    and muse_server.get("command") == "/usr/bin/python3"
                    and muse_server.get("args") == expected_args
                    and muse_env_ok
                    and pythonpath_ok
                )
                if muse_ok:
                    muse_detail = f"pinned {muse_pin} through Creme Lake guard"
                elif not pythonpath_ok:
                    muse_detail = (
                        f"{import_failure} (entry in {muse_settings}); Muse starts the server with the "
                        f"session workspace as cwd: set \"PYTHONPATH\": \"{creme_root}\" in the entry's env "
                        "or install a user-site .pth for it")
                else:
                    muse_detail = f"drift or unconfigured in {muse_settings}"
                checks.append(Check(
                    "client: Muse global MCP",
                    STATUS_OK if muse_ok else STATUS_WARN,
                    muse_detail,
                ))
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            checks.append(Check("client: Muse global MCP", STATUS_WARN, f"unreadable: {muse_settings}"))
    return checks


def check_muse_pseudo_subagent(root: Path, environ: Optional[dict] = None) -> list[Check]:
    """Cheap prerequisites of `creme muse` (no Muse process is started; `muse status` is the live read)."""
    from . import muse

    issues, warnings = [], []
    binary = muse.resolve_binary(environ)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        warnings.append(f"Muse binary {binary} is not an executable file")
    for relative in (muse.PREAMBLE_RELATIVE, muse.LEAN_PREAMBLE_RELATIVE):
        if not (root / relative).is_file():
            issues.append(f"{relative} missing")
    state = muse.state_root(root, environ)
    if muse.tripwire_path(state).exists():
        issues.append(f"model-pin failure tripwire present: {muse.tripwire_path(state)}")
    status = STATUS_FAIL if issues else STATUS_WARN if warnings else STATUS_OK
    detail = "; ".join(issues + warnings) if issues or warnings else f"{binary}; pin {muse.PINNED_MODEL}"
    return [Check("client: Muse pseudo-subagent", status, detail)]


def check_neutral_semaphore(root: Path) -> list[Check]:
    launcher = root / ".semaphore" / "semaphore"
    readme = root / ".semaphore" / "README.md"
    ignore = root / ".gitignore"
    issues = []
    if not launcher.is_file():
        issues.append("launcher missing")
    elif not os.access(launcher, os.X_OK):
        issues.append("launcher not executable")
    if not readme.is_file():
        issues.append("protocol documentation missing")
    try:
        ignored = "/.semaphore/state/" in ignore.read_text(encoding="utf-8").splitlines()
    except OSError:
        ignored = False
    if not ignored:
        issues.append("runtime state is not ignored")
    return [Check(
        "client: neutral semaphore",
        STATUS_FAIL if issues else STATUS_OK,
        f"invalid interface: {issues}" if issues else str(launcher),
    )]


def check_host_wrappers(
    root: Path,
    output_dir: Optional[Path] = None,
    rules_dir: Optional[Path] = None,
) -> list[Check]:
    directory = (output_dir or default_output_dir()).expanduser().absolute()
    rules_directory = (rules_dir or default_rules_dir()).expanduser().absolute()
    try:
        rendered = render_host_wrappers(root)
    except (OSError, RuntimeError, ValueError) as exc:
        return [Check(
            "client: host capability bundle",
            STATUS_FAIL,
            f"cannot render the expected host capability bundle: {exc}",
        )]
    members = [*(directory / name for name in rendered), rules_directory / RULES_FILENAME]
    present = [path for path in members if os.path.lexists(path)]
    if not present:
        return [Check(
            "client: host capability bundle",
            STATUS_WARN,
            (
                f"not installed in {directory} and {rules_directory}; direct Creme "
                "capability commands remain canonical and host escalation may prompt"
            ),
        )]
    issues = bundle_install_issues(root, directory, rules_directory)
    if issues:
        command = (
            "python3 -m creme host-wrappers --output-dir "
            f"{shlex.quote(str(directory))} --rules-dir "
            f"{shlex.quote(str(rules_directory))} --write --replace"
        )
        return [Check(
            "client: host capability bundle",
            STATUS_FAIL,
            f"invalid install: {issues}; review a fresh preview, then run `{command}`",
        )]
    return [Check(
        "client: host capability bundle",
        STATUS_OK,
        (
            f"all {len(members)} installed files match on disk; coverage: telemetry, "
            "reclaim --dry-run and --wind-down"
            + (", contained Lake builds" if "codex-creme-contained-build" in rendered else "")
            + (", reviewed workflow recipes and status" if "codex-creme-contained-workflow" in rendered else "")
            + "; arbitrary gate/fixture commands are not covered. "
            "Running-client rule loading and effective managed/MCP approval policy "
            "are not verified by this check. Fully restart Codex after bundle "
            "changes because rules load at process startup; stricter managed "
            "requirements may still override these user allows. "
            "See docs/guides/escalation.md"
        ),
    )]


def _runtime_files(root: Path) -> Iterable[Path]:
    for relative in ("creme", ".codex", ".claude", ".agents", "scripts"):
        base = root / relative
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if (
                path.is_file()
                and "__pycache__" not in path.parts
                and not (relative == "scripts" and "tests" in path.relative_to(base).parts)
            ):
                yield path


def check_public_runtime_boundary(root: Path) -> list[Check]:
    private_hits = []
    absolute_hits = []
    secret_hits = []
    secret_pattern = re.compile(
        r"(?i)(gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
    )
    for path in _runtime_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative = str(path.relative_to(root))
        personal = "/" + "Users" + r"/[^/\s]+"
        private_home = "~/" + r"(?:elanc|plans)(?:/|\b)"
        if re.search(r"(?:" + personal + "|" + private_home + ")", text):
            absolute_hits.append(relative)
        private_repo = "/" + r"(?:elanc|plans)(?:/|\b)"
        if re.search(private_repo, text):
            private_hits.append(relative)
        if secret_pattern.search(text):
            secret_hits.append(relative)
    return [
        Check("public runtime: personal/private paths", STATUS_FAIL if absolute_hits or private_hits else STATUS_OK,
              f"hits={sorted(set(absolute_hits + private_hits))}" if absolute_hits or private_hits else "none"),
        Check("public runtime: secret patterns", STATUS_FAIL if secret_hits else STATUS_OK,
              f"hits={sorted(set(secret_hits))}" if secret_hits else "none"),
    ]


def check_disk_headroom(creme_root: Path, profile_path: Path) -> list[Check]:
    """Report free space on the Linux root and every configured host mount.

    LOW and UNKNOWN fail: enforcement refuses owned builds and cache copies
    while they hold.  OK without any configured host mount warns, because a
    WSL2 distro's virtual disk can report space the host drive does not have.
    """
    from . import disk_headroom

    reading = disk_headroom.headroom(creme_root, profile_path)
    detail = disk_headroom.describe(reading)
    if reading["verdict"] == disk_headroom.OK:
        stopped = disk_headroom.read_stop(creme_root)
        if stopped:
            return [Check("disk headroom", STATUS_FAIL, f"{detail}; disk stop remains latched: {stopped}")]
        if not reading["host_mounts"]:
            return [Check(
                "disk headroom", STATUS_WARN,
                f"{detail}; no disk.host_mounts configured, so host drives are not measured",
            )]
        return [Check("disk headroom", STATUS_OK, detail)]
    if reading["verdict"] == disk_headroom.LOW:
        return [Check("disk headroom", STATUS_FAIL, f"{detail}; disk-writing work is paused")]
    return [Check("disk headroom", STATUS_FAIL, f"{reading['detail']}; disk-writing work is paused")]


def check_host_name(profile: Optional[dict[str, Any]], status: str) -> list[Check]:
    """Report the host name that qualifies goal-stack references and receipts.

    A shared (multi-host) goal stack refuses reads and writes without one.
    """
    name = host_name(profile)
    if name:
        return [Check("host name", STATUS_OK, f"{name} (goal-stack refs on this host read {name}:PATH)")]
    return [Check(
        "host name",
        STATUS_WARN,
        "not configured; a shared goal stack refuses this host until "
        "`python3 -m creme set-host-name NAME` (profile "
        f"{status})",
    )]


def check_shared_goal_stack(workspace: Path, profile: Optional[dict[str, Any]]) -> list[Check]:
    """Report whether the goal stack is shared and its branch is wired."""
    name = (profile or {}).get("workspace", {}).get("goal_store") if profile else None
    if not name:
        return []
    store = (workspace / name).resolve()
    if not store.is_dir():
        return []
    from . import goal_stack_store

    try:
        if not goal_stack_store.is_shared(store):
            return [Check("goal stack", STATUS_OK, "single-host (schema 1) stack or none")]
        detail = goal_stack_store.describe(store / "master", host_name(profile))
    except (OSError, ValueError) as exc:
        return [Check("goal stack", STATUS_FAIL, f"shared stack unreadable: {exc}")]
    if "upstream_error" in detail:
        return [Check("goal stack", STATUS_FAIL, f"shared stack: {detail['upstream_error']}")]
    status = STATUS_OK if detail.get("host") else STATUS_FAIL
    return [Check(
        "goal stack", status,
        f"shared via {detail.get('upstream')} at {str(detail.get('head'))[:12]}; "
        f"this host: {detail.get('host') or '<unnamed: reads and writes refuse>'}",
    )]


def check_attribution(repos: dict[str, Path], goal_store: Optional[Path] = None) -> list[Check]:
    """Report attribution hook install state and scan Creme for leaked digests.

    Not installed is a warning (adoption is per host); a repository-owned
    hook or ``core.hooksPath`` that blocks installation is a warning naming
    it. A known acquisition digest in a tracked file of a public repository
    fails: attribution data belongs only in the private goal store.
    """
    from . import attribution

    present = {name: path for name, path in repos.items() if path.is_dir()}
    rows = {name: attribution.install_status(path) for name, path in present.items()}
    states = {row["status"] for row in rows.values()}
    detail = ", ".join(f"{name}={row['status']}" for name, row in rows.items()) or "no repositories"
    if "unmarked" in states:
        status = STATUS_FAIL
        detail += ("; hooks without the adoption marker: the merge check refuses until "
                   "`attribution install` restores it")
    else:
        status = STATUS_OK if states == {"installed"} else STATUS_WARN
    checks = [Check("attribution hooks", status, detail + (
        "" if status == STATUS_OK else "; see docs/guides/attribution.md"))]
    scoped = [f"{name}: {item}" for name, row in rows.items()
              for item in row.get("worktree_hooks_paths", [])]
    if scoped:
        checks.append(Check("attribution worktree hooks", STATUS_WARN,
                            f"per-worktree core.hooksPath bypasses the hooks there: {scoped}"))
    digests = attribution.known_digests(present, goal_store)
    hits = []
    for name, path in present.items():
        if name == "goal-store":
            continue
        hits.extend(f"{name}:{hit}" for hit in attribution.tracked_digest_hits(path, digests))
    checks.append(Check(
        "attribution privacy", STATUS_FAIL if hits else STATUS_OK,
        f"acquisition digests in public tracked files: {hits}" if hits
        else f"no known digest ({len(digests)}) in public tracked files"))
    return checks


def run_doctor(
    root: Path,
    cwd: Path,
    profile_path: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    adapter: Optional[Adapter] = None,
    cli_overrides: Optional[dict[str, Optional[int]]] = None,
) -> tuple[list[Check], dict[str, Any]]:
    selected = adapter or get_adapter()
    shared_root = canonical_creme_root(root)
    path = profile_path or shared_root / DEFAULT_RELATIVE_PROFILE
    checks = check_launch_root(root, cwd)
    profile_checks, validated = check_profile(path, selected)
    checks.extend(profile_checks)
    checks.extend(check_disk_headroom(shared_root, path))
    guidance_checks, guidance = check_host_guidance(default_guidance_path(root))
    checks.extend(guidance_checks)
    profile = validated.profile if validated.status in {"VALID", "LIMITED"} else None
    if workspace_root:
        workspace = workspace_root.expanduser().resolve()
    elif profile:
        workspace = Path(profile["workspace"]["root"]).expanduser().resolve()
    else:
        workspace = root.parent
    jaune_name = profile["workspace"]["jaune"] if profile else "jaune"
    blanc_name = profile["workspace"]["blanc"] if profile else "blanc"
    checks.extend(check_sibling("jaune", workspace / jaune_name, "github.com/skbaek/jaune"))
    checks.extend(check_sibling("blanc", workspace / blanc_name, "github.com/skbaek/blanc"))
    checks.extend(check_goal_store(workspace, profile))
    checks.extend(check_host_name(profile, validated.status))
    checks.extend(check_shared_goal_stack(workspace, profile))
    checks.extend(check_client_surface(root))
    checks.extend(Check(*row) for row in approval_checks(root))
    checks.extend(check_neutral_semaphore(root))
    checks.extend(check_muse_pseudo_subagent(root))
    checks.extend(check_host_wrappers(shared_root))
    checks.extend(check_public_runtime_boundary(root))
    store_name = (profile or {}).get("workspace", {}).get("goal_store") if profile else None
    attribution_repos = {"creme": shared_root, "jaune": workspace / jaune_name,
                         "blanc": workspace / blanc_name}
    if store_name:
        attribution_repos["goal-store"] = workspace / store_name
    checks.extend(check_attribution(attribution_repos,
                                    workspace / store_name if store_name else None))
    facts = selected.static_facts()
    checks.append(Check(
        "platform adapter", STATUS_OK if facts.status == "OK" else STATUS_FAIL,
        f"{selected.system}: {facts.detail}",
    ))
    policy = effective_policy(profile, selected, cli_overrides)
    context = {
        "root": str(root), "workspace_root": str(workspace),
        "profile": validated.status, "platform": selected.system,
        "host_name": host_name(profile),
        "effective_policy": policy, "host_guidance": guidance.status,
    }
    return checks, context


def exit_code(checks: Iterable[Check]) -> int:
    return 1 if any(check.status == STATUS_FAIL for check in checks) else 0
