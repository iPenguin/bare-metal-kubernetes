# OpenBao bootstrap runbook

One-time runbook for standing up OpenBao on a fresh Raspberry Pi (the
unseal helper) and on the Kubernetes cluster. Later runs converge idempotently.

The architecture:

- **Pi-OpenBao** (`bao1.clt.milco.casa`): systemd service, pebbledb storage,
  Transit secrets engine only. Auto-unseals itself at boot from a
  root-owned file containing the Shamir keys.
- **Cluster-OpenBao** (`openbao` namespace, 3 replicas, Raft storage):
  auto-unsealed via the Pi's Transit engine. UI behind Traefik with
  Keycloak OIDC.

## What is automated vs. manual

| Step | Command | Notes |
|---|---|---|
| A. Mint internal CA + Pi cert | one-time (already done) | Certs in `vaults/group_vars/all/openbao.yaml` |
| B. Pi OS provisioning | **manual** | SD card, DHCP, SSH |
| C. Install Pi binary + service | `run.yaml --tags openbao-pi` | |
| D+E. Init Pi + auto-persist secrets | `openbao-pi-init.yaml --tags openbao-pi-init` | Writes `openbao_generated.yaml` |
| F. Wire Pi auto-unseal | `run.yaml --tags openbao-pi` | |
| G. Deploy cluster Helm chart | `run.yaml --tags openbao` | |
| H+I. Init cluster + configure auth | `openbao-cluster-init.yaml --tags openbao-cluster-init` | Appends to `openbao_generated.yaml` |
| Set `openbao_client_secret` | **manual** | Keycloak client secret |
| Set MinIO vault vars | **manual** | Before cluster init |
| J. Smoke tests | **manual** | Verify OIDC + Raft |

All sensitive material ends up encrypted in
`vaults/group_vars/all/openbao_generated.yaml` (ansible-vault strings).
`vaults/*` is gitignored; keep that file on the control node only. The
raw capture files (`.openbao-pi-init.json`, `.openbao-cluster-init.json`)
should be shredded only after the vault copy matches the capture. For
`.openbao-cluster-init.json`, run the compare command in section H+I.

## A. Mint the internal CA (one-time, already done)

A dedicated long-lived CA is used **only** for Pi <-> cluster mTLS so
the cluster pods can trust `https://bao1.clt.milco.casa:8200` without
depending on Let's Encrypt or cert-manager. The certs are in
`vaults/group_vars/all/openbao.yaml`.

If certs need to be regenerated:

```bash
cd /tmp/openbao-ca
umask 077

# 1. Root CA, 10y, ED25519
openssl genpkey -algorithm ED25519 -out ca.key
openssl req -x509 -new -nodes -key ca.key -days 3650 -out ca.crt \
    -subj "/CN=OpenBao Internal CA/O=clt.milco.casa"

# 2. Pi server key + CSR
openssl genpkey -algorithm ED25519 -out bao1.key
cat > bao1.cnf <<'EOF'
[req]
distinguished_name = dn
req_extensions = v3_req
prompt = no
[dn]
CN = bao1.clt.milco.casa
[v3_req]
subjectAltName = @alt
extendedKeyUsage = serverAuth
[alt]
DNS.1 = bao1.clt.milco.casa
IP.1  = 10.1.1.20
IP.2  = 127.0.0.1
EOF
openssl req -new -key bao1.key -out bao1.csr -config bao1.cnf

# 3. Sign with the CA
openssl x509 -req -in bao1.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -out bao1.crt -days 3650 -extfile bao1.cnf -extensions v3_req
```

Encrypt each PEM and paste into `vaults/group_vars/all/openbao.yaml`:

```bash
for var in vault_openbao_internal_ca_cert vault_openbao_internal_ca_key \
           vault_openbao_pi_server_cert vault_openbao_pi_server_key; do
    case "$var" in
        *_internal_ca_cert) f=/tmp/openbao-ca/ca.crt ;;
        *_internal_ca_key)  f=/tmp/openbao-ca/ca.key ;;
        *_server_cert)      f=/tmp/openbao-ca/bao1.crt ;;
        *_server_key)       f=/tmp/openbao-ca/bao1.key ;;
    esac
    ansible-vault encrypt_string --name "$var" "$(cat "$f")"
done
```

Securely destroy `/tmp/openbao-ca` once the values are saved.

## B. Provision the Pi OS (manual, out of band)

1. Flash Raspberry Pi OS 64-bit Lite onto the SD card.
2. Set hostname `bao1`, enable SSH, create the `ansible` user with our
   SSH key.
3. Assign static DHCP lease at `10.1.1.20` on the router.
4. Confirm `ssh ansible@bao1.clt.milco.casa` works.

## Pre-flight: set MinIO credentials

Before running the cluster init playbook, set the MinIO credentials used
by the daily Raft snapshot CronJob in `vaults/group_vars/all/openbao.yaml`:

```bash
ansible-vault encrypt_string --name vault_openbao_minio_access_key '<access-key>'
ansible-vault encrypt_string --name vault_openbao_minio_secret_key '<secret-key>'
# paste each block into vaults/group_vars/all/openbao.yaml
```

Reuse the Velero MinIO user or create a dedicated one.

## Pre-flight: create Keycloak OpenBao client

1. In Keycloak, create a client named `openbao` in the `homelab` realm:
   - Client type: OpenID Connect
   - Valid redirect URIs: `https://bao.clt.milco.casa/*`
   - Groups mapper: add `groups` claim to the token
2. Copy the client secret, then encrypt and set it in
   `hosts/group_vars/all/apps.yaml`:

```bash
ansible-vault encrypt_string --name openbao_client_secret '<client-secret>'
# replace the REPLACE_ME_WITH_ansible-vault_encrypt_string placeholder
```

## C. Install Pi binary and service

```bash
ansible-playbook run.yaml --tags openbao-pi
```

The unseal-keyfile task self-skips because `vault_openbao_pi_unseal_keys`
is still empty. The service starts sealed; that is expected.

## D+E. Initialize Pi-OpenBao and persist secrets

```bash
ansible-playbook openbao-pi-init.yaml --tags openbao-pi-init
```

On the first run this playbook:

1. Initializes OpenBao (`-key-shares=5 -key-threshold=3`).
2. Saves the raw JSON to `.openbao-pi-init.json` on the control node.
3. Unseals with 3 of the 5 keys.
4. Enables `transit`, creates `transit/keys/autounseal`.
5. Installs the `autounseal` policy and mints the cluster autounseal token.
6. **Encrypts all three secrets** (`vault_openbao_pi_unseal_keys`,
   `vault_openbao_pi_root_token`, `vault_openbao_pi_autounseal_token`)
   with `ansible-vault encrypt_string` and writes them to
   `vaults/group_vars/all/openbao_generated.yaml`.

Verify the generated file looks sane:

```bash
ansible-vault view vaults/group_vars/all/openbao_generated.yaml
```

Then shred the raw capture:

```bash
shred -u .openbao-pi-init.json
```

## F. Wire Pi auto-unseal

```bash
ansible-playbook run.yaml --tags openbao-pi
```

This pass writes `/etc/openbao/unseal.key` (root-owned, 0400) and the
unseal helper script. Reboot the Pi and confirm the service comes back
unsealed without intervention:

```bash
ssh ansible@bao1.clt.milco.casa sudo systemctl reboot
# wait ~30s
ssh ansible@bao1.clt.milco.casa \
  "BAO_ADDR=https://127.0.0.1:8200 BAO_CACERT=/etc/openbao/tls/ca.crt bao status"
# Sealed should be false
```

## G. Deploy cluster-OpenBao

```bash
ansible-playbook run.yaml --tags openbao
```

Helm installs the chart. The StatefulSet update strategy is `OnDelete`,
so an image bump updates the template without restarting pods until each
pod is deleted. Pods come up sealed until cluster init runs, then
auto-unseal with Transit on the Pi. The Transit auto-unseal token is
already wired in from the helm values.

## H+I. Initialize cluster-OpenBao and configure auth methods

```bash
ansible-playbook openbao-cluster-init.yaml --tags openbao-cluster-init
```

This playbook:

1. Waits for `openbao-0` to be Running.
2. Runs `bao operator init -recovery-shares=5 -recovery-threshold=3`.
3. Waits for Transit auto-unseal to complete (~30s).
4. Encrypts and appends `vault_openbao_cluster_recovery_keys` and
   `vault_openbao_cluster_root_token` to `openbao_generated.yaml`.
5. Enables auth methods: **AppRole**, **Kubernetes**, **OIDC** (Keycloak).
6. Configures OIDC with the `openbao_client_secret` from `apps.yaml`.
7. Creates policies: `admin`, `eso`, `eso-testing`, `raft-snapshot`, and
   `ansible` (AppRole for `community.hashi_vault` lookups of `kv/ansible/*`).
   The `ansible` AppRole `secret_id` TTL is 90 days (`2160h`).
8. Creates the ESO Kubernetes role bound to the `external-secrets` SA,
   `eso-testing` bound to SA `openbao-eso` in `*-testing` namespaces, and
   `raft-snapshot` bound to SA `openbao-raft-snapshot` in the `openbao`
   namespace (`token_ttl=15m`, `token_max_ttl=15m`, policy `raft-snapshot`).
9. Creates the K8s Secret `openbao-raft-snapshot-minio` for snapshot uploads.
10. Enables KV v2 at path `kv/`.

All auth method and policy writes are idempotent (PUT semantics). Auth
`enable` calls are guarded to skip if the path is already in use.
A re-run overwrites the `ansible` policy and AppRole, including
`secret_id_ttl`. It does not remint `secret_id` while
`vault_openbao_ansible_secret_id` is set. Secret IDs issued with
`secret_id_ttl=0` keep that TTL until rotated.

Rotate the `ansible` `secret_id` before the 90-day TTL (and once after
this TTL is first applied):

`.openbao-cluster-init.json` holds `root_token` and `recovery_keys_b64`
and may be the only copy after a rebuild. The play appends to
`openbao_generated.yaml`, so the vault names alone are not enough.
Shred the capture only after the compare command below prints `match`.

```bash
ansible-playbook openbao-cluster-init.yaml --tags openbao-cluster-init \
  -e openbao_rotate_ansible_secret_id=true
```

That mints a new `secret_id`, rewrites the Ansible AppRole block in
`openbao_generated.yaml`, and destroys the previous `secret_id`.
`vaults/group_vars/all/openbao_generated.yaml` is gitignored and stays
on the control node.

If rotation fails after writing `openbao_generated.yaml` and before
destroying the old `secret_id`, check
`bao list auth/approle/role/ansible/secret-id` and revoke any stale
accessors.

Compare the capture with the vault file. The play stores
`root_token` as `vault_openbao_cluster_root_token` and
`recovery_keys_b64` joined by newlines as
`vault_openbao_cluster_recovery_keys`, both as inline `!vault` values.
If a name appears more than once, the last occurrence is the one
Ansible uses. The command prints only `match` or `differ`. Missing
files, missing vars, or decrypt errors print `differ`. Password comes
from `ANSIBLE_VAULT_PASSWORD_FILE` or a prompt.

```bash
python3 - <<'PY'
import getpass, json, os, sys
from pathlib import Path
from ansible.parsing.vault import VaultLib, VaultSecret

def last_vault_block(text, name):
    lines = text.splitlines()
    found = None
    i = 0
    while i < len(lines):
        if lines[i].startswith(name + ":"):
            rest = lines[i].split(":", 1)[1].strip()
            if rest != "!vault |":
                found = None
                i += 1
                continue
            block = ["$ANSIBLE_VAULT;1.1;AES256"]
            i += 1
            if i < len(lines) and lines[i].strip().startswith("$ANSIBLE_VAULT;"):
                block = [lines[i].strip()]
                i += 1
            while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t")):
                block.append(lines[i].strip())
                i += 1
            found = "\n".join(block) + "\n"
            continue
        i += 1
    return found

cap_path = Path(".openbao-cluster-init.json")
vault_path = Path("vaults/group_vars/all/openbao_generated.yaml")
try:
    cap = json.loads(cap_path.read_text())
    vault_text = vault_path.read_text()
    pw_file = os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE")
    password = Path(pw_file).read_text().splitlines()[0] if pw_file else getpass.getpass("Vault password: ")
    lib = VaultLib([("default", VaultSecret(password.encode()))])
    root_blob = last_vault_block(vault_text, "vault_openbao_cluster_root_token")
    keys_blob = last_vault_block(vault_text, "vault_openbao_cluster_recovery_keys")
    if not root_blob or not keys_blob:
        raise ValueError("missing")
    root = lib.decrypt(root_blob).decode()
    keys = lib.decrypt(keys_blob).decode()
    expect_keys = "\n".join(cap["recovery_keys_b64"])
    if root == cap["root_token"] and keys == expect_keys:
        print("match")
    else:
        print("differ")
        sys.exit(1)
except Exception:
    print("differ")
    sys.exit(1)
PY
```

Shred only after that prints `match`:

```bash
shred -u .openbao-cluster-init.json
```

## J. Smoke tests

1. Browse `https://bao.clt.milco.casa` → click "Sign in via OIDC" →
   redirects to Keycloak → back to OpenBao logged in as your user.

2. Check cluster health:
   ```bash
   kubectl -n openbao exec openbao-0 -- bao status
   # HA Enabled: true, Sealed: false, Recovery Seal Type: transit
   printf 'OpenBao token: ' >&2
   read -rs token; printf '\n' >&2
   ```

   ```bash
   printf '%s\n' "$token" | kubectl -n openbao exec -i openbao-0 -- sh -c '
     IFS= read -r BAO_TOKEN || exit 1
     BAO_TOKEN="$BAO_TOKEN" BAO_ADDR=http://127.0.0.1:8200 bao operator raft list-peers
   '
   unset token
   # three voters
   ```

3. Reboot the Pi — cluster pods stay unsealed (token cached), Pi
   re-unseals itself within ~30s.

4. Manually trigger a snapshot to confirm MinIO upload works. The job
   logs in with Kubernetes auth on each run; there is no stored OpenBao
   snapshot token.
   ```bash
   kubectl -n openbao create job --from=cronjob/openbao-raft-snapshot test-snap
   kubectl -n openbao logs -f job/test-snap
   # should upload to minio-local.clt.milco.casa/openbao-snapshots/openbao-raft-snapshots/
   ```
   After a chart or image bump, restart OpenBao pods one at a time so
   the new version takes effect: standbys first (`openbao-active=false`),
   active last (`openbao-active=true`). Wait until each pod is Ready and
   unsealed (`openbao-sealed=false`). Confirm raft membership with
   `bao operator raft list-peers`, passing the token on stdin as above.
   Transit on the Pi unseals them.

5. `kubectl get pods -n external-secrets` — ESO controllers Running.
   `kubectl get clustersecretstore openbao` should be Valid. App
   ExternalSecrets sync from `kv/apps/<namespace>/<secret-name>`.

## App secrets after bootstrap

ClusterSecretStore `openbao` lives in `argo-apps/apps/utils/cluster-secret-store.yaml`.
The `eso` policy can read `kv/apps/*`; the store is closed to `*-testing`
namespaces. Test apps use `openbao-testing` (role and templated policy
`eso-testing`): each `*-testing` namespace reads only `kv/apps/<its namespace>/*`.
New secrets go in `kv/apps/` via ExternalSecret. Import with `scripts/openbao-import-secret.sh <namespace> <secret-name>`.

On a fresh cluster, `scripts/openbao-import-secret.sh` cannot run: those live Secrets do not exist yet. After OpenBao init and before Argo CD syncs apps, either restore a Raft snapshot that already contains the paths, or write each path with `bao kv put`. Create `secret.json` with mode 0600, type the token and press Enter, then paste the second block. Delete `secret.json` only after the put succeeds; if it fails, remove the file by hand. Do not type secret values into the shell.

```bash
printf 'OpenBao token: ' >&2
read -rs token; printf '\n' >&2
```

```bash
set -o pipefail
if {
  printf '%s\n' "$token"
  cat secret.json
} | kubectl -n openbao exec -i openbao-0 -- sh -c '
  IFS= read -r BAO_TOKEN || exit 1
  BAO_TOKEN="$BAO_TOKEN" BAO_ADDR=http://127.0.0.1:8200 bao kv put -mount=kv apps/<namespace>/<secret-name> -
'; then
  rm -f secret.json
fi
unset token
```

Paths:

- `kv/apps/keycloak/keycloak-passwords`
- `kv/apps/lldap/lldap-secrets`
- `kv/apps/minio/minio-credentials`
- `kv/apps/minio/minio-oidc-credentials`
- `kv/apps/argocd/argo-oidc-secrets`

Argo CD starts with local admin (`admin.enabled: true`) if `argo-oidc-secrets` is missing. OpenBao admin uses the root token; OIDC login needs Keycloak. Raft snapshots authenticate with the `openbao-raft-snapshot` ServiceAccount and upload with `openbao-raft-snapshot-minio` from Ansible vault, not `minio-credentials`.

Not yet done: per-namespace KV policies/roles for in-app service logins.
The `ansible` AppRole and its connection settings
(`hosts/group_vars/all/openbao-lookup.yaml`) are ready, but no role uses a
`community.hashi_vault` lookup yet. Lookups should read `kv/ansible/<name>`
(for example `kv/ansible/keycloak-clients`). App secrets stay on `kv/apps/*`
for External Secrets.
