import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # must come before any pipeline import

from job_search_pipeline import pipeline
from job_search_pipeline.core import blocklist, locks

_APPEND_MANY = """
import contextlib, io, sys
sys.path.insert(0, {root!r})
from job_search_pipeline.core.blocklist import append_to_blocklist
with contextlib.redirect_stdout(io.StringIO()):
    for i in range(150):
        append_to_blocklist([f"https://example.com/{{sys.argv[1]}}/{{i}}"])
"""
_HOLD_RUN_LOCK = """
import sys, time
sys.path.insert(0, {root!r})
from job_search_pipeline.core import locks
with locks.run_lock():
    print("held", flush=True)
    time.sleep(30)
"""


class StateLockTests(unittest.TestCase):
    def setUp(self):
        for path in (blocklist.BLOCKLIST_PATH, blocklist.ROLE_BLOCKLIST_PATH):
            if os.path.exists(path):
                os.remove(path)

    def test_concurrent_writers_keep_every_blocklist_entry(self):
        script = _APPEND_MANY.format(root=_fixture_config.ROOT)
        procs = [subprocess.Popen([sys.executable, "-c", script, tag]) for tag in ("a", "b")]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=120), 0)
        with open(blocklist.BLOCKLIST_PATH, encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 300)

    def test_state_lock_is_reentrant_in_one_thread(self):
        with locks.state_lock(), locks.state_lock():
            blocklist.record_exported([{"url": "https://example.com/jobs/1", "company": "Acme", "title": "Engineer"}])
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/1"})


class RunLockTests(unittest.TestCase):
    def test_second_run_exits_quietly_while_one_is_running(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as cfg:
            cfg.write("{}")
        self.addCleanup(os.remove, cfg.name)
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLD_RUN_LOCK.format(root=_fixture_config.ROOT)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with patch.object(sys, "argv", ["job-search", "--no-notify"]), patch.object(pipeline, "CONFIG_PATH", cfg.name), \
                patch.object(pipeline, "run") as run, self.assertRaises(SystemExit) as exit_:
            pipeline.main()
        self.assertIn(exit_.exception.code, (0, None))
        run.assert_not_called()

    def test_run_lock_is_released_after_the_run(self):
        with locks.run_lock():
            pass
        with locks.run_lock():  # would raise AlreadyRunning if the first were still held
            pass


if __name__ == "__main__":
    unittest.main()
