import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from creme import fit, semaphore  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
ROWS = [
    {"harness": "claude", "model": "claude-opus-5-5", "name": "Opus 5.5", "alias": "opus",
     "efforts": ["medium", "high"]},
    {"harness": "codex", "model": "gpt-6.3-astra", "name": "6.3 Astra", "alias": "astra",
     "efforts": ["high"], "replaces": ["6.2 Astra"]},
    {"harness": "antigravity", "model": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen",
     "alias": "hydrogen", "efforts": ["high", "xhigh"]},
    {"harness": "antigravity", "model": "gemini-4-carbon", "name": "Gemini 4 Carbon", "efforts": ["high"]},
]


def log(directory, **changes):
    fields = dict(agent="claude", host="mac", now=NOW, model="opus", effort="high",
                  task="proof-repair", verdict="clean")
    fields.update(changes)
    return fit.log(directory, ROWS, **fields)


class LiveTableTest(unittest.TestCase):
    def test_the_tracked_table_loads_and_names_every_agent(self):
        rows = fit.load_live(ROOT)
        self.assertLessEqual(set(fit.AGENTS), {row["harness"] for row in rows})

    def test_a_retired_name_is_refused_with_its_replacement(self):
        with self.assertRaisesRegex(fit.FitError, "retired; the live model is 6.3 Astra"):
            fit.find_model(ROWS, "codex", "6.2 Astra")

    def test_a_model_is_found_only_in_its_own_harness(self):
        self.assertEqual(fit.find_model(ROWS, "claude", "Opus 5.5")["model"], "claude-opus-5-5")
        with self.assertRaisesRegex(fit.FitError, "not a live codex model"):
            fit.find_model(ROWS, "codex", "opus")

    def test_a_duplicate_row_is_refused(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "config").mkdir()
            (root / fit.LIVE_TABLE).write_text(json.dumps({"models": [ROWS[0], ROWS[0]]}))
            with self.assertRaisesRegex(fit.FitError, "duplicate"):
                fit.load_live(root)


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def test_an_effort_the_model_does_not_take_is_refused(self):
        with self.assertRaisesRegex(fit.FitError, "takes efforts high, not 'xhigh'"):
            log(self.directory, harness="antigravity", model="gemini-4-carbon", effort="xhigh")

    def test_a_result_that_was_not_clean_needs_a_note(self):
        with self.assertRaisesRegex(fit.FitError, "needs --note"):
            log(self.directory, verdict="redone")

    def test_each_agent_and_host_writes_only_its_own_file(self):
        log(self.directory)
        log(self.directory, agent="codex", host="wsl", model="astra")
        self.assertEqual(sorted(path.name for path in (self.directory / "journal").iterdir()),
                         ["claude-mac.jsonl", "codex-wsl.jsonl"])
        self.assertEqual(len(fit.read_journal(self.directory, "claude", NOW)), 1)

    def test_entries_older_than_the_window_are_dropped_on_write(self):
        log(self.directory, now=NOW - timedelta(days=fit.WINDOW_DAYS + 1))
        log(self.directory, now=NOW - timedelta(days=1))
        log(self.directory)
        path = fit.journal_path(self.directory, "claude", "mac")
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_the_digest_keeps_a_pseudo_subagent_apart_and_lists_what_is_untried(self):
        log(self.directory, tokens=200000, minutes=20, felt="fitting")
        log(self.directory, verdict="repaired", note="missed a simp lemma", trial=True)
        log(self.directory, harness="antigravity", model="hydrogen", effort="xhigh", task="review")
        text = fit.show(self.directory, ROWS, "claude", NOW)
        self.assertIn("claude has written no assessment yet", text)
        self.assertIn("opus/high", text)
        self.assertIn("clean 1 repaired 1", text)
        self.assertIn("trials 1", text)
        self.assertIn("antigravity:hydrogen/xhigh (pseudo-subagent)", text)
        self.assertIn("repaired: missed a simp lemma", text)
        self.assertIn("  opus: medium", text)
        self.assertNotIn("carbon", text)

    def test_results_logged_at_the_same_time_are_all_kept(self):
        threads = [threading.Thread(target=log, args=(self.directory,), kwargs={"goal": f"g{index}"})
                   for index in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        entries = fit.read_journal(self.directory, "claude", NOW)
        self.assertEqual(sorted(entry["goal"] for entry in entries), sorted(f"g{index}" for index in range(24)))
        self.assertEqual([path.name for path in (self.directory / "journal").iterdir()], ["claude-mac.jsonl"])

    def test_a_damaged_line_is_reported_with_its_file_and_line(self):
        log(self.directory)
        path = fit.journal_path(self.directory, "claude", "mac")
        path.write_text(path.read_text() + "<<<<<<< HEAD\n")
        with self.assertRaisesRegex(fit.FitError, "claude-mac.jsonl line 2 is not a journal entry"):
            fit.show(self.directory, ROWS, "claude", NOW)
        with self.assertRaisesRegex(fit.FitError, "line 2"):
            log(self.directory)
        self.assertIn("<<<<<<< HEAD", path.read_text())

    def test_a_zero_cost_is_kept_and_a_small_one_is_not_shown_as_zero(self):
        self.assertEqual(log(self.directory, tokens=0, task="docs")["tokens"], 0)
        log(self.directory, tokens=400, minutes=0.3, task="recon")
        text = fit.digest(fit.read_journal(self.directory, "claude", NOW), ROWS, "claude", "recon")
        self.assertIn("median 400 tokens", text)
        self.assertIn("median 0.3 min", text)

    def test_a_model_no_longer_live_is_marked_retired(self):
        log(self.directory)
        text = fit.digest(fit.read_journal(self.directory, "claude", NOW), ROWS[1:], "claude")
        self.assertIn("claude-opus-5-5/high (retired)", text)


class AssessmentTest(unittest.TestCase):
    def test_each_agent_has_its_own_table_with_a_size_limit(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            fit.assess(directory, "claude", "Hydrogen as a pseudo-subagent: reviews only.")
            fit.assess(directory, "antigravity", "Hydrogen as a native subagent: default.")
            self.assertIn("pseudo-subagent", fit.assessment_path(directory, "claude").read_text())
            self.assertIn("native subagent", fit.show(directory, ROWS, "antigravity", NOW))
            with self.assertRaisesRegex(fit.FitError, "limit"):
                fit.assess(directory, "claude", "x" * (fit.ASSESSMENT_MAX_BYTES + 1))


class WriterIdentityTest(unittest.TestCase):
    def test_the_writer_is_the_authenticated_lease_holder(self):
        with mock.patch.object(semaphore, "master_renew", return_value=(False, "no master lease exists")):
            with self.assertRaisesRegex(fit.FitError, "only the master writes"):
                fit.writing_agent()
        for label, family, agent in (("codex", "codex", "codex"), ("chatgpt", "codex", "codex"),
                                     ("claude", None, "claude")):
            with mock.patch.object(semaphore, "master_renew", return_value=(True, "OK")), \
                    mock.patch.object(semaphore, "master_snapshot", return_value={"lease": {"client": label}}), \
                    mock.patch.object(semaphore, "_client_process", return_value=(1, family, "")):
                self.assertEqual(fit.writing_agent(), agent)

    def test_a_lease_labelled_as_another_agent_does_not_write_that_agents_record(self):
        with mock.patch.object(semaphore, "master_renew", return_value=(True, "OK")), \
                mock.patch.object(semaphore, "master_snapshot", return_value={"lease": {"client": "claude"}}), \
                mock.patch.object(semaphore, "_client_process", return_value=(1, "codex", "")):
            with self.assertRaisesRegex(fit.FitError, "labelled claude but this session runs under codex"):
                fit.writing_agent()

    def test_an_unknown_client_is_refused_and_a_read_without_a_lease_asks_for_the_agent(self):
        with self.assertRaisesRegex(fit.FitError, "expected one of"):
            fit.normalize_agent("unknown-agent")
        with mock.patch.object(semaphore, "master_snapshot", return_value={"lease": None}):
            with self.assertRaisesRegex(fit.FitError, "name the agent with --agent"):
                fit.reading_agent()


if __name__ == "__main__":
    unittest.main()
