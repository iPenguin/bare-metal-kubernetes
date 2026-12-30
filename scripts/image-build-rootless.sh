#!/usr/bin/env bash
# Build the repo images with rootless BuildKit. No registry login and no push.
set -euo pipefail

rootlesskit_bin=/usr/bin/rootlesskit

install_rootlesskit() {
  local work bin helper
  work=$(mktemp -d)
  curl -fsSL -o "$work/rootlesskit.tgz" \
    "https://github.com/rootless-containers/rootlesskit/releases/download/v${ROOTLESSKIT_VERSION}/rootlesskit-x86_64.tar.gz"
  echo "${ROOTLESSKIT_SHA256}  $work/rootlesskit.tgz" | sha256sum -c
  tar -xzf "$work/rootlesskit.tgz" -C "$work"
  if [ -x "$work/rootlesskit" ]; then
    bin="$work/rootlesskit"
  elif [ -x "$work/bin/rootlesskit" ]; then
    bin="$work/bin/rootlesskit"
  else
    echo "rootlesskit binary missing from the verified tarball" >&2
    exit 1
  fi
  # Ubuntu's rootlesskit profile attaches only to this path.
  install -o root -g root -m 0755 "$bin" "$rootlesskit_bin"
  for helper in rootlesskit-docker-proxy rootlessctl; do
    if [ -x "$(dirname "$bin")/$helper" ]; then
      install -o root -g root -m 0755 "$(dirname "$bin")/$helper" "/usr/bin/$helper"
    fi
  done
  rm -rf "$work"
}

if [ "$(id -u)" -eq 0 ]; then
  test -n "${ROOTLESSKIT_VERSION}" && test -n "${ROOTLESSKIT_SHA256}"
  if ! command -v newuidmap >/dev/null; then
    apt-get update
    apt-get install -y --no-install-recommends uidmap
  fi
  # setuid-root newuidmap lacks CAP_SYS_ADMIN over the new user namespace.
  chmod u-s /usr/bin/newuidmap /usr/bin/newgidmap
  setcap cap_setuid=ep /usr/bin/newuidmap
  setcap cap_setgid=ep /usr/bin/newgidmap
  install_rootlesskit
  if getent passwd 1000 >/dev/null; then
    build_user=$(getent passwd 1000 | cut -d: -f1)
  else
    useradd --uid 1000 --user-group --create-home buildkit
    build_user=buildkit
  fi
  grep -q "^${build_user}:" /etc/subuid || echo "${build_user}:100000:65536" >> /etc/subuid
  grep -q "^${build_user}:" /etc/subgid || echo "${build_user}:100000:65536" >> /etc/subgid
  chown -R "${build_user}:${build_user}" "$GITHUB_WORKSPACE"
  exec runuser -u "$build_user" -- env \
    BUILDKIT_VERSION="$BUILDKIT_VERSION" \
    BUILDKIT_SHA256="$BUILDKIT_SHA256" \
    ROOTLESSKIT_VERSION="$ROOTLESSKIT_VERSION" \
    ROOTLESSKIT_SHA256="$ROOTLESSKIT_SHA256" \
    GITHUB_WORKSPACE="$GITHUB_WORKSPACE" \
    "$GITHUB_WORKSPACE/scripts/image-build-rootless.sh"
fi

test "$(id -u)" -eq 1000
if [ ! -x "$rootlesskit_bin" ] || [ "$(stat -c %u "$rootlesskit_bin")" -ne 0 ]; then
  echo "$rootlesskit_bin is not the root-installed binary" >&2
  exit 1
fi
pin() {
  sed -n "s/^  $1: *//p" "$GITHUB_WORKSPACE/.gitea/workflows/agent-box.yaml" | awk '{print $1; exit}'
}
HELM_VERSION=$(pin HELM_VERSION)
HELM_SHA256=$(pin HELM_SHA256)
KUBECONFORM_VERSION=$(pin KUBECONFORM_VERSION)
KUBECONFORM_SHA256=$(pin KUBECONFORM_SHA256)
CURSOR_AGENT_VERSION=$(pin CURSOR_AGENT_VERSION)
CURSOR_AGENT_SHA256=$(pin CURSOR_AGENT_SHA256)
test -n "$HELM_VERSION" && test -n "$HELM_SHA256"
test -n "$KUBECONFORM_VERSION" && test -n "$KUBECONFORM_SHA256"
test -n "$CURSOR_AGENT_VERSION" && test -n "$CURSOR_AGENT_SHA256"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl -fsSL -o "$work/buildkit.tgz" \
  "https://github.com/moby/buildkit/releases/download/v${BUILDKIT_VERSION}/buildkit-v${BUILDKIT_VERSION}.linux-amd64.tar.gz"
echo "${BUILDKIT_SHA256}  $work/buildkit.tgz" | sha256sum -c
tar -xzf "$work/buildkit.tgz" -C "$work"
export PATH="$work/bin:$work:$PATH"
export XDG_RUNTIME_DIR="$work/run"
mkdir -p "$XDG_RUNTIME_DIR"
"$rootlesskit_bin" --net=host buildkitd --oci-worker-no-process-sandbox --addr "unix://$XDG_RUNTIME_DIR/buildkitd.sock" &
daemon_pid=$!
trap 'kill "$daemon_pid" 2>/dev/null || true; rm -rf "$work"' EXIT
for _ in $(seq 1 30); do
  [ -S "$XDG_RUNTIME_DIR/buildkitd.sock" ] && break
  sleep 1
done
test -S "$XDG_RUNTIME_DIR/buildkitd.sock"
cd "$GITHUB_WORKSPACE"
kubectl_version=$(sed -n 's/^kubernetes_version: *//p' hosts/group_vars/all/versions.yaml)
test -n "$kubectl_version"
buildctl --addr "unix://$XDG_RUNTIME_DIR/buildkitd.sock" build \
  --frontend dockerfile.v0 \
  --local context=. \
  --local dockerfile=. \
  --opt filename=images/agent-box/Dockerfile \
  --opt "build-arg:KUBECTL_VERSION=$kubectl_version" \
  --opt "build-arg:HELM_VERSION=$HELM_VERSION" \
  --opt "build-arg:HELM_SHA256=$HELM_SHA256" \
  --opt "build-arg:KUBECONFORM_VERSION=$KUBECONFORM_VERSION" \
  --opt "build-arg:KUBECONFORM_SHA256=$KUBECONFORM_SHA256" \
  --opt "build-arg:CURSOR_AGENT_VERSION=$CURSOR_AGENT_VERSION" \
  --opt "build-arg:CURSOR_AGENT_SHA256=$CURSOR_AGENT_SHA256"
go_version=$(sed -n 's/^project_box_go_version: *//p' hosts/group_vars/all/versions.yaml | awk '{print $1; exit}')
go_sha256=$(sed -n 's/^project_box_go_sha256: *//p' hosts/group_vars/all/versions.yaml | awk '{print $1; exit}')
test -n "$go_version" && test -n "$go_sha256"
buildctl --addr "unix://$XDG_RUNTIME_DIR/buildkitd.sock" build \
  --frontend dockerfile.v0 \
  --local context=. \
  --local dockerfile=. \
  --opt filename=images/project-box/Dockerfile \
  --opt "build-arg:GO_VERSION=$go_version" \
  --opt "build-arg:GO_SHA256=$go_sha256"
buildctl --addr "unix://$XDG_RUNTIME_DIR/buildkitd.sock" build \
  --frontend dockerfile.v0 \
  --local context=images/ai-base \
  --local dockerfile=images/ai-base \
  --opt filename=Dockerfile
buildctl --addr "unix://$XDG_RUNTIME_DIR/buildkitd.sock" build \
  --frontend dockerfile.v0 \
  --local context=. \
  --local dockerfile=. \
  --opt filename=images/homelab-ops/Dockerfile
