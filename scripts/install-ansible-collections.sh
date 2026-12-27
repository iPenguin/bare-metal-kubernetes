#!/usr/bin/env bash
# Install Ansible collections from requirements.yml via galaxy.ansible.com.
# If Galaxy is unavailable, install the same pins from GitHub with --no-deps.
set -euo pipefail

req_file=requirements.yml
path_args=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    -r)
      [ "$#" -ge 2 ] || { echo "install-ansible-collections.sh: -r needs a file" >&2; exit 1; }
      req_file=$2
      shift 2
      ;;
    -p)
      [ "$#" -ge 2 ] || { echo "install-ansible-collections.sh: -p needs a path" >&2; exit 1; }
      path_args=(-p "$2")
      shift 2
      ;;
    *)
      echo "install-ansible-collections.sh: unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if ansible-galaxy collection install -r "$req_file" "${path_args[@]}"; then
  exit 0
fi

echo "warning: ansible-galaxy collection install from Galaxy failed; falling back to GitHub pins from ${req_file}" >&2

parsed="$(python3 - "$req_file" <<'PY'
import sys
import yaml

path = sys.argv[1]
data = yaml.safe_load(open(path, encoding="utf-8")) or {}
items = data.get("collections")
if not isinstance(items, list) or not items:
    raise SystemExit(f"{path}: collections must be a non-empty list")
for item in items:
    if isinstance(item, str):
        name, version = item, ""
    elif isinstance(item, dict):
        name, version = item.get("name"), item.get("version")
    else:
        raise SystemExit(f"{path}: unsupported collection entry: {item!r}")
    if not name or version in (None, ""):
        raise SystemExit(f"{path}: collection entry needs name and version: {item!r}")
    print(f"{name}\t{version}")
PY
)"
mapfile -t collections <<< "$parsed"
[ "${#collections[@]}" -gt 0 ] || { echo "No collections found in ${req_file}" >&2; exit 1; }

github_spec() {
  local name=$1 version=$2 key repo sha
  key="${name}:${version}"
  case "$key" in
    ansible.posix:2.2.2)
      repo=https://github.com/ansible-collections/ansible.posix.git
      sha=e98d9a0756458be1ac710988498000973889075c
      ;;
    community.general:14.0.1)
      repo=https://github.com/ansible-collections/community.general.git
      sha=bfe334c57c3962b6660bfdad1b589cc04223e58a
      ;;
    kubernetes.core:6.6.1)
      repo=https://github.com/ansible-collections/kubernetes.core.git
      sha=0eb85c918f08bb1fa3419b3681a27944b9a28768
      ;;
    community.hashi_vault:7.1.0)
      repo=https://github.com/ansible-collections/community.hashi_vault.git
      sha=1b1698a6e065d88663c8cd460bdb1998aca00aeb
      ;;
    middleware_automation.keycloak:3.1.3)
      repo=https://github.com/ansible-middleware/keycloak.git
      sha=e3ca25365a672156d917349f4dd3b762e106a002
      ;;
    nn708.openwrt:0.4.1)
      repo=https://github.com/nn708/ansible-openwrt.git
      sha=aae1febe39543b0e40afad2a07026ae41fed74c4
      ;;
    *)
      echo "install-ansible-collections.sh: no pinned commit for ${key}" >&2
      return 1
      ;;
  esac
  echo "${repo},${sha}"
}

# Validate every requirements.yml name before installing anything from GitHub.
specs=()
for entry in "${collections[@]}"; do
  name=${entry%%$'\t'*}
  version=${entry#*$'\t'}
  if ! spec=$(github_spec "$name" "$version"); then
    exit 1
  fi
  specs+=("$spec")
done

install_git() {
  # ansible-galaxy treats a bare https URL as a tarball download. git+ clones the commit.
  ansible-galaxy collection install --no-deps "git+$1" "${path_args[@]}"
}

# Transitive dependencies that Galaxy would normally resolve.
# community.library_inventory_filtering_v1 1.1.5
install_git "https://github.com/ansible-collections/community.library_inventory_filtering.git,5f70dd8678885157cb186e8b64382a30cab3e12f"
# middleware_automation.common 2.0.0
install_git "https://github.com/ansible-middleware/common.git,889fc4a79ba8203bb06206095171ee253ffd3bf0"

for spec in "${specs[@]}"; do
  install_git "$spec"
done
