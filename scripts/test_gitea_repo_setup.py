"""Tests for Gitea repository setup against a local HTTPS mock."""
from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "gitea_repo_setup.py"
PLAYBOOK = ROOT / "gitea-repo-setup.yaml"
PYTHON = sys.executable


class MockGitea(BaseHTTPRequestHandler):
    state: dict

    def log_message(self, format, *args):  # noqa: A003
        return

    def _send(self, status: int, payload) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        return json.loads(self.rfile.read(length))

    def _visible_rule(self, repo: str, rule: dict) -> dict:
        visible = dict(rule)
        access = set(self.state["repo_teams"].get(repo, [])) | {"Owners"}
        for key in ("approvals_whitelist_teams", "merge_whitelist_teams", "push_whitelist_teams"):
            if key in visible:
                visible[key] = [team for team in visible.get(key) or [] if team in access]
        return visible

    def do_GET(self):  # noqa: N802
        self.state["calls"].append(("GET", self.path))
        path = urlparse(self.path).path.removeprefix("/api/v1")
        if self.state.get("redirect"):
            self.send_response(302)
            self.send_header("Location", self.state["redirect"])
            self.end_headers()
            return
        if path == "/repos/homelab/bare-metal-kubernetes":
            return self._send(200, {"name": "bare-metal-kubernetes", "default_branch": "master"})
        if path == "/repos/homelab/bare-metal-kubernetes/branch_protections":
            if self.state.get("forbid_reference"):
                return self._send(403, {"message": "admin required"})
            return self._send(200, [self.state["reference_rule"]])
        if path == "/orgs/homelab/teams":
            return self._send(200, self.state["teams"])
        if path.startswith("/teams/") and path.endswith("/members"):
            team_id = int(path.split("/")[2])
            return self._send(200, self.state["members"].get(team_id, []))
        if path.startswith("/users/") and path.endswith("/keys"):
            user = path.split("/")[2]
            reads = self.state["key_reads"].get(user, 0) + 1
            self.state["key_reads"][user] = reads
            keys = self.state["keys"].get(user, [])
            if self.state.get("drop_key_on_second_read") and reads > 1:
                keys = []
            return self._send(200, keys)
        if path.startswith("/users/") and path.endswith("/gpg_keys"):
            return self._send(200, [])
        if path.startswith("/repos/homelab/") and path.count("/") == 3:
            repo = path.split("/")[3]
            if repo in self.state["repos"]:
                return self._send(200, self.state["repos"][repo])
            return self._send(404, {"message": "not found"})
        if path.endswith("/branch_protections"):
            repo = path.split("/")[3]
            rules = [self._visible_rule(repo, rule) for rule in self.state["protections"].get(repo, [])]
            return self._send(200, rules)
        if path.endswith("/teams") and path.startswith("/repos/"):
            repo = path.split("/")[3]
            names = self.state["repo_teams"].get(repo, [])
            return self._send(200, [{"name": name} for name in names])
        if "/contents/.gitea/workflows" in path:
            repo = path.split("/")[3]
            files = self.state["workflows"].get(repo, {})
            if path.rstrip("/").endswith("/contents/.gitea/workflows"):
                if not files:
                    return self._send(404, {"message": "not found"})
                return self._send(200, [{"name": name} for name in files])
            name = path.rsplit("/", 1)[-1]
            if name not in files:
                return self._send(404, {"message": "not found"})
            import base64
            content = base64.b64encode(files[name].encode()).decode()
            return self._send(200, {"content": content, "encoding": "base64"})
        return self._send(404, {"message": path})

    def do_POST(self):  # noqa: N802
        self.state["calls"].append(("POST", self.path))
        body = self._read() or {}
        path = urlparse(self.path).path.removeprefix("/api/v1")
        if path == "/orgs/homelab/repos":
            name = body["name"]
            self.state["repos"][name] = {
                "name": name,
                "private": body.get("private"),
                "default_branch": body.get("default_branch"),
                "allow_merge_commits": True,
                "allow_squash_merge": False,
                "allow_rebase": False,
                "allow_rebase_explicit": False,
                "default_merge_style": "merge",
                "default_delete_branch_after_merge": False,
                "default_allow_maintainer_edit": True,
                "has_actions": True,
                "has_pull_requests": True,
            }
            self.state["repo_teams"][name] = ["Owners"]
            self.state["protections"][name] = []
            return self._send(201, self.state["repos"][name])
        if path.endswith("/branch_protections"):
            repo = path.split("/")[3]
            if self.state.get("fail_protection"):
                return self._send(500, {"message": "protection failed"})
            self.state.setdefault("protection_posts", []).append(body)
            self.state["protections"].setdefault(repo, []).append(self._visible_rule(repo, body))
            return self._send(201, body)
        if path.startswith("/admin/users/") and path.endswith("/keys"):
            self.state["key_writes"] = self.state.get("key_writes", 0) + 1
            return self._send(201, body)
        return self._send(404, {"message": path})

    def do_PATCH(self):  # noqa: N802
        self.state["calls"].append(("PATCH", self.path))
        body = self._read() or {}
        path = urlparse(self.path).path.removeprefix("/api/v1")
        if path.startswith("/repos/homelab/") and path.count("/") == 3:
            repo = path.split("/")[3]
            self.state["repos"][repo].update(body)
            return self._send(200, self.state["repos"][repo])
        if self.state.get("fail_patch") and "/branch_protections/" in path:
            return self._send(500, {"message": "patch failed"})
        if "/branch_protections/" in path:
            repo = path.split("/")[3]
            name = path.rsplit("/", 1)[-1]
            rules = self.state["protections"].setdefault(repo, [])
            for index, rule in enumerate(rules):
                if rule.get("rule_name") == name:
                    rules[index] = self._visible_rule(repo, {**rule, **body})
                    return self._send(200, rules[index])
            return self._send(404, {"message": name})
        return self._send(404, {"message": path})

    def do_PUT(self):  # noqa: N802
        self.state["calls"].append(("PUT", self.path))
        path = urlparse(self.path).path.removeprefix("/api/v1")
        if "/teams/" in path and path.startswith("/repos/"):
            repo = path.split("/")[3]
            team = path.rsplit("/", 1)[-1]
            self.state["repo_teams"].setdefault(repo, [])
            if team not in self.state["repo_teams"][repo]:
                self.state["repo_teams"][repo].append(team)
            return self._send(204, None)
        return self._send(404, {"message": path})

    def do_DELETE(self):  # noqa: N802
        self.state["calls"].append(("DELETE", self.path))
        path = urlparse(self.path).path.removeprefix("/api/v1")
        if "/teams/" in path and path.startswith("/repos/"):
            repo = path.split("/")[3]
            team = path.rsplit("/", 1)[-1]
            teams = self.state["repo_teams"].setdefault(repo, [])
            self.state["repo_teams"][repo] = [name for name in teams if name != team]
            return self._send(204, None)
        return self._send(404, {"message": path})


def reference_rule(**overrides):
    rule = {
        "rule_name": "master",
        "enable_push": False,
        "require_signed_commits": True,
        "required_approvals": 1,
        "enable_approvals_whitelist": True,
        "approvals_whitelist_teams": ["Owners", "Approvers"],
        "approvals_whitelist_username": [],
        "dismiss_stale_approvals": True,
        "block_on_rejected_reviews": True,
        "block_on_outdated_branch": False,
        "enable_merge_whitelist": True,
        "merge_whitelist_teams": ["Owners", "Renovate"],
        "merge_whitelist_usernames": ["bmilco"],
        "enable_status_check": True,
        "status_check_contexts": ["pr-checks / *"],
        "block_admin_merge_override": True,
        "push_whitelist_teams": [],
        "push_whitelist_usernames": [],
    }
    rule.update(overrides)
    return rule


class GiteaRepoSetupTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "calls": [],
            "key_reads": {},
            "reference_rule": reference_rule(),
            "teams": [
                {"id": 1, "name": "Owners"},
                {"id": 3, "name": "Bots"},
                {"id": 4, "name": "Renovate"},
                {"id": 5, "name": "Approvers"},
                {"id": 7, "name": "AgentBox"},
            ],
            "members": {
                1: [{"login": "bmilco"}],
                4: [{"login": "svc_renovate"}],
                5: [{"login": "svc_approver"}],
            },
            "keys": {
                "bmilco": [{"title": "brian", "key": "ssh-ed25519 AAAA-bmilco", "fingerprint": "SHA256:bmilco"}],
                "svc_approver": [{"title": "approver", "key": "ssh-ed25519 AAAA-approver", "fingerprint": "SHA256:approver"}],
                "svc_renovate": [{"title": "renovate", "key": "ssh-ed25519 AAAA-renovate", "fingerprint": "SHA256:renovate"}],
            },
            "repos": {},
            "repo_teams": {},
            "protections": {},
            "workflows": {},
        }
        MockGitea.state = self.state
        self.tmpdir = tempfile.TemporaryDirectory()
        cert = Path(self.tmpdir.name) / "cert.pem"
        key = Path(self.tmpdir.name) / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", str(key), "-out", str(cert),
             "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, capture_output=True,
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockGitea)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"https://127.0.0.1:{self.server.server_address[1]}"
        self.ca = str(cert)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def run_setup(self, *extra: str, repo: str = "new-repo", url: str | None = None):
        env = os.environ.copy()
        env["GITEA_TOKEN"] = "test-token"
        env["GITEA_CA_FILE"] = self.ca
        cmd = [PYTHON, str(SCRIPT), "--url", url or self.url, "--repo", repo, *extra]
        return subprocess.run(cmd, cwd=ROOT, env=env, text=True, capture_output=True)

    def writes(self):
        return [call for call in self.state["calls"] if call[0] != "GET"]

    def test_creation_and_rerun_need_update(self):
        first = self.run_setup()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("create homelab/new-repo", first.stdout)
        self.assertIn("reference approval teams not added to the new repo: Approvers", first.stdout)
        repo = self.state["repos"]["new-repo"]
        self.assertTrue(repo["private"])
        self.assertEqual(repo["default_branch"], "main")
        self.assertTrue(repo["allow_squash_merge"])
        self.assertTrue(repo["allow_rebase"])
        self.assertTrue(repo["default_delete_branch_after_merge"])
        self.assertEqual(self.state["repo_teams"]["new-repo"], ["Owners", "Bots", "Renovate", "AgentBox"])
        rules = {rule["rule_name"]: rule for rule in self.state["protections"]["new-repo"]}
        self.assertFalse(rules["main"]["enable_push"])
        self.assertTrue(rules["main"]["require_signed_commits"])
        self.assertEqual(rules["main"]["required_approvals"], 1)
        self.assertEqual(rules["main"]["approvals_whitelist_teams"], ["Owners"])
        self.assertEqual(rules["main"]["merge_whitelist_teams"], ["Owners", "Renovate"])
        self.assertFalse(rules["main"]["enable_status_check"])
        self.assertEqual(rules["renovate/**"]["push_whitelist_teams"], ["Renovate"])
        methods = [call[0] + " " + call[1] for call in self.writes()]
        protect_at = next(i for i, item in enumerate(methods) if item.startswith("POST ") and item.endswith("/branch_protections"))
        renovate_at = next(i for i, item in enumerate(methods) if item.endswith("/teams/Renovate"))
        bots_at = next(i for i, item in enumerate(methods) if item.endswith("/teams/Bots"))
        self.assertLess(protect_at, renovate_at)
        self.assertLess(protect_at, bots_at)
        self.assertEqual(self.state["protection_posts"][0]["merge_whitelist_teams"], ["Owners"])
        refused = self.run_setup()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("already exists", refused.stderr)
        writes = self.writes()
        second = self.run_setup("--update", "true")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("no changes", second.stdout)
        self.assertEqual(self.writes(), writes)
        self.assertEqual(self.state.get("key_writes", 0), 0)

    def test_existing_repo_and_homelab_ops_are_refused(self):
        self.state["repos"]["homelab-ops"] = {"name": "homelab-ops", "default_branch": "main"}
        blocked = self.run_setup("--update", "true", repo="Homelab-Ops")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("homelab-ops", blocked.stderr)
        self.assertEqual(self.writes(), [])

    def test_boolean_options_are_strict(self):
        bad = self.run_setup("--private", "no")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("true or false", bad.stderr)
        self.assertEqual(self.writes(), [])
        created = self.run_setup("--private", "false")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertFalse(self.state["repos"]["new-repo"]["private"])

    def test_http_url_is_rejected_before_a_request(self):
        proc = self.run_setup(url="http://127.0.0.1:9")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("https://", proc.stderr)
        self.assertEqual(self.state["calls"], [])

    def test_redirect_is_refused(self):
        self.state["redirect"] = "https://example.invalid/api/v1/repos/homelab/bare-metal-kubernetes"
        proc = self.run_setup()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("redirect", proc.stderr)
        self.assertEqual(self.writes(), [])

    def test_check_mode_makes_no_writes(self):
        proc = self.run_setup("--check")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("would create homelab/new-repo", proc.stdout)
        self.assertEqual(self.writes(), [])

    def test_ci_checks_use_pull_request_contexts_and_are_preserved(self):
        created = self.run_setup()
        self.assertEqual(created.returncode, 0, created.stderr)
        self.state["workflows"]["new-repo"] = {
            "ci.yaml": "name: ci\non:\n  pull_request:\njobs:\n  test:\n    runs-on: ubuntu-latest\n",
        }
        updated = self.run_setup("--update", "true")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        rule = next(rule for rule in self.state["protections"]["new-repo"] if rule["rule_name"] == "main")
        self.assertEqual(rule["status_check_contexts"], ["ci / test (pull_request)"])
        self.state["workflows"]["new-repo"] = {}
        preserved = self.run_setup("--update", "true")
        self.assertEqual(preserved.returncode, 0, preserved.stderr)
        rule = next(rule for rule in self.state["protections"]["new-repo"] if rule["rule_name"] == "main")
        self.assertTrue(rule["enable_status_check"])
        self.assertEqual(rule["status_check_contexts"], ["ci / test (pull_request)"])

    def test_renovate_merge_whitelist_does_not_precede_main_protection(self):
        proc = self.run_setup()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        methods = [call[0] + " " + call[1] for call in self.writes()]
        protect_at = next(i for i, item in enumerate(methods) if item.startswith("POST ") and item.endswith("/branch_protections"))
        renovate_at = next(i for i, item in enumerate(methods) if item.endswith("/teams/Renovate"))
        self.assertLess(protect_at, renovate_at)
        self.state["fail_patch"] = True
        self.state["repos"].clear()
        self.state["repo_teams"].clear()
        self.state["protections"].clear()
        self.state["calls"].clear()
        self.state["protection_posts"] = []
        failed = self.run_setup(repo="other-repo")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.state["repo_teams"].get("other-repo"), ["Owners"])

    def test_update_protects_main_before_teams_when_default_rule_is_missing(self):
        self.state["repos"]["new-repo"] = {
            "name": "new-repo",
            "private": True,
            "default_branch": "main",
            "allow_merge_commits": True,
            "allow_squash_merge": True,
            "allow_rebase": True,
            "allow_rebase_explicit": True,
            "default_merge_style": "merge",
            "default_delete_branch_after_merge": True,
            "default_allow_maintainer_edit": False,
            "has_actions": True,
            "has_pull_requests": True,
        }
        self.state["repo_teams"]["new-repo"] = ["Owners"]
        self.state["protections"]["new-repo"] = []
        proc = self.run_setup("--update", "true")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        methods = [call[0] + " " + call[1] for call in self.writes()]
        protect_at = next(i for i, item in enumerate(methods) if item.startswith("POST ") and item.endswith("/branch_protections"))
        renovate_at = next(i for i, item in enumerate(methods) if item.endswith("/teams/Renovate"))
        self.assertLess(protect_at, renovate_at)
        self.assertEqual(self.state["protection_posts"][0]["merge_whitelist_teams"], ["Owners"])
        rule = next(rule for rule in self.state["protections"]["new-repo"] if rule["rule_name"] == "main")
        self.assertEqual(rule["merge_whitelist_teams"], ["Owners", "Renovate"])

    def test_protection_failure_removes_teams_added_this_run(self):
        self.state["fail_protection"] = True
        proc = self.run_setup()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.state["repo_teams"].get("new-repo"), ["Owners"])

    def test_missing_key_on_second_read_fails_without_restoring(self):
        self.state["drop_key_on_second_read"] = True
        proc = self.run_setup()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("disappeared", proc.stderr)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.state.get("key_writes", 0), 0)

    def test_reference_read_failure_makes_no_writes(self):
        self.state["forbid_reference"] = True
        proc = self.run_setup()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("branch_protections", proc.stderr)
        self.assertEqual(self.writes(), [])

    def test_approvers_only_allowlist_fails_before_writes(self):
        self.state["reference_rule"] = reference_rule(
            approvals_whitelist_teams=["Approvers"],
            merge_whitelist_teams=["Owners"],
            merge_whitelist_usernames=[],
        )
        proc = self.run_setup()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no reviewer", proc.stderr)
        self.assertEqual(self.writes(), [])

    def test_playbook_check_mode_against_mock(self):
        env = os.environ.copy()
        env["GITEA_TOKEN"] = "test-token"
        env["GITEA_URL"] = self.url
        env["GITEA_CA_FILE"] = self.ca
        vault = Path(self.tmpdir.name) / "vault"
        vault.write_text("ci\n")
        env["ANSIBLE_VAULT_PASSWORD_FILE"] = str(vault)
        proc = subprocess.run(
            ["ansible-playbook", str(PLAYBOOK), "-e", "repo=new-repo", "-e", f"gitea_url={self.url}",
             "-e", "gitea_private=false", "--check", "--diff"],
            cwd=ROOT, env=env, text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("would create homelab/new-repo", proc.stdout)
        self.assertEqual(self.writes(), [])
        self.assertNotIn("test-token", proc.stdout)
        self.assertNotIn("test-token", proc.stderr)


if __name__ == "__main__":
    unittest.main()
