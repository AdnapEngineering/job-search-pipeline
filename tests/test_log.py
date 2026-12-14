"""Diagnostics and plain HTTP: where the log goes, which failures keep a traceback, and how pages are read."""
import contextlib
import io
import logging
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import requests

from job_search_pipeline.core.http import get_json, get_text, log_failure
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


class HttpTests(unittest.TestCase):
    def reply(self, body, status=200, content_type="text/html"):
        response = requests.Response()
        response.status_code, response._content = status, body
        response.headers["Content-Type"] = content_type
        return patch.object(requests, "get", return_value=response)

    def test_text_is_read_as_utf8_though_requests_would_guess_latin1(self):
        with self.reply("Zoë — “remote”".encode()):
            self.assertEqual(get_text("https://example.com/feed"), "Zoë — “remote”")

    def test_an_error_status_is_an_oserror_and_a_page_that_is_not_json_a_valueerror(self):
        # The callers catch these two; a 503 page must not be parsed as if it were the feed
        for get in (get_json, get_text):
            with self.subTest(get=get.__name__), self.reply(b"{}", status=503), self.assertRaises(OSError):
                get("https://example.com/feed")
        with self.reply(b"<html>"), self.assertRaises(ValueError):
            get_json("https://example.com/api")


if __name__ == "__main__":
    unittest.main()
