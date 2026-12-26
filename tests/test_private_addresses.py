"""Posting links are written by strangers: neither they nor their redirects may reach this computer or its network."""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.scrape as bs
from job_search_pipeline import careers_check
from job_search_pipeline.commands import explain
from job_search_pipeline.core import http
from job_search_pipeline.core.descriptions import FAILED, OK, description_of

PAGE = "<p>" + "Join our design team and build things people like. " * 10 + "</p>"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        target = self.server.redirects.get(self.path)
        self.send_response(302 if target else 200)
        if target:
            self.send_header("Location", target)
        self.end_headers()
        if not target:
            self.wfile.write(PAGE.encode())

    def log_message(self, *args):
        pass


class PrivateAddressTests(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.hits, self.server.redirects = [], {}
        self.port = self.server.server_port
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def scrape(self, url):
        """The row Stage 2 saves for a posting at `url`."""
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "in.json"), os.path.join(tmp, "out.json")
            with open(src, "w", encoding="utf-8") as f:
                json.dump([{"url": url}], f)
            with patch.object(sys, "argv", ["scrape", src, dst]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                asyncio.run(bs.main())
            with open(dst, encoding="utf-8") as f:
                return json.load(f)[0]

    def test_a_posting_on_this_computer_is_not_fetched(self):
        for host in ("127.0.0.1", "localhost"):
            with self.subTest(host=host):
                row = self.scrape(f"http://{host}:{self.port}/jobs/1")
                self.assertEqual(description_of(row).status, FAILED)
                self.assertEqual(self.server.hits, [])

    def test_explain_does_not_fetch_one_either(self):
        job = {"url": f"http://127.0.0.1:{self.port}/jobs/1"}
        asyncio.run(explain._scrape(job))
        self.assertEqual(self.server.hits, [])

    def test_the_careers_check_does_not_fetch_a_company_website_here(self):
        role = {"company": "Acme", "title": "Designer", "url": "https://jobicy.com/jobs/1",
                "company_site": f"http://127.0.0.1:{self.port}"}
        finding = asyncio.run(careers_check._look_all([role], lambda ats, slug: None))[0]
        self.assertEqual(self.server.hits, [])
        self.assertIn("Couldn't find", finding.note)

    def test_a_redirect_to_a_private_address_is_not_followed(self):
        # 127.0.0.1 stands in for the public site here, and 127.0.0.2 for the private one
        self.server.redirects["/jobs/1"] = f"http://127.0.0.2:{self.port}/admin"
        with patch.object(http, "_is_public", lambda address: address == "127.0.0.1"):
            row = self.scrape(f"http://127.0.0.1:{self.port}/jobs/1")
        self.assertEqual(self.server.hits, ["/jobs/1"])
        self.assertEqual(description_of(row).status, FAILED)
        self.assertIn("not a public address", description_of(row).detail)

    def test_a_public_posting_is_still_fetched(self):
        with patch.object(http, "_is_public", lambda address: True):
            row = self.scrape(f"http://127.0.0.1:{self.port}/jobs/1")
        self.assertEqual(description_of(row).status, OK)

    def test_which_addresses_are_public(self):
        for address in ("8.8.8.8", "2606:4700:4700::1111"):
            with self.subTest(address=address):
                self.assertTrue(http._is_public(address))
        for address in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.28", "169.254.169.254", "100.64.0.1",
                        "0.0.0.0", "224.0.0.1", "::1", "::", "fe80::1%eth0", "fd00::1", "::ffff:192.168.1.1"):
            with self.subTest(address=address):
                self.assertFalse(http._is_public(address))


if __name__ == "__main__":
    unittest.main()
