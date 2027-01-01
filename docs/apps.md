# App notes

## Plex

- Media is a static CephFS PV, `plex-nextcloud-media`, of Nextcloud's
  data volume, mounted read-only at `/data/nextcloud`. The pod uses `supplementalGroups: [82]`
  (Nextcloud's fsGroup). Add and organize files in Nextcloud; writing straight
  to CephFS leaves Nextcloud stale until `occ files:scan`.
- Velero backs up only Plex's config. The media is covered by the Nextcloud
  backup, so a Plex restore also needs the Nextcloud volume. If that volume
  was recreated, first update `rootPath` in
  `argo-apps/apps/plex/nextcloud-media-pv.yaml`.
- Claim token is OpenBao `kv/apps/plex/plex-secrets`, key `PLEX_CLAIM`. To claim:
  `kubectl -n plex port-forward svc/plex-plex-media-server 32400:32400` and open
  http://localhost:32400/web. Auth is plex.tv, not Keycloak.
- GPU is required (`nvidia.com/gpu` + RuntimeClass `nvidia`). Affinity prefers
  w4's RTX 3060 (`nvidia.com/gpu.product=NVIDIA-GeForce-RTX-3060-SHARED`), shared
  with Ollama by time-slicing, and falls back to another GPU node when the 3060
  is unavailable. The preference applies only at scheduling time; after w4
  returns, restart Plex to move it back to the 3060.
- If a pod stays on a node that is powered off, taint the node
  `node.kubernetes.io/out-of-service=nodeshutdown:NoExecute`, force-delete the
  pod, and remove the taint when the node returns. Only taint a node that is
  really off; an up-but-unreachable node could keep the RWO volume mapped.
- The ApplicationSet looks up `plex-svc.clt.milco.casa` (MetalLB IP for
  `plex-share`). That name needs the dnsmasq host-record in
  `roles/openwrt/templates/dnsmasq.conf.j2`. Apply OpenWrt DNS before the
  appset can generate the Application. `plex.clt.milco.casa` comes from the
  Ingress via ExternalDNS.

## ExternalDNS

- Writes `domain`/`txtrecord` sections to the router's `/etc/config/dhcp`
  through the LuCI RPC webhook. The openwrt role's `dhcp.j2` overwrites that
  file, so a rerun drops them until the next sync (1m) recreates and commits
  them.
- An apply cut off before `uci commit` leaves records only in the webhook's
  rpcd session (`/var/run/rpcd/uci-*/dhcp`). The webhook still sees them,
  dnsmasq does not, and external-dns logs "up to date". Fix: restart the
  deployment so the webhook logs in to a fresh session.
- The webhook logs in to the router as rpcd user `luci-dns`
  (`roles/openwrt/templates/rpcd.j2`, password `vault_luci_dns_password`, same
  value as OpenBao `kv/apps/external-dns/external-dns-secrets` key
  `openwrt-password`). Its ACL group allows uci `dhcp` only, but LuCI RPC
  (`/cgi-bin/luci/rpc/sys`, `/fs`) accepts any logged-in user and ignores
  rpcd ACLs, so this login is root-equivalent until the webhook moves to `/ubus`.
- `rpcd.j2` owns all of `/etc/config/rpcd`; it also keeps the stock `root`
  login (`$p$root`) for LuCI.
- The luci-dns ACL (`/usr/share/rpcd/acl.d/luci-dns.json`) is listed in
  `/etc/sysupgrade.conf`, so a sysupgrade keeps it.
- Since v0.22 external-dns reads `external-dns.kubernetes.io/*` and ignores the
  legacy `external-dns.alpha.kubernetes.io/*` unless
  `--enable-legacy-annotation-prefix` is set; it isn't here. Service hostnames
  (traefik, traefik-ssh, plex-svc) come from `dnsmasq.conf.j2`.

## AI

- Application `ai-applications` ignores `/spec/replicas` on Deployments and
  StatefulSets (`RespectIgnoreDifferences=true` in `argo-apps/appsets/ai.yaml`).
  `kubectl scale -n ai deploy/<name> --replicas=N` survives Argo auto-sync.
- New workloads still start at the replica count in git (usually 1).
- The Deployments pin `ai-base` as `<yyyymmdd>@sha256:<digest>`, not `:latest`, so a push to `latest` changes nothing live. After an `ai-base` build, bump the tag and digest in each `argo-apps/apps/ai/*.yaml` by hand (digest: `docker manifest inspect` or the registry's `Docker-Content-Digest` header; the project is public to read).
- ComfyUI nodes are added only by pinning them in `argo-apps/apps/ai/scripts/comfy.sh` through a PR: add the directory name, git URL, and a full commit SHA to `NODES`. Then run `argo-apps/apps/ai/scripts/comfy-lock.sh` (needs kubectl access to the comfy pod) and commit the regenerated `comfy-requirements.in`, `comfy-requirements.lock` and `comfy-build-constraints.lock`; do the same when changing `COMFY_VERSION`. On every start, ComfyUI reinstalls its packages from that hash-locked file and builds source packages with the hashed build constraints. Search for nodes at https://registry.comfy.org. Manager is off. `comfyui-loadimagewithsubfolder` and `ComfyUI-Crystools` stay unpinned. On start, every other entry in `custom_nodes` that is not a file tracked by the ComfyUI checkout is moved to `/srv/ai/comfy/custom_nodes.disabled/<name>-<timestamp>`.
- Open WebUI has a PDB (`minAvailable: 1`): scaling to 0 works, but while it runs it blocks node drains.

### GPUs

- w4 RTX 3060 (12 GB): Ollama and Plex, shared by time-slicing (4 slices).
  Ollama requires `nvidia.com/gpu.product=NVIDIA-GeForce-RTX-3060-SHARED`.
  Plex prefers that label and can run on another GPU node when the 3060 is
  unavailable. The other AI apps exclude the 3060.
- w5 RTX 5060 Ti (16 GB): everything else (ComfyUI, trainers).
- `comfy.clt.milco.casa` uses the Dashy oauth2-proxy forwardAuth pattern
  (`argo-apps/apps/ai/middleware.yaml`). In-cluster clients call Service
  `comfy:8188` directly and skip that login.
- ComfyUI accepts TCP 8188 only from Traefik and from pods in namespace
  `project-box` labeled `app.kubernetes.io/name: project-box`
  (`argo-apps/apps/ai/comfy-network-policy.yaml`).
- Time-slicing does not partition VRAM. Ollama stays near 10.4 GiB (see
  `OLLAMA_CONTEXT_LENGTH` in `open-webui-values.yaml`); check `nvidia-smi` on w4
  after changing the model or context.

### Ollama

- Bundled in the Open WebUI release (`ai-applications-ollama`, Service `:11434`,
  ClusterIP, IPv4 only). It serves `qwen2.5-coder:14b` for the PR reviewer and
  Open WebUI. No Ingress; the CiliumNetworkPolicy `ollama` allows 11434 from
  Open WebUI in full, from `renovate-reviewer` only as POST `/api/chat` and
  `/api/generate`, and from `renovate-fixup` and `agent-box` only as POST
  `/api/chat` (Cilium L7). Requests queue: the reviewer, Open WebUI and agent-box
  share the one slot.
- One model resident (`OLLAMA_KEEP_ALIVE=-1`, one parallel request). Callers must
  not send their own `keep_alive`, or they unload it.
- The model comes from `models.pull` at pod start (about 9 GB, a few minutes on
  first pull; the pod stays `ContainerCreating` until it finishes). Ollama cannot
  pin a model by digest, so the tag is the pin. Models on the 100 Gi volume from
  before (llama3, mistral, qwen3:8b) are kept; remove with `ollama rm`.
- Replicas are ignored by Argo: `kubectl -n ai scale deploy/ai-applications-ollama --replicas=1`.
- Pulls need egress to `registry.ollama.ai` and one Cloudflare R2 host; both are
  named in the CiliumNetworkPolicy.

## Gitea repo setup

`gitea-repo-setup.yaml` creates one private `homelab` repo. It reads
branch protection and commit-signing key fingerprints from
`bare-metal-kubernetes` and stops before any write if that read fails.
New repos use `main`, allow merge, squash, and rebase, delete the branch
after merge, and require one approval plus signed commits. Direct pushes
to `main` are off. Teams added by default are Bots, Renovate, and
AgentBox. Owners already has every repo. Approvers and Fixup are not
added. If the default branch has no protection rule, `main` is protected
with Owners first. Teams are added after that, then the rule is updated
to its final form. If the run fails, teams added by that run are removed. `renovate/**` accepts pushes only from Renovate. A new repo has
no required checks. After adding a pull-request workflow, rerun with
`-e gitea_update=true`. Check names use the Gitea form
`workflow / job (pull_request)`. Deploy keys are not copied. The
playbook refuses an existing repo unless `gitea_update=true`, and it
always refuses `homelab-ops`.

```
GITEA_TOKEN=... ansible-playbook gitea-repo-setup.yaml -e repo=NAME --check --diff
```

Run it with an admin token over HTTPS. The reference repo is not
modified, and existing team access is left in place.

## Homelab ops

Manual `workflow_dispatch` jobs on runner label `homelab-ops`, namespace
`homelab-ops`. No dind, no `cluster-admin`, no Ansible, vault, or host keys.
The runner sets `HOME=/data`, so the host-mode workdir and caches stay on
the writable `/data` volume.
Egress is DNS, Gitea via Traefik, the API server, and GitHub SSH only.
The pod sets `ndots` to 1, because musl treats a Cilium DNS REFUSED search
name as a failed lookup. API calls use `kubernetes.default.svc.cluster.local`.
The runner ServiceAccount can mint a 10-minute token for `homelab-ops-restart`
or `homelab-ops-velero`. Restart is `get`/`patch` on Deployments, StatefulSets
and DaemonSets in `ai`, `dashy`, `nextcloud`, `plex` and `kube-utils` only.
Velero access is Backup `get`/`list`/`create` and
BackupStorageLocation/Schedule `get`/`list` in `velero` only.
The AppProject still lists `velero` so that Role can be applied there.
Workflows run only on `homelab/homelab-ops` `main`, and only when `bmilco`
starts them.
The AppProject is bootstrap: apply `argo-apps/bootstrap/homelab-ops.yaml`
before the appset can sync.

Create `homelab/homelab-ops` before the runner starts. Only `bmilco` has
write. No bots and no teams. Protect `main` and require signed commits.
The runner registration token, Actions secret `GITHUB_DEPLOY_KEY`, and the
three workflows live only in that repo. They must not be stored on
`bare-metal-kubernetes`. Reference templates are in
`argo-apps/apps/homelab-ops/example-workflows/`.

One-time setup, not in git:
- Create `homelab/homelab-ops` with the access rules above, then copy the
  three templates into `.gitea/workflows/` in that repo.
- Mint a runner token scoped to `homelab/homelab-ops` and store it in OpenBao
  `kv/apps/homelab-ops/gitea-runner-token`, key `token`.
- Add a GitHub deploy key with write on `bare-metal-kubernetes` and store the
  private key as Actions secret `GITHUB_DEPLOY_KEY` in `homelab/homelab-ops`.
- The runner uses the pinned Harbor image
  `harbor.clt.milco.casa/homelab/homelab-ops`, built from
  `images/homelab-ops`. That image is FROM the pinned
  `docker.gitea.com/runner:3.5.0` image, plus Alpine 3.24 `python3` and
  `openssh-client-default`. `sync-github.sh` is POSIX `sh` and does not
  need `bash`.

## Agent box

A Grok Build worker (`cursor-agent worker start`, My Machines) in namespace
`agent-box`, so agents can work on this repo without a laptop. One StatefulSet
replica; the worker registers as `agent-box` and works in a clone of
`homelab/bare-metal-kubernetes` on a 20Gi `ceph-block` PVC (`/workspace`).
The init container also clones `homelab/external-dns-openwrt-webhook` beside
that checkout.

- Isolation: RuntimeClass `gvisor` (runsc), restricted PSS, non-root, read-only
  root filesystem, no capabilities. No SSH keys or vault password in the pod.
- RBAC: ClusterRole `agent-box-read`, get/list/watch only, on pods, services,
  endpointslices, events, PVCs, nodes, Deployments, StatefulSets, DaemonSets,
  ReplicaSets, Jobs, CronJobs, Ingresses, NetworkPolicies,
  CiliumNetworkPolicies, CiliumClusterwideNetworkPolicies, Argo CD
  Applications and ApplicationSets, ExternalSecrets, CRDs, and Velero
  backups, schedules, restores, PodVolumeBackups, BackupStorageLocations and
  VolumeSnapshotLocations. No Secrets, ConfigMaps, `pods/exec` or cluster-wide
  `pods/log`. `pods/log` get is a Role in `velero`, `ai`, `dashy`,
  `external-dns`, `kubelet-csr-approver`, `cert-manager`, `minio`,
  `nextcloud`, `plex` and `kube-utils` only. The bootstrap
  AppProject lists those destinations and Role/RoleBinding; it is not
  Argo-synced, so apply `argo-apps/bootstrap/agent-box.yaml` when that
  whitelist changes. Applies, playbook runs and merges stay with a human.
- Egress (CiliumNetworkPolicy `agent-box`): DNS for the listed names only,
  Gitea, Harbor, `minio-local`, `bao` and `sso` via Traefik on 8443, limited
  to those TLS server names, the API server, Ollama (POST `/api/chat`), the
  Grok Build worker hosts, and the public HTTPS whitelist in that policy.
  No ingress. This is not an exfiltration barrier: `toFQDNs` on S3 and CDN
  hostnames allows the resolved IPs, which other tenants' buckets share,
  and Gitea itself accepts pushes. An allowed SNI with another Host header
  still reaches shared Traefik TLS.
- Git: commits as `svc_agentbox <agentbox@milco.casa>`, SSH-signed
  (`gpg.format=ssh`). Gitea auth is a credential helper reading the mounted
  token. Ollama is `$OLLAMA_HOST`.
- Image: `images/agent-box` (python slim, git, kubectl at `kubernetes_version`,
  helm, kubeconform, shellcheck, the pr-checks lint tools, Grok Build CLI), built by
  `.gitea/workflows/agent-box.yaml` on `docker-build` on push to master. Each
  build pushes one new tag, `<cli version>-<yyyymmddHHMM>`, and prints its digest.
  Pull requests that touch an image build it with the SHA-256-verified
  BuildKit `v0.35.2` and RootlessKit `v3.4.0` release tarballs on
  `rootless-build` (`.gitea/workflows/image-build.yaml`). The job installs
  RootlessKit at `/usr/bin/rootlesskit` so Ubuntu's `rootlesskit` profile
  attaches, then builds as uid 1000. `newuidmap` and `newgidmap` use file
  capabilities instead of setuid. Those jobs do not log in to Harbor
  and do not push. The job stays unprivileged and has no Docker socket. The later isolation path is CRI-O 1.37 `hostUsers: false`.
  The CLI has no versioned release feed; bump `CURSOR_AGENT_VERSION` and its
  sha256 by hand from `https://cursor.com/install`, at least 48h after its
  release, and check the tarball hash from a second network (not the one that
  produced the pin) before committing. Renovate PRs for
  `harbor.clt.milco.casa/homelab/*` get a `risk-floor/high` label.
  `allowedVersions` limits `ai-base` to `YYYYMMDD` and `agent-box` to
  `<cli version>-<yyyymmddHHMM>`, so the `unpinned` placeholder is not a
  proposed version.
- Probes use `/healthz` on 8080; `/readyz` returns 503 while a session runs.
  `--idle-release-timeout=0` keeps the worker registered.

### Admin prerequisites

Not in git; an owner does these before the first scale-up. Harbor tag
immutability and the scoped robot are mandatory before `replicas: 1` and
must be confirmed in the Harbor UI.

- Gitea: local Bot user `svc_agentbox`, email `agentbox@milco.casa` (not in
  lldap), alone in its own team with write on `bare-metal-kubernetes` and
  `external-dns-openwrt-webhook` only (not Bots, which has write on other
  repos). `renovate` and `footlamp` stay read-only. Branch write only: no
  merge and no protection changes. Add the signing key's public half to it as
  an SSH key and verify it; Gitea shows commit signatures as verified only
  after that verification. Mint a token scoped `write:repository` and
  `write:issue`, with an expiry (90 days or less).
- `renovate/**` push protection (read 2026-12-06, America/New_York): the rule
  has push-whitelist on, and the whitelist is team Renovate only.
  `svc_agentbox` is not on it, so it cannot push to `renovate/**`. Re-check
  if that rule changes.
- Gitea branch protection on `main` of `external-dns-openwrt-webhook` and
  `renovate`, and on `master` of `footlamp`. Confirm `main` protection before
  granting `svc_agentbox` write on `external-dns-openwrt-webhook`.
- Harbor (confirm in the UI before `replicas: 1`):
  - Tag immutability on `homelab/agent-box` (all tags) and on
    `homelab/ai-base` for dated tags only (rule `2*`; `latest` is still pushed
    on every build). A same-day `ai-base` rebuild then fails to push its dated
    tag; re-run it the next day.
  - A push robot scoped only to `homelab/agent-box` and `homelab/ai-base`.
    Confirm in the UI that this robot cannot delete immutable tags.
- The Harbor robot credentials (`HARBOR_USERNAME`, `HARBOR_PASSWORD`) are org
  Actions secrets. Any branch workflow in a repo those secrets are available
  to can read them. `check-runner-labels.py` only guards pull-request
  workflows in this repo. Immutable tags, the digest pins in
  `argo-apps/apps/ai/*.yaml` and the scoped robot limit what such a run can
  overwrite.

### Alternative: fork model

Instead of giving `svc_agentbox` write on this repo, the worker can clone a
fork it owns, push branches there, and open PRs against
`bare-metal-kubernetes`. That keeps org Actions secrets, the `docker-build`
runner (registered only to this repo), and write on this repo out of the pod.
Not implemented; an option if the residual `on: push` workflow risk is
unacceptable.

### Grok Build key

The worker needs a personal key (My Machines takes nothing else; service
account keys only start pool workers, an Enterprise feature). Its permissions
cap what the key can do, not what it spends: the docs describe no per-key
spend cap. Spend is limited by the account's monthly additional usage limit
(Spending caps, `docs.grok.com/x-subscription/spending-caps`); set it.

- Create a fine-grained key just for this pod: name `agent-box`, only the
  permission "Sign in to the Cursor CLI and SDK", expiry 30 days
  (`docs.grok.com/build/agents-window/security/api-keys`). Agent shells
  inherit `CURSOR_API_KEY`, so never reuse your everyday key.
- Rotate: **Rotate key** in Grok Dashboard > API Keys (the old secret stops
  at once), write the new one to `kv/apps/agent-box/grok-build-api-key`, then
  restart the pod (`kubectl -n agent-box delete pod agent-box-0`); the env var
  is read at pod start. Do this every 30 days and whenever the pod is suspect.
  Check "Last used" and the key's audit log for use you don't recognise.
- Later option: short-lived user-scoped tokens (`POST /v1/sub-tokens`, 1 hour,
  read with `--auth-token-file`) need an Enterprise service account key.

OpenBao keys (`kv/apps/agent-box/...`):
- `grok-build-api-key`, key `api-key`: the key above.
- `gitea-token`, key `token`: the `svc_agentbox` token.
- `signing-key`, key `private-key`: OpenSSH ed25519 key, no passphrase.

Bring-up order:
1. CRI-O 1.37+ (gVisor's CRI-O guide minimum).
2. `ansible-playbook run.yaml --tags crio`: with `crio_version` >= 1.37 the crio
   role installs gVisor (`gvisor_version`, checked against `gvisor_sha256`) on
   workers under `/opt/gvisor/<version>` and adds runtime `runsc`
   (`/etc/crio/runsc.toml`, `/etc/crio/crio.conf.d/20-gvisor.conf`) and a
   crio.service `KillMode=process` drop-in (cri-o#10495), restarting CRI-O.
   With `crio_version` 1.37.5 the next run installs these and restarts CRI-O
   on every worker (w1-w5), so run it per node (`--limit <node>`) with that
   node drained. `-e crio_gvisor_enabled=true` forces it below 1.37.
   `crio status config` should show the runsc runtime. A pod with
   `runtimeClassName: gvisor` on a node without runsc fails; it does not
   fall back to runc.
   `ansible-playbook run.yaml --tags crun-tun` writes
   `/etc/crio/crio.conf.d/30-crun-tun.conf` on workers and restarts CRI-O.
   `--tags crio` does the same as part of the full CRI-O role. The drop-in
   adds runtime handler `crun-tun`, a copy of crun whose
   `allowed_annotations` also include `io.kubernetes.cri-o.Devices`.
   RuntimeClass `crun-tun` is in the utils app. Run that Ansible tag
   before Argo syncs the projects runners.
   gVisor is pinned to 20261019.0 (see `versions.yaml`); newer releases fail
   on CRI-O 1.37. Check gVisor security releases manually while pinned, and
   remove the version pin and `renovate.json` cap together once `cri-o#10610`
   is fixed.
3. Do the admin prerequisites and fill the OpenBao keys. Confirm Harbor
   immutability and the scoped robot in the Harbor UI, including that the
   robot cannot delete immutable tags, before the next step.
4. Image refs in `statefulset.yaml` are `<tag>@sha256:<digest>` from the
   `agent-box` workflow log; `replicas` is 1. To roll a new image, set both
   refs to the new pair, only after the Harbor checks in step 3. Never scale
   or roll with a bare tag.
5. The worker appears under My Machines in the Grok Build agent picker.

If the pod is suspect (prompt injection, odd pushes): delete it
(`kubectl -n agent-box delete pod agent-box-0`; the replacement gets a new
service account token, which invalidates the old one), then revoke the Gitea
token and the Grok Build key and replace the signing key. Delete stray
branches the account pushed.

Not deployed: kagent and Agent Substrate. Both need Kubernetes 1.37, a
PostgreSQL 15+ the charts don't provide, and CA/JWT pools made imperatively with
the `kubectl ate` plugin, so they don't fit Argo as-is.

## Project box

A Grok Build worker in namespace `project-box`, separate from `agent-box`.
The ServiceAccount mounts no token and has no RBAC. The StatefulSet uses
RuntimeClass `gvisor`, restricted pod security, and a 20Gi `ceph-block`
PVC at `/workspace`. Git sets `replicas: 0`. Application `project-box`
ignores `/spec/replicas`, so `kubectl -n project-box scale statefulset/project-box --replicas=1`
survives auto-sync. Keep replicas 0 until the secrets exist and
CiliumNetworkPolicy `project-box` is synced; scale to 1 only after that.
The init container clones `svc_projectbox/project-box-state` for `--worker-dir`.
There is no project clone list. The worker clones or fetches a granted
repo into `/workspace/<repo>` on demand. Git commits as `svc_projectbox`.
`svc_projectbox` must have no homelab org or team membership and no
collaborator rights, and its signing key must not be on any homelab account.
Egress is DNS for `git.clt.milco.casa`, the Grok Build worker hosts,
the Go module hosts, and `comfy.ai.svc.cluster.local`, Gitea through
Traefik on 8443 with SNI `git.clt.milco.casa`, those hosts on 443, and
ComfyUI on 8188. No ingress. This is not an
exfiltration barrier: `toFQDNs` on `storage.googleapis.com` and the S3
hosts allows the resolved IPs, which other tenants' buckets share, and
Gitea itself accepts pushes.
The Go image is `images/project-box`, FROM the pinned agent-box image,
with Go `project_box_go_version` and Debian `ffmpeg` `FFMPEG_VERSION`.
The image installs pinned Debian `git-lfs` and enables the LFS filters in `/etc/gitconfig`.
The StatefulSet pins that image as `tag@sha256`. gopls, govulncheck, and golangci-lint are not installed.
Apply `argo-apps/bootstrap/project-box.yaml` when that whitelist changes.

OpenBao keys (`kv/apps/project-box/...`):
- `grok-build-api-key`, key `api-key`
- `gitea-token`, key `token`
- `signing-key`, key `private-key`. The ExternalSecret trims it and stores
  exactly one trailing newline, which `ssh-keygen` requires.

Bootstrap, once, outside this repo:
- Create `svc_projectbox` and private repo `svc_projectbox/project-box-state`.
- Token scopes `write:repository` and `write:issue`, expiry 90 days or less.
  OpenSSH ed25519 signing key, public half on `svc_projectbox`.
- Dedicated Grok Build API key for worker `project-box`.
- Write the three OpenBao paths above. Apply the AppProject, then scale
  only after the secrets exist and the network policy is synced.

Repo grants: a team with branch write only on granted project repos.
Protect `main`, require signed commits and approvals, and deny bot pushes
to `main`. Adding a project repo is a Gitea grant, not a change here.
On a granted repo, secret-bearing workflows run only on `main`, tags, or
`workflow_dispatch`, never on `push` to other branches or on `pull_request`
from bot branches. Granted repos have no deploy-capable runners and no org
secrets. `svc_projectbox` and its team stay off the approval and merge
whitelists, so its approvals don't count.

A project whose files live on another computer can work on this worker,
or sync a git bundle or branch through the worker and push from there.

## AI trainers

ai-toolkit and sd-scripts (kohya) run as Deployments in `ai`. Training
configs, recipes, and prompts do not belong in this repo.

- Stop ComfyUI before training (scale to 0); a 16 GB GPU can't hold both.
- Blackwell (sm_120) needs cu128+ torch. ai-toolkit pins cu130 and Python 3.12
  (scipy pin has no 3.13 wheels). sd-scripts uses branch `main`; skip its
  README torch 2.6/cu124 pin.
- ai-toolkit Flux needs the diffusers folder, not the ComfyUI single file:
  `/srv/models/diffusers/FLUX.1-Krea-dev` (gated, HF read token, ~33 GB).
  Output: `/srv/models/loras/aitk`. UI port 8675 needs `AI_TOOLKIT_AUTH` if exposed.
- kohya uses the ComfyUI files under `/srv/models` (Flux UNet, clip_l, t5xxl,
  ae). Output: `/srv/models/loras/kohya`. Caches go next to the training
  images, so that folder must be writable.
- Run: `kubectl -n ai exec -it deploy/<sd-scripts|ai-toolkit> -- bash`, then
  the run script under `/srv/ai/<app>/config/`.

## Nextcloud

- Preferred node affinity: high, then medium. Can schedule anywhere else
  (data is on CephFS RWX).

## Harbor

- Registry and jobservice use `updateStrategy.type: Recreate` because their
  PVCs are RWO ceph-block.
- Ingress is Traefik (`harbor.clt.milco.casa`); `/v2/` is sent to
  harbor-core, which proxies the registry. The chart's nginx-style
  `proxy-body-size` annotations are kept but Traefik ignores them. Large
  `docker push` uploads need
  `ports.websecure.transport.respondingTimeouts.readTimeout` in
  `argo-apps/apps/traefik/values.yaml`. Traefik's 60s default is too short;
  5m covers the ~237 MiB layer, which needs ~3.5 min at the observed rate.
- Internal DB password is OpenBao `kv/apps/harbor/harbor-secrets`, key
  `password` (same ExternalSecret as the admin password and secretKey).
  Chart 1.19.5 has no `database.internal.existingSecret`; core/exporter use
  `database.external.existingSecret` while type stays internal, and the DB
  pod gets `POSTGRES_PASSWORD` via `extraEnvVars`. The chart still emits
  `harbor-database` with its default password; that value is unused at runtime.

## Gitea

- Git LFS is enabled. Objects stay on the shared PVC at `/data/git/lfs`, and Velero backs that PVC up. Per repo, run `git lfs install`, then `git lfs track` the file types you need.
- Before merge, create the LFS JWT secret. The path must exist because the `secretKeyRef` is required. This pipes the value into OpenBao without printing it: `kubectl -n gitea exec deploy/gitea -c gitea -- gitea generate secret LFS_JWT_SECRET | bao kv put kv/apps/gitea/gitea-lfs-jwt lfs-jwt-secret=-`. ExternalSecret `gitea-lfs-jwt` supplies `GITEA__server__LFS_JWT_SECRET`, and `init-app-ini` writes it to `app.ini` on every start.
- Valkey password is OpenBao `kv/apps/gitea/gitea-valkey`, key
  `valkey-password`. ExternalSecret `gitea-valkey` also templates `CONN_STR`
  for cache/session/queue (`GITEA__CACHE__HOST`, `GITEA__SESSION__PROVIDER_CONFIG`,
  `GITEA__QUEUE__CONN_STR`). The valkey subchart uses `auth.existingSecret`.
  Set `valkey.global.valkey.password` to empty so the parent chart does not
  bake its default into `gitea-inline-config`.
- Actions runners: four releases of the `actions` chart, plus
  `gitea-actions-projects`. Each chart release has its own dind and a 50Gi
  `docker-data` emptyDir. Each has CPU and memory limits and stays on
  medium workers. Placement prefers non-GPU nodes and falls back to a GPU
  medium worker when one is out. The default, build, and docker runners
  use required pod anti-affinity on
  `clt.milco.casa/actions-runner-placement=exclusive`, so those three stay
  on separate nodes. The rootless runner is labeled `shared`, prefers a
  medium node with no other runner, and may share a node with the default
  or docker runner. Required anti-affinity keeps it off the build runner
  in both directions, because that runner's jobs receive the Harbor push
  credentials. It has no extra tolerations. This sharing is temporary
  while `w4` is down. Revert it and reschedule the rootless runner once
  `w4` returns; anti-affinity does not move a pod that is already running.
  - `gitea-actions` (`actions-values.yaml`): homelab org token, labels
    `ubuntu-*`, 4 slots. It runs PR jobs, so jobs get no Docker socket
    (`docker_host: "-"`) and can't use `docker build` or `docker run`.
    Jobs keep default seccomp, AppArmor, and masked `/proc` and `/sys`.
    The token is OpenBao `kv/apps/gitea/gitea-runner-homelab-token`, key
    `token`. `.runner` is on the `data-runner` PVC. An init container
    deletes it only when that token's fingerprint changes.
  - `gitea-actions-projects` (`runner-projects-cronjob.yaml`): projects
    org only, label `projects-docker` only. Capacity 1. Rootless DinD,
    jobs unprivileged, no host socket. `DOCKER_HOST` is
    `unix:///run/user/1000/docker.sock`. The runner container sets
    `HOME=/data`, so the action clone cache is `/data/.cache/act`.
    Chart 0.1.4 hardcodes privileged
    dind, so this runner is not that chart. Not gVisor: rootless dockerd
    under runsc does not support the bridge networks. The dind container
    alone sets seccomp Unconfined, `procMount: Unmasked`,
    and `allowPrivilegeEscalation`. Those relaxations are acceptable only
    with `hostUsers: false`. The dind sidecars use Ubuntu's `rootlesskit`
    AppArmor profile so the nested user namespace is allowed. Both
    projects pods use RuntimeClass `crun-tun` and the pod annotation
    `io.kubernetes.cri-o.Devices: "/dev/net/tun"`. CRI-O adds that device
    to every container in the pod; only dind needs it, for slirp4netns.
    Run `ansible-playbook run.yaml --tags crun-tun` before Argo syncs
    these pods. ValidatingAdmissionPolicy `crun-tun-projects-runners`
    rejects any other pod that sets RuntimeClass `crun-tun` or the
    Devices annotation. The gitea
    namespace has no Pod Security label, which is why admission allows
    the pod. The CronJob runs every
    minute with `concurrencyPolicy: Forbid`. Each pod starts dind as a
    native sidecar, registers with `gitea-runner register --ephemeral
    --token-file` from a read-only Secret mount, runs one job, and exits.
    The Job uses `restartPolicy: Never` and `backoffLimit: 0`. When the
    runner exits, the sidecar stops and the emptyDirs are destroyed, so
    the next job gets a new pod. One pod may idle until a job arrives.
    If a pod dies after registration, Gitea keeps that ephemeral runner
    until it goes offline. The registration token is read from the file
    and is not placed in argv or the environment. `run.sh` is not used,
    because runner 3.5.0 `run.sh` passes the token on argv. Token:
    OpenBao `kv/apps/gitea/gitea-runner-projects-token`, key `token`.
  - `gitea-actions-projects-ubuntu`: same org token, labels `ubuntu-*`,
    and `docker_host: "-"`. `docker://` labels still need a daemon, so
    this StatefulSet has its own rootless dind sidecar under
    `hostUsers: false`, with the same dind restrictions. Jobs do not
    receive the socket. A StatefulSet is enough here because a job cannot
    drive that daemon. The runner registers with `--token-file`.
    Projects jobs use `runs-on: projects-docker` or `ubuntu-*`. On
    `projects-docker`, `docker build` with `DOCKER_BUILDKIT=1`,
    `create`/`cp`/`start`, `--network none`, user-defined bridges,
    privileged containers, host networking, registry push, and buildx
    all work inside that job's daemon. They do not reach the node. The
    host socket is not available. Projects repos should keep secrets
    only on main-only jobs.
  - kubelet `podPidsLimit: 4096` is in the kubeadm init config for a new
    cluster. Existing nodes are updated by BrianM with
    `ansible-playbook run.yaml --tags kubelet-pids --check --diff`, then
    the same command without `--check` and with `--forks 1`. The task
    sets the value in `kube-system/kubelet-config` and in each node's
    `/var/lib/kubelet/config.yaml`, and restarts kubelet only when the
    node file changes.
  - `gitea-actions-build` (`actions-build-values.yaml` on top of it): label
    `docker-build`, 1 slot, jobs get the socket. Only `ai-base` and `agent-box` use it, never
    on `pull_request`; `scripts/check-runner-labels.py` fails pr-checks
    otherwise, and on any workflow here using `docker`. The shared `docker`
    runner is not used for unmerged branches. The
    token is repo-scoped to `homelab/bare-metal-kubernetes`. Mint it in the
    repo's Settings > Actions > Runners and store it in OpenBao at
    `kv/apps/gitea/gitea-runner-build-token`, key `token`.
  - `gitea-actions-rootless` (`actions-rootless-values.yaml` on top of
    `actions-values.yaml`): label `rootless-build`, 1 slot, jobs get no
    Docker socket (`docker_host: "-"`) and stay unprivileged. Runner config
    sets seccomp, AppArmor, and system paths unconfined so rootless
    BuildKit can create a user namespace. The image build installs
    RootlessKit at `/usr/bin/rootlesskit`; that path needs no host change.
    `ansible-playbook run.yaml --tags apparmor` removes the unused
    rootless-build profile and restores
    `kernel.apparmor_restrict_unprivileged_unconfined=0` where the old
    sysctl file exists. It prefers its own medium node and may
    share one with the default or docker runner, not the build runner.
    Only `image-build.yaml` uses this label;
    `scripts/check-runner-labels.py` fails pr-checks otherwise. The token is
    repo-scoped to `homelab/bare-metal-kubernetes`. Mint it in the repo's
    Settings > Actions > Runners and store it in OpenBao at
    `kv/apps/gitea/gitea-runner-rootless-token`, key `token`.
  - `gitea-actions-docker` (`actions-docker-values.yaml`): label `docker`,
    1 slot, its own dind, jobs get the socket, no secrets. For app repos
    whose CI needs Docker (`runs-on: docker`). Org-scoped to `homelab`; token
    in OpenBao at `kv/apps/gitea/gitea-runner-docker-token`, key `token`.
    Gitea gives a job to whichever matching runner polls first, so it can't
    reuse `ubuntu-*`. Use it only for jobs triggered by `push` to the repo's
    default branch, never `pull_request`: anyone who controls the job controls
    a privileged dind. Keep lint and tests on `ubuntu-*`.
  - Build, docker, and rootless runners run `post-task.sh`
    (`runner-post-task-configmap.yaml`) after every job. It removes all of
    dind's containers, images, volumes and build cache before the next job,
    so builds start cold. It doesn't help once a job escapes dind to the node.
  - Chart runners use ServiceAccount `gitea-actions-runner`. The projects
    runners use `gitea-actions-projects`. Both disable token automount.
  - CiliumNetworkPolicy `gitea-actions-runner` (`runner-network-policy.yaml`)
    lets the chart runners reach only DNS, Traefik and public addresses. It
    denies CiliumCIDRGroup `gitea-actions-runner-deny`, the LAN's public
    IPv6 /64, which the `gitea` role creates (`--tags gitea`) because the
    prefix is vaulted. The router's public WAN addresses stay reachable.
    The projects runners share their own policy: DNS, Traefik 8443 with
    SNI `git.clt.milco.casa`, and public addresses on ports 80 and 443 only.
  - Runner, dind and job images are pinned as `tag@digest`, and a custom
    manager in `renovate.json` updates them.
- Commit signing: Gitea signs web UI commits, merges and API commits as
  `MilcoBot` with an SSH key so GitHub shows them verified. OpenBao
  `kv/apps/gitea/gitea-signing-key` holds `privateKey` (OpenSSH, no passphrase),
  `publicKey` and `email`. Add the public key to the GitHub account with
  `email` verified, as a Signing key.

## Dashy

`argo-apps/apps/dashy` (TrueCharts chart, multi-source ApplicationSet; the app
directory is a kustomization holding the CiliumNetworkPolicy and the forwardAuth
Middleware) at `dashy.clt.milco.casa`. Dashy v3+ reads and writes
`/app/user-data/conf.yml` on the `user-data` PVC (ceph-block). Edit the
dashboard in the UI. That live file, plus in-place copies under
`/app/user-data/config-backups`,
is the only copy of the UI-edited config; it is not backed up anywhere else.
The `configmap.dashy-conf` block in `values.yaml` is only a first-start seed
(`persistence.conf` mounted at `/seed/conf.yml`); an initContainer copies it
to the PVC when that file is missing, empty, or not writable, and never
overwrites a non-empty writable file, so UI edits survive restarts. Argo does
not own the live config. To reset to the git seed, delete
`/app/user-data/conf.yml` and restart the pod
(`kubectl -n dashy rollout restart deploy/dashy`). Public repo: no credentials
or unlisted URLs in the seed.

The image is pinned `4.10.4@sha256:...` in `values.yaml` (Renovate
helm-values bumps the tag and digest). The container runs as uid 1000
with a read-only root filesystem (`/tmp`, `/var/logs`, `/var/run` are
chart emptyDirs), RuntimeDefault seccomp and no service account token.
`network-policy.yaml` allows ingress from Traefik on 8080 and egress to
cluster DNS only; when adding items with `statusCheck`, add the matching egress
rule in the same change. The seed leaves `statusCheck` off; it can be turned
on in the UI now that auth sits in front of the dashboard. The Ingress is
behind the `dashy-oauth2-proxy` forwardAuth
Middleware (`middleware.yaml`, see oauth2-proxy below), so the dashboard needs a
Keycloak login. Dashy's `/config-manager/save` has no server-side auth, and
`appConfig.auth` is client-side only, so anyone oauth2-proxy admits (LLDAP
group `app-oauth2-proxy-users`) can rewrite the live config. That group is the
only write control; keep it to trusted users.

The Service is `PreferDualStack`. `HOST` is `::` so the Node server accepts
IPv4 and IPv6; `0.0.0.0` is IPv4-only, and Traefik returns 502 when it hits
the pod's IPv6 endpoint. Dual-stack Services need the app to listen on `::`.

The Ingress sets `ingressClassName: traefik`
(`ingress.main.ingressClassName` in `values.yaml`); see Ingress below. TLS
uses Traefik's default certificate (`wildcard.milco.casa` in the `traefik`
namespace): the Ingress lists `tls.hosts` only, so the cert does not need to
be reflected into `dashy`.

The AppProject is not Argo-synced (bootstrap); apply changes with
`kubectl apply -f argo-apps/bootstrap/dashy.yaml`.

## Ingress

Every Ingress sets `spec.ingressClassName: traefik`. Traefik is the cluster
ingress controller. Cilium's ingress controller stays installed
(`ingressController.enabled: true` in
`roles/cilium/templates/cilium-values.yaml.j2`) but is not the default
(`default: false`), so a missing class is not claimed by Cilium envoy and
Traefik middlewares are not skipped. Nothing uses IngressClass `cilium`;
setting `enabled: false` would also free the `cilium-ingress` LoadBalancer
and is a separate choice.

ValidatingAdmissionPolicy `ingress-class-traefik`
(`argo-apps/apps/utils/ingress-class-policy.yaml`) requires
`ingressClassName: traefik` unless the Ingress is on the policy's exception
list as `<namespace>/<name>` (empty; kept in sync with
`INGRESS_CLASS_EXCEPTIONS` in `scripts/validate_argo_apps.py`). The binding
is Warn and Audit until every live Ingress already has the class. Flipping
`validationActions` to `[Deny]` is a follow-up after that.

Traefik chart 43 no longer ships the 5 Gateway API CRDs
(`gateway.networking.k8s.io`, v1.2.1); no Gateway or route exists in the repo. Argo
still tracks them, so the traefik app shows OutOfSync. Keep prune off in
`argo-apps/appsets/traefik.yaml`, or they are deleted.

## oauth2-proxy

`argo-apps/apps/oauth2-proxy` (plain manifests, own namespace and AppProject,
`restricted` pod security) is a generic Keycloak OIDC gate for Traefik
forwardAuth. Provider `keycloak-oidc`, issuer
`https://sso.clt.milco.casa/realms/homelab`, client id `oauth2-proxy`, PKCE S256.
Sessions are cookie-only on `.clt.milco.casa` (8h, refreshed hourly,
`Secure` and `HttpOnly`). The upstream is `static://202`: an authenticated
forwardAuth call gets 202 (allow) and an unauthenticated one is redirected to
Keycloak. The login and callback live on `https://auth.clt.milco.casa/oauth2`
(Ingress, wildcard cert from Traefik's default `tlsStore`). The image is pinned
`tag@digest` (Renovate). Access is limited to LLDAP group
`app-oauth2-proxy-users` (`--allowed-group`, scope includes `groups`; defined
in `hosts/group_vars/all/lldap.yaml`). Apply the lldap
role so the group exists, then sync the Keycloak `lldap` user federation (the
daily full sync also picks it up).

`--reverse-proxy` is on. `--trusted-proxy-ip` is the Cilium IPv4 pod CIDR
`10.200.0.0/16` (`k8s_pod_network.ipv4`). The Service is IPv4-only
(`SingleStack`) so Traefik always connects from that range. oauth2-proxy
v7.15.6 trusts `X-Forwarded-Host` and `X-Forwarded-Uri` only for those
callers; without them the post-login redirect is `/` and the browser stays
on `auth.clt.milco.casa`. The IPv6 pod CIDR is vault-backed and is not in
the manifest, so do not set `PreferDualStack` on this Service. The CNP
limits ingress to Traefik on 4180. Kubelet
probes are not given a `fromEntities: host`/`remote-node` rule; dashy and
renovate-approver use the same default-deny pattern, and Cilium host firewall
is off, so host-to-pod probes are not subject to the pod ingress policy.

Protect an app: copy `argo-apps/apps/dashy/middleware.yaml` into the app
namespace (add `traefik.io` `Middleware` to its AppProject whitelist) and set the
Ingress annotation
`traefik.ingress.kubernetes.io/router.middlewares: <namespace>-oauth2-proxy@kubernetescrd`.
Apps on other domains than `.clt.milco.casa` need their own cookie domain, so
they are out of scope.

Keycloak client (manual, not managed as code): in realm `homelab` create an
OpenID Connect client `oauth2-proxy`. Under Capability config, turn Client
authentication on (that is what makes the client confidential, and it is
separate from the grant types). The client secret then appears on the
Credentials tab (Client authenticator: Client Id and Secret). Leave only
Standard flow checked; leave implicit and direct access grants off.
Valid redirect URI must be exactly `https://auth.clt.milco.casa/oauth2/callback`
(no wildcards). Web origin `https://auth.clt.milco.casa`. PKCE method S256.
Assign the existing `groups` client scope (the realm mapper is
`oidc-group-membership-mapper`, claim `groups`, `full.path` is `false`, so
`--allowed-group` uses the bare name `app-oauth2-proxy-users`, not a path). Add
an Audience mapper (`oidc-audience-mapper`) that includes `oauth2-proxy` in
`aud` on the access token. Copy the client secret from the Credentials tab.
The Keycloak role sets `registration_allowed: false` on the realm; re-run that
role so it applies.

Populate OpenBao `kv/apps/oauth2-proxy/oauth2-proxy` with `client-secret` (that
secret) and `cookie-secret` (`openssl rand -base64 32 | tr -- "+/" "-_"`, 32
bytes). The ExternalSecret syncs them hourly; restart the Deployment after a
change. The AppProject is bootstrap: `kubectl apply -f
argo-apps/bootstrap/oauth2-proxy.yaml` and `argo-apps/bootstrap/dashy.yaml`.

## Dig plugin

The `dig` Deployment in `kube-utils` (`argo-apps/apps/utils/utils.yaml`) is an
Argo CD ApplicationSet plugin. The traefik and plex ApplicationSets POST a
hostname to it and get back IPv4/IPv6 addresses for MetalLB annotations.

The ApplicationSet controller reads `ConfigMap argocd/dig` for `baseUrl` and
`requestTimeout`, and resolves `token: $dig-token:token` from Secret
`argocd/dig-token`. It sends that value as `Authorization: Bearer <token>`
to `POST /api/v1/getparams.execute`. The dig server requires the same header,
compares it with `hmac.compare_digest`, and returns 401 if the header or the
server token is missing and 403 if the Bearer token does not match. `GET
/healthz` is unauthenticated so kubelet probes keep working if the token is
missing; plugin requests still fail closed.

The token is a pre-shared value you create, not one issued by Gitea or
Keycloak. For a rebuild, store it at OpenBao `kv/apps/argocd/dig-token`, key
`token` (`openssl rand -base64 32`) before Argo syncs: an empty path leaves dig
Pending and the traefik and plex appsets unable to generate. ExternalSecrets in
`argo-apps/apps/utils/dig-token-secret.yaml` make `argocd/dig-token` for the
controller and `kube-utils/dig-token`, mounted at `/var/run/dig/token`, for the
pod. Once both ExternalSecrets are Ready, remove `plugin.myplugin.token` from
`argocd-secret` if it is still there (`dig-token-secret.yaml`).

## Argo app validation

pr-checks runs `scripts/validate_argo_apps.py`. It builds `argo-apps/appsets` and
`argo-apps/bootstrap` with `kustomize build`, expands each ApplicationSet app, renders
every source the way Argo does (`helm template` with the repo values files and inline
values, `kustomize build` with `kustomize.patches`, or the plain directory), and
checks the output with `kubeconform` at the cluster `kubernetes_version`. Core kinds use
yannh/kubernetes-json-schema (`K8S_SCHEMA_REF`) and CRDs use datreeio/CRDs-catalog
(`CRD_CATALOG_REF`), each pinned by commit and bumped by hand when a schema is missing
or stale; a moving catalog would fail unrelated PRs, so these are not Renovate-managed.
Repo-owned manifests and the appsets are `-strict`; third-party chart output is
not. It also fails any rendered Ingress whose `spec.ingressClassName` is not
`traefik` (same `<namespace>/<name>` exception list as the VAP, see Ingress).

Run it locally with `helm`, `kustomize` and `kubeconform` on PATH (versions are pinned in
`.gitea/workflows/pr-checks.yaml`): `python3 scripts/validate_argo_apps.py`
(`--only <app>`, `--list`). Chart downloads need network. Renovate may bump a
workflow `*_VERSION` pin (group "CI tool pins", kept separate from `versions.yaml`);
the matching `*_SHA256` must be updated by hand from the release checksum file.

Excluded, each with a reason in the script:
- `SKIP_KINDS` applies to every rendered object, repo-owned and chart output alike:
  `CustomResourceDefinition` (no schema in either catalog).
- Rendered `SealedSecret` objects fail; new app secrets use ExternalSecret.
- `KNOWN_INVALID`: Service `gitea-http` from the gitea chart renders an empty
  `targetPort`; the validator patches that one field to the Service's `port` and
  still schema-checks the object.
- `SKIPPED_APPSETS`: `test-apps` (its sources come from other repos at runtime).
- Dig-plugin parameters (`ipv4_address`, `ipv6_address`, `secondary_ipv4`,
  `secondary_ipv6`) get documentation-range placeholders. Any other missing key
  fails, matching Argo's `missingkey=error`. A matrix of list, git-directory and
  plugin generators is expanded (cartesian product, capped at 64; over that,
  split the ApplicationSet or add it to `SKIPPED_APPSETS`). `test-apps` stays
  skipped because its matrix uses the Gitea SCM provider.

## Renovate

Renovate runs hourly from the Gitea repo `homelab/renovate` on the Actions
runner, as `svc_renovate`, against every repo in the `homelab` org. Releases
younger than 48 hours never get a PR. Repos can't override that.
- Renovate only gets release timestamps for Docker images from Docker Hub, so
  with the enforced 48-hour minimum age, updates for images on Quay, GHCR and
  other registries stay under Pending Status Checks on the Dependency Dashboard
  until someone ticks them. The ai-base skopeo pin uses Quay's `-immutable`
  tag because plain tags get rebuilt.

This repo's `renovate.json` covers Argo CD Helm charts
(`argo-apps/appsets`, `argo-apps/bootstrap`), images in `argo-apps/apps`, and
pins in `hosts/group_vars/all/versions.yaml`. Each pin there needs a
`# renovate: datasource=... depName=...` comment on the line above it; a pin
without one is ignored. A docker pin can carry its digest as
`tag@sha256:...` (see `kube_vip_version`); Renovate updates both. Minor
and major bumps of Kubernetes, CRI-O, Ceph, Rook and Cilium wait for
approval on the Dependency Dashboard issue, because they go through
`upgrade.yaml`.

Each package gets its own PR, including patches and digests. CI actions, CI
tool pins, and pre-commit hooks stay grouped. The Gitea server image stays
ungrouped so a server bump (it runs DB migrations) never shares a PR. Majors
are already a separate PR from minors (Renovate default). `separateMinorPatch`
is left off: if both a patch and a minor are available for the same package,
Renovate opens one PR for the minor, not two.

Renovate PRs open on the Gitea copy of this repo. Merge there, then pull and
push to GitHub.

### Renovate review

CronJob `renovate-approver` runs `renovate_review.py --mode approve` every
15 minutes from a ConfigMap, in a digest-pinned `python` image, as
`svc_approver` (token from OpenBao `kv/apps/renovate-approver/gitea-token`,
key `token`). Deployment `renovate-reviewer` in the same namespace asks
Ollama for a model rating. Neither checks out or runs PR code.

Each sweep reads every open PR (Renovate PRs first) and posts or updates one
sticky comment, `<!-- grokbot-review sha=... -->`:

- `### Risk: Low|Medium|High`: the deterministic floor.
- `Signed · pr-checks · Approvable` (`yes` or `no: <reasons>`).
- `Model risk`: the highest model rating across the deps, or `unknown`.
- `Fix-up` (Renovate PRs only): what `renovate-fixup` did on the head SHA,
  e.g. `pr-checks passed, no fix-up needed`, `no changes needed (model
  proposed no change)`, `opened fix-up PR #N`, `not evaluated (ollama
  unreachable; retried each run)`, `no fix opened (<reason>)` or `not run
  yet (pr-checks failed)`.
- A table per dep: change, floor, model rating and why.
- Commit authors and an advisory security review (not a gate).

Older `svc_grokbot` review comments are superseded, not deleted. Quoted text
can't @mention or link. A failure on one PR is logged and the sweep goes on.
Approval is skipped when less than 30 seconds of the 150-second budget
(`APPROVE_BUDGET_SECONDS`; `activeDeadlineSeconds` 180) are left.

**Approve** only when all of these hold:

1. Gate: an open, non-draft PR by `svc_renovate` from a `renovate/*` branch
   of this repo, without label `bot/skip`. Every commit is authored,
   committed and signed by `svc_renovate`. Every `pr-checks / *` job has a
   successful `(pull_request)` status on the head SHA, each linking to a
   successful job of the newest `pr-checks.yaml@refs/pull/N/head` run on
   that SHA, started by `svc_renovate`. Skipped `(push)` statuses are
   ignored. Files, commits and diffs are read at that SHA, and `versions.yaml`
   pins at the merge base (a failed load blocks approval).
2. Floor: Low, or Medium only from pin or critical-set patches.
3. Model: every dep is model-Low in a result for this head SHA and request.

The token user must be `svc_approver` and not the PR author or a commit
author or committer. The review is pinned to the head SHA with the fixed body
`Approved by the review script: gate passed, every dep model-Low`. The head
is re-read before and after; if it moved or the review is stale, the script
tries to dismiss and exits non-zero (`ignore_stale_approvals` on master is
the backstop). It never merges.

Low PRs wait for Ollama: the first sweep queues the review, a later sweep
approves. If the reviewer is off, down or busy, nothing is approved.

**Floor rubric.** The highest match wins; anything not known to be low is at
least medium. On Renovate PRs the commit diffs decide: every changed line
must differ only in a version or digest under an allowlisted key (`tag`,
`version`, `targetRevision`, `image`, `appVersion`, `ref`, `FROM`, `ARG`, or
under a `# renovate:` line), and the diff must match the PR body's update
table. The body can only raise the rating. A `risk-floor/<level>` label
raises it; nothing lowers it.

- Low: a patch or digest of an Argo CD app image or chart, or of an
  `images/` Dockerfile pin.
- Medium, model can clear: patches of `versions.yaml` pins, of Kubernetes,
  CRI-O, Ceph, Rook and Cilium, and of the critical set (traefik, argo-cd,
  openbao, external-secrets, cert-manager, keycloak, lldap, kube-vip,
  matched in names, images and paths).
- Medium, manual: minor bumps, irregular version changes (a pre-release, a
  changed suffix such as `-debian-12-r4` to `-debian-13-r1`, a downgrade, or
  a change only past the third number), the `nvidia-device-plugin` pin, Python
  packages, Ansible collections, the Actions runner, secret, RBAC, policy or
  ingress files, RBAC/CRD/ServiceAccount/NetworkPolicy content, any
  non-version change, and paths outside the usual targets (`run.yaml`,
  `upgrade.yaml`, `templates/`, `hosts/`, other roles).
- High, manual: majors; minors of Kubernetes, CRI-O, Ceph, Rook and
  Cilium; non-version changes in `argo-apps/appsets/`; any change in
  `argo-apps/bootstrap/`, `.gitea/`, `scripts/`, `renovate.json`, lint
  configs, `.secrets.baseline`, `requirements-ci.*`, OpenBao files, the
  approver app, and the kubernetes, crio, cilium, rook and kube-vip roles.

**Model rating.** The reviewer sends one `POST /api/chat` to Ollama in the
`ai` namespace (`qwen2.5-coder:14b`, `num_ctx` 12288, `num_predict` 1280,
temperature 0.1, JSON-schema `format`) with the paths, the floor, the
components and the diff, marked as untrusted data. It has no tools and no
Gitea token.

- One component per unique dep name, up to 10, each with a numeric `id`;
  deps with the same name share a rating. Names and versions are reduced to
  `[A-Za-z0-9._/@+-]`.
- The rating is read only from the structured `components[].risk`, only
  when it is exactly `Low`, `Medium` or `High` for an integer `id` the
  approver sent. Anything else, free text included, is `unknown`.
- Not Low: any `unknown`, more than 10 unique deps, `pending`,
  `unavailable` (down, timeout, 429), `review failed`, a partial review, or a
  result that doesn't echo the head SHA and `diff_hash`. The reviewer
  computes `diff_hash` from the diff, components, rating, reasons and files
  it reviewed, so a result can't be replayed or seeded for another request.
- A same-name change list cut at 100 characters ends in `+cut`, which makes
  the review partial.
- The diff is cut to 22,000 characters and 40 files. A cut review, or one
  whose prompt leaves no room for the answer, is marked `PARTIAL REVIEW:`
  and is never Low. A `done_reason` other than `stop` or unparseable output
  is `review failed`, retried after 10 minutes. The timeout is 120s.
- Model text in the comment is capped, fenced, passed through `clean()` and
  `inert()`, with approval phrases and `Risk: <level>` redacted and
  secret-like tokens rejected.

**Auto-merge.** `renovate.json` decides which PRs automerge: patch, digest
and pinDigest updates, minus its excluded deps and paths, through Gitea
platform automerge (`merge-commit`) once the required `pr-checks / *`
statuses and one Approvers or Owners approval are in. The 48-hour release
wait is in the global Renovate config.
Critical-set patches that `renovate.json` does not exclude (traefik, bitnamicharts/keycloak,
lldap) auto-merge on patch or digest after a model-Low approval. Bitnami images such as
bitnamilegacy/postgresql in `argo-apps/apps/keycloak/values.yaml` usually change their `-rN`
suffix, which is irregular and stays manual; they auto-merge only when the suffix is
unchanged. BrianM accepted this risk on 2026-12-08: a bad upstream patch to ingress, SSO
or LDAP can merge without a human look. Accepted risk: Gitea 28.4 marks approvals stale
asynchronously (go-gitea#39172), and skipped `(push)` statuses satisfy
`pr-checks / *`, so someone holding `svc_renovate` credentials could
force-push in the 1-4 s after an approval and have it merged.

**Account.** `svc_approver` is the only member of team Approvers (code read,
pulls and issues write) and is on master's approvals whitelist with Owners.
Its token has `write:issue`.

**Kill switches.** `suspend: true` on the CronJob in git, or `REVIEW_MODE=off`
on the CronJob. To stop model calls (and so approvals): `REVIEWER_MODE=off` in
ConfigMap `renovate-reviewer-config`, or reviewer `replicas: 0`.

**Check.** `kubectl -n ai get deploy ai-applications-ollama` must be up. The
reviewer log shows `ollama prompt_tokens=...` per review. `review failed` with
`ollama HTTP 403` means the `ollama` CiliumNetworkPolicy in `ai` blocks the
call.

Dry run (posts nothing):
`python3 argo-apps/apps/renovate-approver/renovate_review.py --dry-run --token-file <read-only token file>`.
Tests: `python3 -m unittest discover -s scripts -p 'test_*.py'`.

### Renovate fix-up

CronJob `renovate-fixup` (same namespace, every 15 minutes at :07,
`suspend: false`) runs `argo-apps/apps/renovate-approver/renovate_fixup.py` in the approver's
digest-pinned `python` image. It imports the approver's rubric and Gitea
client and the reviewer's Ollama client from their ConfigMaps (projected
volume), and holds only `svc_fixup`'s token from OpenBao
`kv/apps/renovate-approver/fixup-gitea-token`, key `token`, as
`GITEA_TOKEN_FIXUP`.

- Eligible: an open, non-draft `svc_renovate` PR from a `renovate/*` branch of
  this repo into master, no `bot/skip` label, rated medium or high, every
  commit authored and committed by `svc_renovate`, the newest pr-checks run
  on the head SHA finished as a failure, no `renovate-fixup` commit status
  on that SHA and no open fix-up PR for it. At most `FIXUP_MAX_PRS` (1) per run, one attempt per
  head SHA: it posts `renovate-fixup` `pending` first, then `success` or
  `warning` with the reason. The status is not a required check. A `warning`
  from `svc_fixup` saying `no fix: ollama unreachable` is not an attempt, so
  later runs retry it.
- Model call: one `POST /api/chat` (`qwen2.5-coder:14b`, `num_ctx` 12288,
  `num_predict` 1024, JSON-schema `format` with `diff` and `summary`, no
  `keep_alive`, 300s timeout). Up to 5 touched files (12,000 characters
  each, 14,000 total), the PR diff cut to 6,000 characters and the last 80
  lines of up to 3 failed job logs (6,000 characters) go in as untrusted data
  between per-request nonce markers. A `done_reason` other than `stop`, or a
  prompt token count that leaves no room for the answer (or none), is no fix.
- Patch checks, all fail closed: a unified diff of at most 8,000 characters
  and `FIXUP_MAX_LINES` (40) changed lines, only file headers and hunks (no
  create, delete, rename, mode or binary), only files the PR touches and that
  were sent, and `git apply --check` passes in a scratch tree. Paths never
  edited: everything the approver rates high (`.gitea/`, `scripts/`,
  `renovate.json`, lint configs, bootstrap, appsets, the approver itself),
  what its rubric rates medium by path (OpenBao, traefik, argo-cd, cert-manager,
  keycloak, lldap, kube-vip and other critical-set names, secret/RBAC/role/
  policy/ingress/serviceaccount/CRD/certificate file names, the Actions runner
  values), `images/` and any Dockerfile or Containerfile,
  any `**/tasks/*` (including `argo-apps/apps/ai/tasks/main.yaml`),
  `roles/*/handlers/*`, `roles/*/templates/*`, root `*.yaml`/`*.yml` playbooks
  (`run.yaml`, `upgrade.yaml` and the rest), and `requirements.yml`,
  `requirements.txt` and `ansible.cfg` anywhere. Content
  is checked on every line the patch adds or removes, read from the old and
  new file texts, together with that line's YAML ancestor keys (an
  indentation walk of the old or new file). A list item at the same column
  as its parent key (as in the AI app `command:` / `env:` lists) stays under
  that key. Unchanged lines whose ancestor stack or block key moved are
  checked too: if either side is a command/image/env-like key, the patch is
  rejected. Tab indentation in a touched file is rejected. Rejected: a change
  under `command`, `args`, `extraArgs`, `shell`, `image`, `env`, `host`,
  `tag`, or any other key in the keyword list; a change inside any `|` / `>`
  block unless the key is clearly prose (`note` or `description`); a `<<:`
  merge key; `{{` anywhere in an added or removed line; a `://` URL; a
  secret-looking line; a version or digest; a dotted hostname (`foo.example`,
  with or without a path); an RBAC, CRD or NetworkPolicy kind or key; and any
  of these words in any case: image, repository, registry, chart, source,
  digest, checksum, privileged, hostPath, hostNetwork, hostPID, capabilities,
  securityContext, runAs, readOnlyRootFilesystem, allowPrivilegeEscalation,
  command, args, shell, become, RUN, ENTRYPOINT, USER, base64, curl, wget,
  `sh -c`, eval, bash, tls, insecure. The word `resource` is not treated as
  `source`, but `resource: foo.example` is still rejected as a hostname. So
  the fix is a plain key rename or a value edit such as a port or a
  `resources.requests` amount, including inside a `note: |` or
  `description: |` block; every line the update added is kept. Files with a
  carriage return are never sent. The compare must list every commit
  (`total_commits`).
- Commit: creates branch `renovate-fixup/<pr>-<sha12>` at the checked head
  SHA (`POST /branches` with `old_ref_name` set to that commit, so Renovate
  pushing meanwhile cannot change it; an existing branch or a tip that is not
  that SHA ends the attempt), commits the new file contents (blob SHAs pinned)
  to it with the Gitea contents API, so Gitea signs it, and opens a PR from it
  to master that supersedes the Renovate PR. The commit message is fixed;
  the model's one-line summary appears only in the PR title and body, passed
  through `inert` and with approval phrases redacted. The
  Renovate branch is never touched (`renovate/**` is push-protected to the
  Renovate team), so Renovate keeps managing its PR. An unverified signature
  is reported as `warning`. The fix-up PR is not `svc_renovate`'s, so
  `svc_approver` never approves it; an owner reviews and merges it. No new
  attempt while a fix-up PR for that Renovate PR is open.
- Kill switch: `suspend: true` in git, or `FIXUP_MODE=off` on the CronJob.
- Account: Gitea bot user `svc_fixup`, alone in team Fixup with access only to
  this repo: code write and pulls write; Actions read (the job reads pr-checks
  runs and failed job logs, as the approver does); issues, wiki, packages,
  releases and projects none. Not in Approvers, Owners or Renovate and on no
  merge or push whitelist; token scope `write:repository` only.
- Branch protection: do not add a rule for `renovate-fixup/**` that leaves
  `svc_fixup` off its push whitelist. Gitea checks protection on every ref
  creation (`POST /branches` and the contents API both push through the
  pre-receive hook, and `CanUserPush` is false for everyone not whitelisted),
  so the job would fail at the branch step. The fix-up branches stay
  unprotected: reaching master still takes a PR, an owner's approval, signed
  commits and `pr-checks`. If the pod or token is suspect: revoke the
  `svc_fixup` token in Gitea, replace it in OpenBao, delete stray
  `renovate-fixup/*` branches and close their PRs.
- Local dry run (prints the patch, writes nothing; needs Ollama on
  `OLLAMA_URL`, for example a port-forward):
  `OLLAMA_URL=http://127.0.0.1:11434 python3 argo-apps/apps/renovate-approver/renovate_fixup.py --dry-run --pr <n> --token-file <read-only token file>`.

## Velero

- emptyDir volumes aren't backed up, so data worth keeping belongs on a PVC.
- Skipping emptyDirs keeps a dead node from stalling the run: DaemonSet pods
  stay Running in the API, and copying their emptyDirs waits until the backup
  times out.
- While a node is down, volumes of pods stuck on it aren't backed up, even
  if the backup says Completed. Compare the backup's PodVolumeBackups with
  the PVCs you expect.

## Silo (local S3 backups)

The `minio` Argo app runs Silo, a MinIO fork, from the OCI chart
`oci://ghcr.io/pgsty/charts/silo`. It stores the local Velero backups and the
OpenBao Raft snapshots on PV `backups-pv` (hostPath `/mnt/backups` on the node
labelled `clt.milco.casa/local-backups`).

- Namespace, Argo app, Helm release, Deployment, Services, Secrets, buckets and
  the `minio-local.clt.milco.casa` / `minio.clt.milco.casa` hosts keep their MinIO names.
  `nameOverride`, `fullnameOverride` and `serviceAccount.name` pin them.
- `mode: standalone` and `mountPath: /export` are set explicitly.
- `deploymentUpdate.type: Recreate`, so an update never runs two servers on the same data.
- Server and `mc` images come from Docker Hub, pinned by tag and digest, so a fresh
  cluster does not depend on Harbor. Renovate reads them from the `# renovate:` lines.
- The chart post-sync hook Job creates the two buckets with `mc` and runs as uid 1000.
- Members of the Keycloak group `app-minio-admins` get admin through the
  policy of the same name. When changing both sides, run the Keycloak role
  before Argo syncs Silo.
- Any group named like a Silo policy grants that policy. Keep the `app-`
  prefix on group names, and don't name a Silo policy after another group.
- When removing an admin, also delete their Silo access keys; they outlive
  the group membership.
- Rollback: revert the commit and apply the reverted
  `argo-apps/bootstrap/minio.yaml` before pushing (Argo CD does not sync it).
  MinIO RELEASE.2025-05-24T17-08-30Z starts on Silo-used data, but a revert
  keeps Silo writes and deletes; only a full data copy undoes those. The old
  images are unpublished; the server image remains only in the backup node's
  cache, or can be built from source commit
  ecde75f9112f8410cb6cacb4b76193f1475b587e. The old release is affected by
  CVE-2026-41145 and CVE-2026-40344 (fixed in Silo), so a rollback should be
  short-lived.

## Test apps

Side projects deploy for testing from the Gitea org `projects`
(https://git.clt.milco.casa). ApplicationSet `test-apps`
(`argo-apps/appsets/test-apps.yaml`) uses the Gitea SCM provider and picks a
repo when both are true:

- It has the Gitea **label** `homelab-test` (Issues > Labels). Argo CD's Gitea
  provider matches repo labels, not topics; a topic alone is ignored.
- It has `deploy/homelab.yaml` on the default branch.

The two checks are separate ApplicationSet filters, not one. Combining
`labelMatch` with `pathsExist` in a single filter makes Argo treat it as
branch-scoped, so it looks up the default branch of every repo in the org
before applying the label. If that branch is missing (Gitea default is
`main` but the repo only has `master`), the whole ApplicationSet fails.
The Gitea default branch must exist on any labeled repo; fix it in the
repo's settings if it does not.

Contract file, `deploy/homelab.yaml`:

```yaml
sources:
  - path: deploy/helm/myapp     # Helm chart dir
    type: helm
    valueFiles: [values-testing.yaml]  # optional, relative to path
    releaseName: myapp                 # optional, default <repo>
  - path: deploy/postgres       # Kustomize dir
    type: kustomize             # namespace is forced to <repo>-testing
```

The namespace is `<repo>-testing` (`_` and `.` become `-`). A leftover
`namespace` key is ignored. Top-level keys must not collide with generator
params (`path`, `url`, `branch`, `repository`, `labels`, ...). Any other
`type` fails the whole ApplicationSet.

- Application name and namespace: `<repo>-testing`. Auto-sync with prune,
  `CreateNamespace=true`, default branch.
- AppProject `test-apps` (`argo-apps/bootstrap/test-apps.yaml`): destinations
  `*-testing` only (Go filepath.Match); the only cluster-scoped resource is a
  Namespace matching that glob. No `SecretStore`, `Role`, `RoleBinding`,
  `Endpoints`, `EndpointSlice`, or `traefik.io`, `gateway.networking.k8s.io`,
  and `cilium.io` kinds.
  Sources `https://git.clt.milco.casa/projects/*` and
  `git@git.clt.milco.casa:projects/*`.
- Namespaces get `pod-security.kubernetes.io/enforce: restricted` and
  `homelab.milco.casa/testing: "true"` (`managedNamespaceMetadata`).
  ValidatingAdmissionPolicy `testing-namespace-labels`
  (`argo-apps/apps/utils/testing-namespace-policy.yaml`) rejects any `*-testing`
  namespace without them. Pods must meet the restricted profile.
  CiliumClusterwideNetworkPolicy `testing-namespaces`
  (`argo-apps/apps/utils/testing-network-policy.yaml`) default-denies those
  namespaces: DNS, traffic with other testing namespaces, Traefik ingress,
  and public TCP 80/443.
  ValidatingAdmissionPolicy `testing-resource-namespace`
  (`argo-apps/apps/utils/testing-resource-policy.yaml`) rejects a namespaced
  resource the application controller applies unless
  `argocd.argoproj.io/tracking-id` starts with that namespace.
- Services: `ClusterIP` only, no `externalIPs`, no external-dns annotations
  (ValidatingAdmissionPolicy `testing-services`). MetalLB `primary-ip-pool`
  also skips namespaces with the testing label.
- Argo clones over HTTPS (`https://git.clt.milco.casa/projects/<repo>`), with
  the same token as the API. SSH would need the Gitea host key in Argo's
  `configs.ssh.extraHosts` plus a deploy key.
- Credentials: OpenBao `kv/apps/argocd/gitea-homelab`, keys `username` and
  `token`. The token user needs read on the `projects` org, with scopes
  `read:organization`, `read:repository`, `read:issue` (labels). ExternalSecrets
  in `argo-apps/bootstrap/gitea-homelab-creds.yaml` make `gitea-homelab-repo-creds`
  (repo-creds template for `https://git.clt.milco.casa/projects`) and
  `gitea-homelab-scm-token` (`scm-creds`, key `token`).
- Ingress: `ingressClassName: traefik`, and every `rules[].host` and
  `tls[].hosts[]` must be `<namespace>.clt.milco.casa` (e.g.
  `myapp-testing.clt.milco.casa`). No `defaultBackend`, no external-dns
  annotations, entry points `web`/`websecure` only, and no
  `traefik.ingress.kubernetes.io/*` annotation besides `router.entrypoints` and
  `router.tls`
  (ValidatingAdmissionPolicy `testing-ingresses`). external-dns publishes the
  host. The wildcard cert is not reflected into `*-testing` namespaces; leave
  `tls.secretName` unset and Traefik serves its default cert
  (`wildcard.milco.casa`, covers `*.clt.milco.casa`).
- Images go in Harbor. A pull-only robot for the app's Harbor project goes in
  OpenBao `projects/<namespace>/harbor-<project>`, keys `username` and `password`.
  The app's `deploy/` creates ServiceAccount `openbao-eso` and an ExternalSecret
  against ClusterSecretStore `openbao-testing` that writes it as a
  `kubernetes.io/dockerconfigjson` Secret. The ExternalSecret key is
  `<namespace>/<name>`. That store only reads `projects/<own namespace>/*`;
  store `openbao` and `kv/apps/*` stay closed to `*-testing`.
  Docker Hub pulls should go through a Harbor proxy-cache project, which is set
  up in Harbor, not here.
- Live setup is manual: Gitea org, label, token, Harbor project and robot,
  and the OpenBao entries. Apply `argo-apps/bootstrap` with the `argo-apps`
  tag. The ApplicationSet syncs from `argo-apps/appsets`.
