#!/usr/bin/env python3
"""Tests for the reviewer HTTP service and schema parsing."""
from __future__ import annotations

import json
import os
import threading
import unittest
from unittest import mock
from urllib.request import Request, urlopen

import renovate_reviewer as rev

SHA = "a" * 40
DIFF = "diff --git a/argo-apps/apps/a/values.yaml b/argo-apps/apps/a/values.yaml\n"


def payload(**over):
    body = {
        "number": 51,
        "sha": SHA,
        "diff": DIFF,
        "files": ["argo-apps/apps/a/values.yaml"],
        "rating": "medium",
        "reasons": ["minor update"],
    }
    body.update(over)
    return body


class Parse(unittest.TestCase):
    def test_extracts_schema_from_cli_envelope(self):
        raw = json.dumps({
            "type": "result",
            "result": json.dumps({
                "severity": "high",
                "findings": [{"file": "a.yaml", "line": 4, "severity": "high", "message": "bad"}],
                "stance": "block",
            }),
        })
        got = rev.parse_agent_output(raw)
        self.assertEqual(got["severity"], "high")
        self.assertEqual(got["findings"][0]["file"], "a.yaml")
        self.assertEqual(got["stance"], "block")

    def test_extracts_fenced_json(self):
        raw = '```json\n{"severity":"low","findings":[],"stance":"ok"}\n```'
        self.assertEqual(rev.parse_agent_output(raw)["severity"], "low")

    def test_rejects_unknown_severity(self):
        self.assertIsNone(rev.parse_agent_output('{"severity":"approve-it","findings":[]}'))

    def test_caps_findings(self):
        items = [{"file": f"{i}.yaml", "line": i, "severity": "low", "message": "x"} for i in range(50)]
        got = rev.parse_agent_output(json.dumps({"severity": "medium", "findings": items, "stance": ""}))
        self.assertEqual(len(got["findings"]), 20)


class ValidRequest(unittest.TestCase):
    def test_requires_sha(self):
        req, err = rev.valid_request(payload(sha="not-a-sha"))
        self.assertIsNone(req)
        self.assertIn("sha", err)

    def test_accepts_minimal(self):
        req, err = rev.valid_request(payload())
        self.assertFalse(err)
        self.assertEqual(req["sha"], SHA)
        self.assertEqual(req["diff_hash"], rev.diff_hash(DIFF))


class Server(unittest.TestCase):
    def setUp(self):
        rev._jobs.clear()
        rev._queue.clear()
        rev._busy = False
        self.httpd = rev.ThreadingHTTPServer(("127.0.0.1", 0), rev.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def call(self, method, path, body=None, env=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if data else {}
        ctx = env or {}
        with mock.patch.dict(os.environ, ctx, clear=False):
            req = Request(self.base + path, data=data, method=method, headers=headers)
            try:
                with urlopen(req, timeout=3) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except Exception as exc:
                if hasattr(exc, "code"):
                    raw = exc.read().decode() if hasattr(exc, "read") else "{}"
                    try:
                        parsed = json.loads(raw) if raw else {}
                    except json.JSONDecodeError:
                        parsed = {}
                    return exc.code, parsed
                raise

    def test_health_is_ok_without_a_key(self):
        with mock.patch.object(rev, "has_key", return_value=False):
            code, body = self.call("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "ok")

    def test_post_and_get_result(self):
        result = {"severity": "medium", "findings": [], "stance": "ok"}
        with mock.patch.object(rev, "has_key", return_value=True), \
             mock.patch.object(rev, "mode", return_value="review"), \
             mock.patch.object(rev, "run_agent", return_value=result):
            code, body = self.call("POST", "/review", payload())
            self.assertEqual(code, 202)
            self.assertEqual(body["status"], "pending")
            # run_agent is sync inside the worker thread; join by polling
            for _ in range(50):
                c, got = self.call("GET", f"/result?sha={SHA}&diff_hash={body['diff_hash']}")
                if c == 200 and got.get("status") == "ok":
                    self.assertEqual(got["severity"], "medium")
                    return
                if c == 200 and got.get("status") == "failed":
                    self.fail(got)
                import time
                time.sleep(0.02)
        self.fail("result never became ok")

    def test_missing_result_is_404(self):
        code, body = self.call("GET", f"/result?sha={SHA}")
        self.assertEqual(code, 404)
        self.assertEqual(body["status"], "missing")

    def test_mode_off_rejects_review(self):
        with mock.patch.object(rev, "mode", return_value="off"), \
             mock.patch.object(rev, "has_key", return_value=True):
            code, body = self.call("POST", "/review", payload())
        self.assertEqual(code, 503)
        self.assertEqual(body["status"], "off")


if __name__ == "__main__":
    unittest.main()
