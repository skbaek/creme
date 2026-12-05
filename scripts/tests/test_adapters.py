from __future__ import annotations

import inspect
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from creme import idle_workers, semaphore
from creme.adapters import get_adapter
from creme.adapters.base import Adapter
from creme.adapters.darwin import DarwinAdapter
from creme.adapters.linux import LinuxAdapter
from creme.cli import cmd_memory_headroom


class AdapterTest(unittest.TestCase):
    def test_memory_headroom_cli_emits_narrow_capability(self):
        adapter = Adapter()
        result = adapter.result(
            "memory_headroom", "OK", "fixture", {"memory_free_percent": 50}
        )
        with mock.patch("creme.cli.get_adapter", return_value=adapter), mock.patch.object(
            adapter, "memory_headroom", return_value=result
        ), mock.patch("creme.cli._json") as emit:
            exit_status = cmd_memory_headroom(mock.Mock())

        self.assertEqual(exit_status, 0)
        self.assertEqual(emit.call_args.args[0]["capability"], "memory_headroom")

    def test_forced_selection(self):
        self.assertIsInstance(get_adapter("Darwin"), DarwinAdapter)
        self.assertIsInstance(get_adapter("Linux"), LinuxAdapter)
        self.assertEqual(get_adapter("Plan9").system, "Plan9")

    def test_client_patterns_recognize_the_muse_session_binary(self):
        observed = (
            "/Users/agent/.local/bin/muse-bin-1.1.1-R2514.1",
            "/Users/agent/.local/bin/muse-bin-1.1.1-R2514.1 --disable-sandbox",
            "/Users/agent/.local/bin/muse",
            "/Users/agent/.local/bin/muse --disable-sandbox",
        )
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(system=adapter.system):
                for command in observed:
                    self.assertIsNotNone(
                        adapter.client_pattern.search(command), command
                    )
                    self.assertEqual(
                        semaphore._client_family(command, adapter.client_pattern),
                        "muse",
                        command,
                    )

    def test_client_patterns_reject_muse_lookalikes(self):
        lookalikes = (
            "/usr/bin/amuse",
            "/opt/muse/bin/python",
            "/Users/agent/.local/bin/museum",
        )
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(system=adapter.system):
                for command in lookalikes:
                    self.assertIsNone(
                        adapter.client_pattern.search(command), command
                    )
                    self.assertIsNone(
                        semaphore._client_family(command, adapter.client_pattern),
                        command,
                    )

    def test_client_family_names_versioned_muse_basenames(self):
        # Snapshots store basenames, so the versioned binary resolves through
        # the fallback rather than the path-shaped pattern.
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(system=adapter.system):
                self.assertEqual(
                    semaphore._client_family(
                        "muse-bin-1.1.1-R2514.1", adapter.client_pattern
                    ),
                    "muse",
                )
                self.assertEqual(
                    semaphore._client_family("muse", adapter.client_pattern), "muse"
                )

    def test_idle_owner_names_a_muse_ancestor(self):
        worker = {
            "pid": 999401,
            "ppid": 47896,
            "ancestry": [{
                "pid": 47896,
                "command": "/Users/agent/.local/bin/muse-bin-1.1.1-R2514.1 --disable-sandbox",
            }],
        }
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(system=adapter.system):
                self.assertEqual(
                    idle_workers.owner_label(worker, {}, adapter.client_pattern),
                    "client muse pid 47896",
                )

    def test_client_patterns_recognize_agy_and_reject_lookalikes(self):
        observed = (
            "/home/agent/.local/bin/agy",
            "/home/agent/.local/bin/agy --model gemini-4-neon",
        )
        lookalikes = (
            "/usr/bin/shagy",
            "/opt/agy/bin/python",
            "/usr/local/bin/agyx",
        )
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(system=adapter.system):
                for command in observed:
                    self.assertIsNotNone(adapter.client_pattern.search(command), command)
                    self.assertEqual(
                        semaphore._client_family(command, adapter.client_pattern),
                        "antigravity",
                        command,
                    )
                for command in lookalikes:
                    self.assertIsNone(adapter.client_pattern.search(command), command)
                    self.assertIsNone(
                        semaphore._client_family(command, adapter.client_pattern),
                        command,
                    )
                self.assertEqual(
                    semaphore._client_family("agy", adapter.client_pattern),
                    "antigravity",
                )

    @mock.patch("creme.adapters.darwin.DarwinAdapter.memory_headroom")
    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_telemetry_attributes_muse_rss(self, run, headroom):
        adapter = DarwinAdapter()
        headroom.return_value = adapter.result(
            "memory_headroom", "OK", "fixture", {"memory_free_percent": 80}
        )
        run.return_value = subprocess.CompletedProcess(
            ["ps"], 0, stdout=(
                "    1     0  32880 /sbin/launchd\n"
                "47896 83263 203120 /Users/agent/.local/bin/muse-bin-1.1.1-R2514.1\n"
            ),
        )
        result = adapter.telemetry()
        self.assertEqual(result.status, "OK")
        families = result.data["client_family_rss_kib"]
        self.assertEqual(families["muse"], 203120)
        self.assertEqual(families["total"], 203120)

    @mock.patch("creme.adapters.linux.LinuxAdapter.memory_headroom")
    @mock.patch("creme.adapters.linux.subprocess.run")
    def test_linux_telemetry_attributes_truncated_muse_comm(self, run, headroom):
        adapter = LinuxAdapter()
        headroom.return_value = adapter.result(
            "memory_headroom", "OK", "fixture", {"memory_free_percent": 80}
        )
        run.return_value = subprocess.CompletedProcess(
            ["ps"], 0, stdout="47896 83263 203120 Ssl muse-bin-1.1.1-R251\n"
        )
        result = adapter.telemetry()
        self.assertEqual(result.status, "OK")
        families = result.data["client_family_rss_kib"]
        self.assertEqual(families["muse"], 203120)
        self.assertEqual(families["total"], 203120)

    def test_native_platform_keys_normalize_os_architecture_aliases(self):
        darwin = DarwinAdapter().platform_identity("aarch64")
        linux = LinuxAdapter().platform_identity("amd64")
        self.assertEqual(darwin.status, "OK")
        self.assertEqual(darwin.data["key"], "macos-arm64")
        self.assertEqual(darwin.data["machine"], "arm64")
        self.assertEqual(linux.status, "OK")
        self.assertEqual(linux.data["key"], "linux-x86_64")
        self.assertEqual(linux.data["machine"], "x86_64")

    def test_native_python_identity_is_os_specific_and_home_relative(self):
        darwin = DarwinAdapter().python_runtime("3.11.9", "arm64")
        linux = LinuxAdapter().python_runtime("3.11.9", "x86_64")
        self.assertEqual(darwin.status, "OK")
        self.assertEqual(linux.status, "OK")
        self.assertEqual(darwin.data["platform_key"], "macos-arm64")
        self.assertEqual(linux.data["platform_key"], "linux-x86_64")
        self.assertEqual(
            darwin.data["uv_base_prefix"],
            "~/.local/share/uv/python/cpython-3.11.9-macos-aarch64-none",
        )
        self.assertEqual(
            linux.data["uv_base_prefix"],
            "~/.local/share/uv/python/cpython-3.11.9-linux-x86_64-gnu",
        )
        for result in (darwin, linux):
            self.assertTrue(result.data["uv_alias_prefix"].startswith("~/"))
            self.assertTrue(result.data["uv_base_prefix"].startswith("~/"))
            self.assertNotIn("/Users/", result.data["uv_base_prefix"])
            self.assertNotIn("/home/", result.data["uv_base_prefix"])

    def test_native_python_identity_fails_closed(self):
        for adapter in (LinuxAdapter(), DarwinAdapter()):
            with self.subTest(system=adapter.system):
                self.assertEqual(adapter.python_runtime("3.11", "x86_64").status, "REFUSED")
                self.assertEqual(adapter.python_runtime("3.11.9", "mips64").status, "UNAVAILABLE")

    def test_native_worker_snapshot_preserves_cpu_and_ancestry(self):
        snapshot = """10 11 32 0:00.00 /client
11 10 32 0:00.00 /launcher
12 10 128 1:02:03 /tool/lean --worker /path with spaces/A.lean
13 10 128 0:01.30 /tool/lean --server
14 10 bad 0:01.30 /tool/lean --worker
15 10 128 nonsense /tool/lean --worker
malformed row
"""
        for adapter in (LinuxAdapter(), DarwinAdapter()):
            with self.subTest(system=adapter.system), mock.patch.object(
                adapter, "_run", return_value=subprocess.CompletedProcess([], 0, snapshot, "")
            ) as run:
                result = adapter.lean_workers()
                run.assert_called_once_with(["/bin/ps", "-axo", "pid=,ppid=,rss=,time=,command="])
                self.assertEqual(result.status, "OK")
                self.assertEqual(result.adapter, adapter.system)
                self.assertEqual(result.data["workers"], [{
                    "pid": 12, "ppid": 10, "rss_kib": 128, "cpu_seconds": 3723.0,
                    "command": "/tool/lean --worker /path with spaces/A.lean",
                    "ancestry": [{"pid": 10, "command": "/client"},
                                 {"pid": 11, "command": "/launcher"}],
                }])

    def test_native_worker_snapshot_failure_is_not_an_empty_success(self):
        for adapter in (LinuxAdapter(), DarwinAdapter()):
            with self.subTest(system=adapter.system):
                with mock.patch.object(adapter, "_run", return_value=subprocess.CompletedProcess([], 1, "", "denied")):
                    self.assertEqual(adapter.lean_workers().status, "UNAVAILABLE")
                with mock.patch.object(adapter, "_run", side_effect=OSError("denied")):
                    self.assertEqual(adapter.lean_workers().status, "UNAVAILABLE")

    def test_unsupported_never_falls_through_to_another_os(self):
        adapter = get_adapter("Plan9")
        self.assertEqual(adapter.telemetry().status, "UNAVAILABLE")
        self.assertEqual(adapter.memory_headroom().status, "UNAVAILABLE")
        self.assertEqual(adapter.process_snapshot().status, "UNAVAILABLE")
        self.assertEqual(adapter.reclaim([]).status, "UNAVAILABLE")
        self.assertEqual(adapter.gui_sessions(1).status, "UNAVAILABLE")
        self.assertEqual(adapter.platform_identity().status, "UNAVAILABLE")
        self.assertEqual(adapter.python_runtime("3.11.9").status, "UNAVAILABLE")
        self.assertEqual(adapter.python_runtime("bad version").status, "UNAVAILABLE")
        self.assertEqual(adapter.lean_workers().status, "UNAVAILABLE")

    def test_shared_modules_do_not_name_platform_executables(self):
        root = Path(__file__).resolve().parents[2] / "creme"
        forbidden = (
            "vm_stat", "launchctl", "dscacheutil",
            "/Applications/", "/System/Library", "--reflink", "cp\", \"-c",
        )
        offenders = []
        for path in root.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                if token in text:
                    offenders.append((path.name, token))
        self.assertEqual(offenders, [])

    def test_linux_source_does_not_invoke_macos_commands(self):
        source = inspect.getsource(LinuxAdapter)
        for token in ("memory_pressure", "vm_stat", "launchctl", "dscacheutil", "/Applications/"):
            self.assertNotIn(token, source)

    @mock.patch("creme.adapters.linux.os.getppid", return_value=12)
    @mock.patch("creme.adapters.linux.os.getuid", return_value=1001)
    @mock.patch("creme.adapters.linux.LinuxAdapter._run")
    def test_linux_reclaim_dry_run_uses_only_same_user_client_tree(
        self, run, _uid, _ppid
    ):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="""\
10 1 1001 100 S Mon Jan 1 00:00:00 2024 /usr/lib/chatgpt/resources/codex app-server
11 10 1001 10 S Mon Jan 1 00:00:01 2024 /bin/bash
12 11 1001 10 S Mon Jan 1 00:00:02 2024 python3 -m creme reclaim --dry-run
20 10 1001 300 S Mon Jan 1 00:01:00 2024 /tool/lake serve
21 20 1001 200 S Mon Jan 1 00:01:01 2024 /tool/lean --server
22 20 1001 0 Z Mon Jan 1 00:01:02 2024 /tool/lean --worker
30 10 1002 400 S Mon Jan 1 00:02:00 2024 /tool/lake serve
31 30 1002 300 S Mon Jan 1 00:02:01 2024 /tool/lean --server
""")
        result = LinuxAdapter().reclaim(["--dry-run"])
        self.assertEqual(result.status, "OK")
        self.assertEqual([row["pid"] for row in result.data["owned"]], [20, 21])
        self.assertEqual(result.data["termination_order"], [21, 20])
        self.assertEqual(result.data["foreign_left_alone"], [])

    @mock.patch("creme.adapters.linux.LinuxAdapter._run")
    def test_linux_reclaim_rejects_duplicate_options_without_snapshot(self, run):
        result = LinuxAdapter().reclaim(["--dry-run", "--dry-run"])
        self.assertEqual(result.status, "REFUSED")
        run.assert_not_called()

    @mock.patch("creme.adapters.linux.os.getppid", return_value=12)
    @mock.patch("creme.adapters.linux.os.getuid", return_value=1001)
    @mock.patch("creme.adapters.linux.os.readlink")
    @mock.patch("creme.adapters.linux.LinuxAdapter._run")
    def test_linux_goal_scope_leaves_sibling_worktree_processes_alone(
        self, run, readlink, _uid, _ppid
    ):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="""\
10 1 1001 100 S Mon Jan 1 00:00:00 2024 /usr/lib/chatgpt/resources/codex app-server
12 10 1001 10 S Mon Jan 1 00:00:02 2024 python3 -m creme reclaim --wind-down goal
20 10 1001 300 S Mon Jan 1 00:01:00 2024 /tool/lake serve
21 20 1001 200 S Mon Jan 1 00:01:01 2024 /tool/lean --server
30 10 1001 400 S Mon Jan 1 00:02:00 2024 /tool/lake serve
31 30 1001 300 S Mon Jan 1 00:02:01 2024 /tool/lean --server
""")
        goal = "/workspace/blanc/.worktrees/goal"
        other = "/workspace/blanc/.worktrees/other"
        readlink.side_effect = lambda name: (
            goal if int(Path(name).parent.name) in {20, 21} else other
        )

        result = LinuxAdapter().reclaim([
            "--dry-run", "--scope-root", goal,
        ])

        self.assertEqual(result.status, "OK")
        self.assertEqual([row["pid"] for row in result.data["owned"]], [20, 21])
        self.assertEqual(
            [row["pid"] for row in result.data["foreign_left_alone"]],
            [30, 31],
        )
        self.assertEqual(result.data["termination_order"], [21, 20])
        self.assertEqual(result.data["scope_roots"], [goal])

    @mock.patch("creme.adapters.linux.os.getppid", return_value=12)
    @mock.patch("creme.adapters.linux.os.getuid", return_value=1001)
    @mock.patch("creme.adapters.linux.os.readlink", side_effect=OSError("gone"))
    @mock.patch("creme.adapters.linux.LinuxAdapter._run")
    def test_linux_goal_scope_fails_closed_when_cwd_is_uninspectable(
        self, run, _readlink, _uid, _ppid
    ):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="""\
10 1 1001 100 S Mon Jan 1 00:00:00 2024 /usr/lib/chatgpt/resources/codex app-server
12 10 1001 10 S Mon Jan 1 00:00:02 2024 python3 -m creme reclaim --wind-down goal
20 10 1001 300 S Mon Jan 1 00:01:00 2024 /tool/lake serve
""")

        result = LinuxAdapter().reclaim([
            "--scope-root", "/workspace/blanc/.worktrees/goal",
        ])

        self.assertEqual(result.status, "UNAVAILABLE")
        self.assertIn("cwd ownership is incomplete", result.detail)

    @mock.patch("creme.adapters.darwin.os.getppid", return_value=12)
    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_goal_scope_leaves_sibling_worktree_processes_alone(
        self, run, _ppid
    ):
        snapshot = subprocess.CompletedProcess([], 0, stdout="""\
10 1 100 Mon Jan 1 00:00:00 2024 /Applications/ChatGPT.app/Contents/MacOS/ChatGPT
12 10 10 Mon Jan 1 00:00:02 2024 python3 -m creme reclaim --wind-down goal
20 10 300 Mon Jan 1 00:01:00 2024 /tool/lake serve
21 20 200 Mon Jan 1 00:01:01 2024 /tool/lean --server
30 10 400 Mon Jan 1 00:02:00 2024 /tool/lake serve
31 30 300 Mon Jan 1 00:02:01 2024 /tool/lean --server
""")
        goal = "/workspace/blanc/.worktrees/goal"
        other = "/workspace/blanc/.worktrees/other"
        cwd_sample = subprocess.CompletedProcess([], 0, stdout=f"""\
p20
fcwd
n{goal}
p21
fcwd
n{goal}
p30
fcwd
n{other}
p31
fcwd
n{other}
""")
        run.side_effect = [snapshot, cwd_sample]

        result = DarwinAdapter().reclaim([
            "--dry-run", "--scope-root", goal,
        ])

        self.assertEqual(result.status, "OK")
        self.assertEqual([row["pid"] for row in result.data["owned"]], [20, 21])
        self.assertEqual(
            [row["pid"] for row in result.data["foreign_left_alone"]],
            [30, 31],
        )
        self.assertEqual(result.data["termination_order"], [21, 20])
        self.assertEqual(result.data["scope_roots"], [goal])

    def test_cache_copy_preview_never_mutates(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()
            (source / "x").write_text("x", encoding="utf-8")
            result = Adapter().copy_cache(source, destination, False)
            self.assertEqual(result.status, "PREVIEW")
            self.assertFalse(destination.exists())

    def test_optimized_cache_copy_invalid_inputs_do_not_recurse(self):
        for adapter in (DarwinAdapter(), LinuxAdapter()):
            with self.subTest(adapter=adapter.system), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "src"
                destination = Path(tmp) / "dst"

                missing = adapter.copy_cache(source, destination, False)
                self.assertEqual(missing.status, "ERROR")
                self.assertIn("source is not a directory", missing.detail)

                source.mkdir()
                destination.mkdir()
                existing = adapter.copy_cache(source, destination, False)
                self.assertEqual(existing.status, "ERROR")
                self.assertIn("destination already exists", existing.detail)

    @mock.patch("creme.adapters.base.shutil.copytree")
    def test_portable_copy_failure_is_structured_and_retains_partial(self, copytree):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()

            def fail_with_partial(_source, target, **_kwargs):
                Path(target).mkdir()
                (Path(target) / "partial").write_text("partial", encoding="utf-8")
                raise OSError("simulated copy failure")

            copytree.side_effect = fail_with_partial
            result = Adapter().copy_cache(source, destination, True)
            self.assertEqual(result.status, "ERROR")
            self.assertIn("partial destination was retained", result.detail)
            self.assertEqual((destination / "partial").read_text(), "partial")

    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_partial_clone_failure_falls_back_from_owned_stage(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()
            (source / "complete").write_text("yes", encoding="utf-8")

            def fail_after_partial(argv, timeout=10.0):
                staged = Path(argv[-1])
                staged.mkdir()
                (staged / "partial").write_text("partial", encoding="utf-8")
                return subprocess.CompletedProcess(argv, 1)

            run.side_effect = fail_after_partial
            result = DarwinAdapter().copy_cache(source, destination, True)
            self.assertEqual(result.status, "OK")
            self.assertEqual(result.data["method"], "copytree")
            self.assertEqual((destination / "complete").read_text(), "yes")
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), ["dst", "src"])

    @mock.patch("creme.adapters.linux.subprocess.run")
    @mock.patch("creme.adapters.linux.shutil.which", return_value="/bin/cp")
    def test_linux_partial_reflink_failure_falls_back_from_owned_stage(self, _which, run):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()
            (source / "complete").write_text("yes", encoding="utf-8")

            def fail_after_partial(argv, **_kwargs):
                staged = Path(argv[-1])
                staged.mkdir()
                (staged / "partial").write_text("partial", encoding="utf-8")
                return subprocess.CompletedProcess(argv, 1)

            run.side_effect = fail_after_partial
            with mock.patch("creme.disk_headroom.is_wsl", return_value=False):
                result = LinuxAdapter().copy_cache(source, destination, True)
            self.assertEqual(result.status, "OK")
            self.assertEqual(result.data["method"], "copytree")
            self.assertEqual((destination / "complete").read_text(), "yes")
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), ["dst", "src"])

    def test_wsl_interrupted_copy_removes_only_stage_and_has_no_unwatched_fallback(self):
        from creme.build_ownership import DiskCommandResult

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()
            kept = source / "kept"
            kept.touch()

            def stopped(command, **_kwargs):
                Path(command[-1]).mkdir()
                (Path(command[-1]) / "partial").touch()
                return DiskCommandResult(75)

            with mock.patch("creme.disk_headroom.is_wsl", return_value=True), \
                    mock.patch("creme.build_ownership.run_disk_watched", side_effect=stopped):
                result = LinuxAdapter().copy_cache(source, destination, True)
            self.assertEqual(result.status, "ERROR")
            self.assertTrue(kept.exists())
            self.assertEqual(list(Path(tmp).iterdir()), [source])

    @mock.patch("creme.adapters.base.shutil.copytree")
    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_clone_and_fallback_failure_return_error(self, run, copytree):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src"
            destination = Path(tmp) / "dst"
            source.mkdir()
            run.return_value = subprocess.CompletedProcess([], 1)
            copytree.side_effect = OSError("fallback blocked")
            result = DarwinAdapter().copy_cache(source, destination, True)
            self.assertEqual(result.status, "ERROR")
            self.assertIn("APFS clone unavailable", result.detail)
            self.assertIn("portable recursive copy failed", result.detail)
            self.assertFalse(destination.exists())

    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_failure_is_unavailable(self, run):
        run.side_effect = OSError("blocked")
        self.assertEqual(DarwinAdapter().telemetry().status, "UNAVAILABLE")

    @mock.patch("creme.adapters.darwin.DarwinAdapter._run")
    def test_darwin_headroom_survives_denied_swap_and_avoids_process_scan(self, run):
        pressure = subprocess.CompletedProcess(
            ["memory_pressure"],
            0,
            stdout=(
                "The system has 25769803776 (1572864 pages with a page size of 16384).\n"
                "System-wide memory free percentage: 19%\n"
            ),
        )
        denied_swap = subprocess.CompletedProcess(
            ["sysctl"], 1, stdout="", stderr="Operation not permitted"
        )
        run.side_effect = [pressure, denied_swap]

        result = DarwinAdapter().memory_headroom()

        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data["memory_free_percent"], 19)
        self.assertEqual(result.data["physical_memory_bytes"], 25769803776)
        self.assertIsNone(result.data["swap_used_mib"])
        # memory_pressure, swap, and the kernel pressure level: no process scan.
        self.assertEqual(run.call_count, 3)
        self.assertIsNone(result.data["memory_pressure_level"])
        for call in run.call_args_list:
            self.assertNotIn("ps", call.args[0])

    @mock.patch("creme.adapters.linux.LinuxAdapter._meminfo")
    def test_linux_headroom_uses_proc_memory_without_process_scan(self, meminfo):
        meminfo.return_value = {"MemTotal": 16 * 1024 ** 2, "MemAvailable": 4 * 1024 ** 2}
        swaps = mock.mock_open(
            read_data="Filename Type Size Used Priority\n/swap file 1000 512 -2\n"
        )

        with mock.patch("builtins.open", swaps), mock.patch(
            "creme.adapters.linux.subprocess.run"
        ) as run:
            result = LinuxAdapter().memory_headroom()

        self.assertEqual(result.status, "OK")
        self.assertEqual(result.data["memory_free_percent"], 25)
        self.assertEqual(result.data["memory_available_bytes"], 4 * 1024 ** 3)
        self.assertEqual(result.data["swap_used_mib"], 0.5)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
