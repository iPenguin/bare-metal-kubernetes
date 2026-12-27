#!/bin/sh
# Push the verified Gitea master commit to GitHub master. No force push.
# A plain git push already refuses a non-fast-forward update.
set -eu

if [ "${GITHUB_REF:-}" != "refs/heads/main" ]; then
  echo "refusing ref ${GITHUB_REF:-}" >&2
  exit 1
fi
if [ "${GITHUB_ACTOR:-}" != "bmilco" ]; then
  echo "refusing actor ${GITHUB_ACTOR:-}" >&2
  exit 1
fi

workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT
git clone --branch master --single-branch \
  https://git.clt.milco.casa/homelab/bare-metal-kubernetes.git "$workdir/repo"
cd "$workdir/repo"
sha=$(git rev-parse HEAD)
remote_sha=$(git rev-parse origin/master)
if [ "$sha" != "$remote_sha" ]; then
  echo "HEAD is not origin/master" >&2
  exit 1
fi

verified=$(python3 - "$sha" <<'PY'
import json, os, sys, urllib.request
sha = sys.argv[1]
url = "https://git.clt.milco.casa/api/v1/repos/homelab/bare-metal-kubernetes/git/commits/" + sha
req = urllib.request.Request(url, headers={"Accept": "application/json"})
with urllib.request.urlopen(req, timeout=30) as resp:
    data = json.load(resp)
print("true" if (data.get("commit") or {}).get("verification", {}).get("verified") else "false")
PY
)
if [ "$verified" != "true" ]; then
  echo "commit $sha is not verified" >&2
  exit 1
fi

install -d -m 0700 "$workdir/ssh"
printf '%s\n' "$GITHUB_DEPLOY_KEY" > "$workdir/ssh/id"
chmod 0600 "$workdir/ssh/id"
cat > "$workdir/ssh/known_hosts" <<'EOF'
github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl
github.com ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBEmKSENjQEezOmxkZMy7opKgwFB9nkt5YRrYMjNuG5N87uRgg6CLrbo5wAdT/y6v0mKV0U2w0WZ2YB/++Tpockg=
github.com ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXkE2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMjA2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIEs4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+EjqoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/WnwH6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk=
EOF
GIT_SSH_COMMAND="ssh -i $workdir/ssh/id -o IdentitiesOnly=yes -o UserKnownHostsFile=$workdir/ssh/known_hosts -o StrictHostKeyChecking=yes" \
  git push git@github.com:ipenguin/bare-metal-kubernetes.git HEAD:refs/heads/master
echo "pushed $sha"
