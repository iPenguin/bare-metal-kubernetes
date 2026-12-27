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

mapfile -t collections < <(python3 - "$req_file" <<'PY'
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
)

github_spec() {
  local name=$1 version=$2 tag
  case "$name" in
    ansible.posix) echo "https://github.com/ansible-collections/ansible.posix.git,${version}" ;;
    community.general) echo "https://github.com/ansible-collections/community.general.git,${version}" ;;
    kubernetes.core) echo "https://github.com/ansible-collections/kubernetes.core.git,${version}" ;;
    community.hashi_vault) echo "https://github.com/ansible-collections/community.hashi_vault.git,${version}" ;;
    middleware_automation.keycloak) echo "https://github.com/ansible-middleware/keycloak.git,${version}" ;;
    nn708.openwrt)
      tag=${version#v}
      echo "https://github.com/nn708/ansible-openwrt.git,v${tag}"
      ;;
    *)
      echo "install-ansible-collections.sh: unmapped collection: ${name}" >&2
      return 1
      ;;
  esac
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
  # ansible-galaxy treats a bare https URL as a tarball download. git+ makes it clone the tag.
  ansible-galaxy collection install --no-deps "git+$1" "${path_args[@]}"
}

# Transitive dependencies that Galaxy would normally resolve.
install_git "https://github.com/ansible-collections/community.library_inventory_filtering.git,1.1.5"
install_git "https://github.com/ansible-middleware/common.git,2.0.0"

for spec in "${specs[@]}"; do
  install_git "$spec"
done
