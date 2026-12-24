#!/usr/bin/env bash
# Copy a live Kubernetes Secret into OpenBao at kv/apps/<namespace>/<secret-name>.
# Values go straight from kubectl to bao over stdin and are never printed.
#
# Usage:
#   scripts/openbao-import-secret.sh <namespace> <secret-name>
#   scripts/openbao-import-secret.sh --check <namespace> <secret-name>
# Import prompts for an OpenBao token: sign in to the UI with OIDC and use
# the user menu -> "Copy token".
# --check is read-only. It prints "<key>: match" or "<key>: differ", reports
# keys missing on either side, and exits non-zero on any mismatch or failed read.
# If stdin is not a terminal, --check reads the token as the first stdin line.
set -euo pipefail
set +x

usage() {
  echo "usage: $0 [--check] <namespace> <secret-name>" >&2
  exit 1
}

mode=import
if [ "${1:-}" = "--check" ]; then
  mode=check
  shift
elif [ "${1:-}" != "" ] && [ "${1#-}" != "$1" ]; then
  usage
fi

if [ "$#" -ne 2 ] || [ -z "${1:-}" ] || [ -z "${2:-}" ]; then
  usage
fi
if [ "${1#-}" != "$1" ] || [ "${2#-}" != "$2" ]; then
  usage
fi

ns=$1
name=$2

if [ "$mode" = import ]; then
  read -rsp "OpenBao token: " token
  echo >&2

  {
    printf '%s\n' "$token"
    kubectl -n "$ns" get secret "$name" -o json | jq -c '.data | map_values(@base64d)'
  } | kubectl -n openbao exec -i openbao-0 -- sh -c '
    IFS= read -r BAO_TOKEN
    export BAO_TOKEN BAO_ADDR=http://127.0.0.1:8200
    bao kv put -mount=kv "$0" -
  ' "apps/$ns/$name"
  unset token
  exit 0
fi

if [ -t 0 ]; then
  printf 'OpenBao token: ' >&2
  read -rs token
  printf '\n' >&2
else
  IFS= read -r token || true
fi
if [ -z "${token:-}" ]; then
  echo "empty OpenBao token" >&2
  unset token
  exit 1
fi

if ! k8s_json=$(kubectl -n "$ns" get secret "$name" -o json); then
  echo "failed to read Secret ${ns}/${name}" >&2
  unset token k8s_json
  exit 1
fi

if ! bao_json=$(
  printf '%s\n' "$token" | kubectl -n openbao exec -i openbao-0 -- sh -c '
    IFS= read -r BAO_TOKEN || exit 1
    export BAO_TOKEN BAO_ADDR=http://127.0.0.1:8200
    bao kv get -mount=kv -format=json "$0"
  ' "apps/$ns/$name"
); then
  echo "failed to read OpenBao apps/${ns}/${name}" >&2
  unset token k8s_json bao_json
  exit 1
fi
unset token

if ! printf '%s' "$k8s_json" | python3 -c '
import base64, json, sys

def fail(msg):
    print(msg, file=sys.stderr)
    raise SystemExit(2)

try:
    secret = json.load(sys.stdin)
except Exception:
    fail("failed to parse Secret JSON")

try:
    bao = json.load(open("/dev/fd/3", encoding="utf-8"))
except Exception:
    fail("failed to parse OpenBao JSON")

raw = secret.get("data")
if raw is None:
    raw = {}
if not isinstance(raw, dict):
    fail("Secret JSON missing data map")

try:
    remote = bao["data"]["data"]
except Exception:
    fail("OpenBao JSON missing data")
if remote is None:
    remote = {}
if not isinstance(remote, dict):
    fail("OpenBao JSON missing data map")

local = {}
for key, value in raw.items():
    if not isinstance(value, str):
        fail("Secret JSON has a non-string value")
    try:
        local[key] = base64.b64decode(value, validate=True)
    except Exception:
        fail("Secret JSON has invalid base64")

remote_bytes = {}
for key, value in remote.items():
    if not isinstance(value, str):
        fail("OpenBao JSON has a non-string value")
    remote_bytes[key] = value.encode("utf-8")

if not local and not remote_bytes:
    fail("empty key set")

bad = False
for key in sorted(set(local) | set(remote_bytes)):
    if key not in local:
        print(f"{key}: missing in Secret")
        bad = True
    elif key not in remote_bytes:
        print(f"{key}: missing in OpenBao")
        bad = True
    elif local[key] == remote_bytes[key]:
        print(f"{key}: match")
    else:
        print(f"{key}: differ")
        bad = True

raise SystemExit(1 if bad else 0)
' 3<<<"$bao_json"; then
  unset k8s_json bao_json
  exit 1
fi
unset k8s_json bao_json
