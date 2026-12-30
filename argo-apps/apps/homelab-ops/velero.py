#!/usr/bin/env python3
"""Create or read one Velero Backup with a short-lived token."""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request

NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def request(method: str, url: str, token: str, body: bytes | None = None):
    req = urllib.request.Request(
        url, data=body, method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        return json.load(resp)


def main() -> int:
    action = os.environ.get("ACTION", "")
    name = os.environ.get("NAME", "")
    token_path = os.environ.get("TOKEN_FILE", "")
    if action not in {"backup", "status"} or not NAME_RE.fullmatch(name):
        print("velero input rejected", file=sys.stderr)
        return 1
    token = open(token_path, encoding="utf-8").read().strip()
    base = "https://kubernetes.default.svc.cluster.local/apis/velero.io/v1/namespaces/velero/backups"
    try:
        if action == "status":
            obj = request("GET", f"{base}/{name}", token)
            phase = (obj.get("status") or {}).get("phase", "Unknown")
            print(f"{name}: {phase}")
            return 0
        body = json.dumps({
            "apiVersion": "velero.io/v1",
            "kind": "Backup",
            "metadata": {"name": name, "namespace": "velero"},
            "spec": {"storageLocation": "local"},
        }).encode()
        request("POST", base, token, body)
        print(f"created backup {name}")
        return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
