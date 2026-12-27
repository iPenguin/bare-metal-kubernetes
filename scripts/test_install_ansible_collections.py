"""Tests for install-ansible-collections.sh."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "install-ansible-collections.sh"
REQUIREMENTS = ROOT / "requirements.yml"


class InstallAnsibleCollectionsTests(unittest.TestCase):
    def run_script(self, stub: str, requirements: Path, extra: list[str] | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            galaxy = bindir / "ansible-galaxy"
            galaxy.write_text(stub)
            galaxy.chmod(galaxy.stat().st_mode | stat.S_IEXEC)
            log = Path(tmp) / "calls.log"
            env = os.environ.copy()
            env["PATH"] = f"{bindir}:{env['PATH']}"
            env["GALAXY_LOG"] = str(log)
            cmd = [str(SCRIPT), "-r", str(requirements), *(extra or [])]
            proc = subprocess.run(cmd, cwd=ROOT, env=env, text=True, capture_output=True)
            calls = log.read_text().splitlines() if log.exists() else []
            return proc, calls

    def test_requirements_parse_matches_pins(self):
        proc = subprocess.run(
            ["python3", "-c", "import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))['collections'])", str(REQUIREMENTS)],
            check=True, text=True, capture_output=True,
        )
        self.assertIn("ansible.posix", proc.stdout)
        stub = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GALAXY_LOG"
exit 0
"""
        proc, calls = self.run_script(stub, REQUIREMENTS)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls, [f"collection install -r {REQUIREMENTS}"])

    def test_github_fallback_installs_pins_and_dependencies(self):
        stub = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GALAXY_LOG"
if [ "$1" = collection ] && [ "$2" = install ] && [ "$3" = -r ]; then
  exit 1
fi
exit 0
"""
        proc, calls = self.run_script(stub, REQUIREMENTS, ["-p", "/tmp/collections"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("falling back to GitHub", proc.stderr)
        self.assertEqual(calls[0], f"collection install -r {REQUIREMENTS} -p /tmp/collections")
        self.assertEqual(
            calls[1:],
            [
                "collection install --no-deps git+https://github.com/ansible-collections/community.library_inventory_filtering.git,5f70dd8678885157cb186e8b64382a30cab3e12f -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-middleware/common.git,889fc4a79ba8203bb06206095171ee253ffd3bf0 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/ansible.posix.git,e98d9a0756458be1ac710988498000973889075c -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/community.general.git,bfe334c57c3962b6660bfdad1b589cc04223e58a -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/kubernetes.core.git,0eb85c918f08bb1fa3419b3681a27944b9a28768 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/nn708/ansible-openwrt.git,aae1febe39543b0e40afad2a07026ae41fed74c4 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/community.hashi_vault.git,1b1698a6e065d88663c8cd460bdb1998aca00aeb -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-middleware/keycloak.git,e3ca25365a672156d917349f4dd3b762e106a002 -p /tmp/collections",
            ],
        )

    def test_unmapped_collection_fails(self):
        stub = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GALAXY_LOG"
exit 1
"""
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.yml"
            req.write_text("collections:\n  - name: example.unknown\n    version: 1.0.0\n")
            proc, calls = self.run_script(stub, req)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no pinned commit for example.unknown:1.0.0", proc.stderr)
        self.assertEqual(len(calls), 1)

    def test_unpinned_version_fails(self):
        stub = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GALAXY_LOG"
exit 1
"""
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.yml"
            req.write_text("collections:\n  - name: ansible.posix\n    version: 9.9.9\n")
            proc, calls = self.run_script(stub, req)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no pinned commit for ansible.posix:9.9.9", proc.stderr)
        self.assertEqual(len(calls), 1)

    def test_python_parse_failure_aborts(self):
        stub = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$GALAXY_LOG"
exit 1
"""
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requirements.yml"
            req.write_text("collections: [\n")
            proc, calls = self.run_script(stub, req)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
