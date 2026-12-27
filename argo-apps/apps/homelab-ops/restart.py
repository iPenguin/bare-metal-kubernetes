#!/usr/bin/env python3
"""Restart one allowlisted workload with a short-lived token."""
from __future__ import annotations

import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

NAMESPACES = frozenset({
    "velero", "ai", "dashy", "external-dns", "kubelet-csr-approver",
    "cert-manager", "minio", "nextcloud", "plex", "kube-utils",
})
KINDS = {
    "deployment": "deployments",
    "statefulset": "statefulsets",
    "daemonset": "daemonsets",
}
NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def main() -> int:
    namespace = os.environ.get("NAMESPACE", "")
    kind = os.environ.get("KIND", "")
    name = os.environ.get("NAME", "")
    token_path = os.environ.get("TOKEN_FILE", "")
    if namespace not in NAMESPACES or kind not in KINDS or not NAME_RE.fullmatch(name):
        print("restart input rejected", file=sys.stderr)
        return 1
    token = open(token_path, encoding="utf-8").read().strip()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = json.dumps({
        "spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": stamp,
        }}}},
    }).encode()
    url = (
        "https://kubernetes.default.svc/apis/apps/v1/namespaces/"
        f"{namespace}/{KINDS[kind]}/{name}"
    )
    req = urllib.request.Request(
        url, data=body, method="PATCH",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/strategic-merge-patch+json",
            "Accept": "application/json",
        },
    )
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/ca.crt")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            print(f"restarted {kind}/{name} in {namespace}: HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
