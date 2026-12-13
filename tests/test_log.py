"""Diagnostics: where the log goes, and which failures keep a traceback."""
import contextlib
import io
import logging
import unittest

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import requests

from job_search_pipeline.core.http import log_failure
from job_search_pipeline.core.log import setup_logging


class LogTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("job_search_pipeline")
        before = logger.handlers[:], logger.level, logger.propagate

        def restore():
            logger.handlers[:], logger.propagate = before[0], before[2]
            logger.setLevel(before[1])
        self.addCleanup(restore)
        logger.handlers.clear()
        self.logger = logger

    def test_setup_twice_writes_each_line_once_to_the_current_stderr(self):
        setup_logging()
        setup_logging()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            logging.getLogger("job_search_pipeline.review").warning("held back")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().count("WARNING: held back"), 1)

    def test_only_unexpected_errors_keep_their_traceback(self):
        for error, kept in ((ConnectionError("reset"), False), (requests.HTTPError("503"), False),
                            (PermissionError("data/x.json"), True), (KeyError("title"), True)):
            with self.subTest(error=error), self.assertLogs(self.logger, "WARNING") as logged:
                try:
                    raise error
                except Exception as e:
                    log_failure(self.logger, "Board failed", e)
                self.assertIn(f"Board failed: {type(error).__name__}", logged.output[0])
                self.assertEqual("Traceback" in logged.output[0], kept)


if __name__ == "__main__":
    unittest.main()
