#!/usr/bin/env python3
"""Fail if images/agent-box/bot-tools.lock is not a hash-locked subset of the playbook lock."""
from __future__ import annotations

import re
import sys
from pathlib import Path

PLAYBOOK_LOCK = Path("roles/bot_tools/files/requirements.lock")
AGENT_LOCK = Path("images/agent-box/bot-tools.lock")
HASH = re.compile(r"^--hash=sha256:([a-f0-9]{64})$")
PKG = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)(?:\s*;\s*(.+))?$"
)


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(path: Path) -> dict[tuple[str, str, str], frozenset[str]]:
    entries: dict[tuple[str, str, str], frozenset[str]] = {}
    current: tuple[str, str, str] | None = None
    hashes: set[str] = set()

    def flush() -> None:
        nonlocal current, hashes
        if current is None:
            return
        if not hashes:
            raise ValueError(f"{path}: {current[0]}=={current[1]} has no --hash=sha256: pins")
        if current in entries:
            raise ValueError(f"{path}: duplicate pin {current[0]}=={current[1]}")
        entries[current] = frozenset(hashes)
        current = None
        hashes = set()

    for lineno, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        continued = line.endswith("\\")
        if continued:
            line = line[:-1].strip()
        if line.startswith("--hash="):
            if current is None:
                raise ValueError(f"{path}:{lineno}: hash without a package pin")
            match = HASH.fullmatch(line)
            if not match:
                raise ValueError(f"{path}:{lineno}: unhashed or invalid pin {line!r}")
            hashes.add(match.group(1))
            if not continued:
                flush()
            continue
        flush()
        match = PKG.fullmatch(line)
        if not match:
            raise ValueError(f"{path}:{lineno}: unhashed or invalid requirement {line!r}")
        current = (normalize(match.group(1)), match.group(2), (match.group(3) or "").strip())
        hashes = set()
        if not continued:
            flush()
    flush()
    if not entries:
        raise ValueError(f"{path}: no pinned packages")
    return entries


def check(playbook: Path, agent: Path) -> list[str]:
    source = parse_lock(playbook)
    subset = parse_lock(agent)
    problems: list[str] = []
    for key, hashes in sorted(subset.items()):
        name, version, marker = key
        label = f"{name}=={version}" + (f" ; {marker}" if marker else "")
        if key not in source:
            problems.append(f"{agent}: {label} is not in {playbook}")
        elif source[key] != hashes:
            problems.append(f"{agent}: {label} hashes do not match {playbook}")
    return problems


def main(argv: list[str]) -> int:
    playbook = Path(argv[1]) if len(argv) > 1 else PLAYBOOK_LOCK
    agent = Path(argv[2]) if len(argv) > 2 else AGENT_LOCK
    try:
        problems = check(playbook, agent)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"{agent}: ok (subset of {playbook})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
