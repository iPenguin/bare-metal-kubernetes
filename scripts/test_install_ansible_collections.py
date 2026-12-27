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
                "collection install --no-deps git+https://github.com/ansible-collections/community.library_inventory_filtering.git,1.1.5 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-middleware/common.git,2.0.0 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/ansible.posix.git,2.2.2 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/community.general.git,14.0.1 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/kubernetes.core.git,6.6.1 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/nn708/ansible-openwrt.git,v0.4.1 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-collections/community.hashi_vault.git,7.1.0 -p /tmp/collections",
                "collection install --no-deps git+https://github.com/ansible-middleware/keycloak.git,3.1.3 -p /tmp/collections",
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
        self.assertIn("unmapped collection: example.unknown", proc.stderr)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
