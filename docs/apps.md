# App notes

## Plex

- Media is a read-only static CephFS PV, `plex-nextcloud-media`, of Nextcloud's
  data volume, mounted at `/data/nextcloud`. The pod uses `supplementalGroups: [82]`
  (Nextcloud's fsGroup). Add and organize files in Nextcloud; writing straight
  to CephFS leaves Nextcloud stale until `occ files:scan`.
- Claim token is OpenBao `kv/apps/plex/plex-secrets`, key `PLEX_CLAIM`. To claim:
  `kubectl -n plex port-forward svc/plex-plex-media-server 32400:32400` and open
  http://localhost:32400/web. Auth is plex.tv, not Keycloak.
- GPU is required (`nvidia.com/gpu` + RuntimeClass `nvidia`). Affinity requires
  w4's RTX 3060 (`nvidia.com/gpu.product=NVIDIA-GeForce-RTX-3060-SHARED`), shared
  with Ollama by time-slicing, so w5 stays free for AI. If w4 is down, Plex stays
  Pending.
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
- v0.23 ignores `external-dns.alpha.kubernetes.io/*`. Service hostnames
  (traefik, traefik-ssh, plex-svc) come from `dnsmasq.conf.j2`.

## AI

- Application `ai-applications` ignores `/spec/replicas` on Deployments and
  StatefulSets (`RespectIgnoreDifferences=true` in `argo-apps/appsets/ai.yaml`).
  `kubectl scale -n ai deploy/<name> --replicas=N` survives Argo auto-sync.
- New workloads still start at the replica count in git (usually 1).
- The Deployments pin `ai-base` as `<yyyymmdd>@sha256:<digest>`, not `:latest`, so a push to `latest` changes nothing live. After an `ai-base` build, bump the tag and digest in each `argo-apps/apps/ai/*.yaml` by hand (digest: `docker manifest inspect` or the registry's `Docker-Content-Digest` header; the project is public to read).
- Open WebUI has a PDB (`minAvailable: 1`): scaling to 0 works, but while it runs it blocks node drains.

### GPUs

- w4 RTX 3060 (12 GB): Ollama and Plex only, shared by time-slicing (4 slices).
  Both require `nvidia.com/gpu.product=NVIDIA-GeForce-RTX-3060-SHARED`; the other
  AI apps exclude it.
- w5 RTX 5060 Ti (16 GB): everything else (ComfyUI, Forge, SwarmUI, Easy,
  trainers).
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

## Agent box

A Grok Build worker (`cursor-agent worker start`, My Machines) in namespace
`agent-box`, so agents can work on this repo without a laptop. One StatefulSet
replica; the worker registers as `agent-box` and works in a clone of
`homelab/bare-metal-kubernetes` on a 20Gi `ceph-block` PVC (`/workspace`).

- Isolation: RuntimeClass `gvisor` (runsc), restricted PSS, non-root, read-only
  root filesystem, no capabilities. No SSH keys or vault password in the pod.
- RBAC: ClusterRole `agent-box-read`, get/list/watch only, on pods, services,
  endpointslices, events, PVCs, Deployments, StatefulSets, DaemonSets,
  ReplicaSets, Jobs, CronJobs, Ingresses, NetworkPolicies,
  CiliumNetworkPolicies, Argo CD Applications and ExternalSecrets. No Secrets,
  ConfigMaps or `pods/log`; add them per namespace with a RoleBinding to a Role
  when needed. Applies, playbook runs and merges stay with a human.
- Egress (CiliumNetworkPolicy `agent-box`): DNS for the listed names only,
  Gitea and Harbor via Traefik, the API server, Ollama (POST `/api/chat`) and
  the Grok Build worker hosts. No chart repos, PyPI or GitHub: networked checks
  (`validate_argo_apps.py`) run in pr-checks. No ingress. This is not an
  exfiltration barrier: `toFQDNs` on S3 and CDN hostnames allows the resolved
  IPs, which other tenants' buckets share, and Gitea itself accepts pushes.
- Git: commits as `svc_agentbox`, SSH-signed (`gpg.format=ssh`). Gitea auth is a
  credential helper reading the mounted token. Ollama is `$OLLAMA_HOST`.
- Image: `images/agent-box` (python slim, git, kubectl at `kubernetes_version`,
  helm, kubeconform, the pr-checks lint tools, Grok Build CLI), built by
  `.gitea/workflows/agent-box.yaml` on `docker-build` on push to master. Each
  build pushes one new tag, `<cli version>-<yyyymmddHHMM>`, and prints its digest.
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

- Gitea: user `svc_agentbox` (defined in `hosts/group_vars/all/lldap.yaml`, so
  it needs the lldap role applied and a Gitea sign-in), alone in its own team
  with write on `bare-metal-kubernetes` only (not Bots, which has write on other
  repos). Add the signing key's public half to it as an SSH key and verify it;
  Gitea shows commit signatures as verified only after that verification.
  Mint a token scoped `write:repository` and `write:issue`, with an expiry
  (90 days or less).
- `renovate/**` push protection (read 2026-12-06, America/New_York): the rule
  has push-whitelist on, and the whitelist is team Renovate only.
  `svc_agentbox` is not on it, so it cannot push to `renovate/**`. Re-check
  if that rule changes.
- Gitea branch protection (Owners-only push) on master of
  `external-dns-openwrt-webhook` and `footlamp`, which Bots can still push to.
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
1. Upgrade Kubernetes and CRI-O to 1.37 (gVisor's CRI-O guide needs 1.37+).
2. `ansible-playbook run.yaml --tags crio`: with `crio_version` >= 1.37 the crio
   role installs gVisor (`gvisor_version`, checked against `gvisor_sha256`) on
   workers under `/opt/gvisor/<version>` and adds runtime `runsc`
   (`/etc/crio/runsc.toml`, `/etc/crio/crio.conf.d/20-gvisor.conf`), restarting
   CRI-O. Before that it skips; `-e crio_gvisor_enabled=true` forces it. Run it
   on one worker first (`--limit w1.clt.milco.casa`); `crio status config`
   should show the runsc runtime.
3. Do the admin prerequisites and fill the OpenBao keys. Confirm Harbor
   immutability and the scoped robot in the Harbor UI, including that the
   robot cannot delete immutable tags, before the next step.
4. After the `agent-box` workflow pushes an image, set both image refs in
   `statefulset.yaml` to `<tag>@sha256:<digest>` from its log (they ship as an
   all-zero digest that cannot pull) and set `replicas: 1` (it ships at 0).
   Never scale with a bare tag, and not before the Harbor checks in step 3.
5. The worker appears under My Machines in the Grok Build agent picker.

If the pod is suspect (prompt injection, odd pushes): delete it
(`kubectl -n agent-box delete pod agent-box-0`; the replacement gets a new
service account token, which invalidates the old one), then revoke the Gitea
token and the Grok Build key and replace the signing key. Delete stray
branches the account pushed.

Not deployed: kagent and Agent Substrate. Both need Kubernetes 1.37, a
PostgreSQL 15+ the charts don't provide, and CA/JWT pools made imperatively with
the `kubectl ate` plugin, so they don't fit Argo as-is.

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
  Chart 1.19.4 has no `database.internal.existingSecret`; core/exporter use
  `database.external.existingSecret` while type stays internal, and the DB
  pod gets `POSTGRES_PASSWORD` via `extraEnvVars`. The chart still emits
  `harbor-database` with its default password; that value is unused at runtime.

## Gitea

- Valkey password is OpenBao `kv/apps/gitea/gitea-valkey`, key
  `valkey-password`. ExternalSecret `gitea-valkey` also templates `CONN_STR`
  for cache/session/queue (`GITEA__CACHE__HOST`, `GITEA__SESSION__PROVIDER_CONFIG`,
  `GITEA__QUEUE__CONN_STR`). The valkey subchart uses `auth.existingSecret`.
  Set `valkey.global.valkey.password` to empty so the parent chart does not
  bake its default into `gitea-inline-config`.
- Actions runners: three releases of the `actions` chart, each with its own
  dind and a 50Gi `docker-data` emptyDir. Each runs on its own medium
  worker (required pod anti-affinity) and has CPU and memory limits.
  Placement prefers non-GPU nodes and falls back to a GPU medium worker
  when one is out.
  - `gitea-actions` (`actions-values.yaml`): global token, labels `ubuntu-*`,
    4 slots. It runs PR jobs, so jobs get no Docker socket (`docker_host: "-"`)
    and can't use `docker build` or `docker run`.
  - `gitea-actions-build` (`actions-build-values.yaml` on top of it): label
    `docker-build`, 1 slot, jobs get the socket. Only `ai-base` and `agent-box` use it, never
    on `pull_request`; `scripts/check-runner-labels.py` fails pr-checks
    otherwise, and on any workflow here using `docker`. The
    token is repo-scoped to `homelab/bare-metal-kubernetes`. Mint it in the
    repo's Settings > Actions > Runners and store it in OpenBao at
    `kv/apps/gitea/gitea-runner-build-token`, key `token`.
  - `gitea-actions-docker` (`actions-docker-values.yaml`): label `docker`,
    1 slot, its own dind, jobs get the socket, no secrets. For app repos
    whose CI needs Docker (`runs-on: docker`). Org-scoped to `homelab`; token
    in OpenBao at `kv/apps/gitea/gitea-runner-docker-token`, key `token`.
    Gitea gives a job to whichever matching runner polls first, so it can't
    reuse `ubuntu-*`. Use it only for jobs triggered by `push` to the repo's
    default branch, never `pull_request`: anyone who controls the job controls
    a privileged dind. Keep lint and tests on `ubuntu-*`.
  - Build and docker runners run `post-task.sh`
    (`runner-post-task-configmap.yaml`) after every job. It removes all of
    dind's containers, images, volumes and build cache before the next job,
    so builds start cold. It doesn't help once a job escapes dind to the node.
  - All runners use ServiceAccount `gitea-actions-runner`, with no token
    automount.
  - CiliumNetworkPolicy `gitea-actions-runner` (`runner-network-policy.yaml`)
    lets the runners reach only DNS, Traefik and public addresses. It denies
    CiliumCIDRGroup `gitea-actions-runner-deny`, the LAN's public IPv6 /64,
    which the `gitea` role creates (`--tags gitea`) because the prefix is
    vaulted. The router's public WAN addresses stay reachable.
  - Runner, dind and job images are pinned as `tag@digest`, and a custom
    manager in `renovate.json` updates them.
- Commit signing: Gitea signs web UI commits, merges and API commits as
  `BotMilco` with an SSH key so GitHub shows them verified. OpenBao
  `kv/apps/gitea/gitea-signing-key` holds `privateKey` (OpenSSH, no passphrase),
  `publicKey` and `email`. Add the public key to the GitHub account with
  `email` verified, as a Signing key.

## Dashy

`argo-apps/apps/dashy` (TrueCharts chart, multi-source ApplicationSet; the app
directory is a kustomization holding the CiliumNetworkPolicy) at
`dashy.clt.milco.casa`. Dashy v3+ reads and writes `/app/user-data/conf.yml` on
the `user-data` PVC (`dashy-user-data`, ceph-block). Edit the dashboard in the
UI. That live file, plus in-place copies under `/app/user-data/config-backups`,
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
(`ingress.main.ingressClassName` in `values.yaml`). An empty class is claimed
by Cilium's ingress controller, which bypasses Traefik's forwardAuth
middleware. TLS uses Traefik's default certificate. Traefik's Helm values set
`tlsStore.default.defaultCertificate.secretName` to `wildcard.milco.casa`
(in the `traefik` namespace); the Ingress lists `tls.hosts` only and does
not name a Secret, the same pattern as plex and harbor. The cert does not
need to be reflected into `dashy`.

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
`scripts/validate_argo_apps.py` fails any rendered Ingress whose
`ingressClassName` is not `traefik`, with the same exception list.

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
`app-oauth2-proxy-users` (`--allowed-group`, scope includes `groups`). There is
no existing generic users group; this group is the allow-list for anything
behind the proxy (added in `hosts/group_vars/all/lldap.yaml`). Apply the lldap
role so the group exists, then sync the Keycloak `lldap` user federation (the
daily full sync also picks it up).

`--reverse-proxy` is on. `--trusted-proxy-ip` is the Cilium IPv4 pod CIDR
`10.200.0.0/16` (`k8s_pod_network.ipv4`). The Service is IPv4-only
(`SingleStack`) so Traefik always connects from that range. oauth2-proxy
v7.15.6 trusts `X-Forwarded-Host` and `X-Forwarded-Uri` only for those
callers; without them the post-login redirect is `/` and the browser stays
on `auth.clt.milco.casa`. The IPv6 pod CIDR is vault-backed and is not in
the manifest, so do not set `PreferDualStack` on this Service. The CNP
already limits ingress to Traefik on 4180. Kubelet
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

## Argo app validation

pr-checks runs `scripts/validate_argo_apps.py`. It builds `argo-apps/appsets` and
`argo-apps/bootstrap` with `kustomize build`, expands each ApplicationSet app, renders
every source the way Argo does (`helm template` with the repo values files and inline
values, `kustomize build` with `kustomize.patches`, or the plain directory), and
checks the output with `kubeconform` at the cluster `kubernetes_version`. Core kinds use
yannh/kubernetes-json-schema (`K8S_SCHEMA_REF`) and CRDs use datreeio/CRDs-catalog
(`CRD_CATALOG_REF`), each pinned by commit and bumped by hand when a schema is missing
or stale; a moving catalog would fail unrelated PRs, so these are not Renovate-managed.
Repo-owned manifests and the appsets are `-strict`; third-party chart output is not. It also fails any rendered Ingress whose `spec.ingressClassName` is not `traefik` (same `<namespace>/<name>` exception list as the VAP).

Run it locally with `helm`, `kustomize` and `kubeconform` on PATH (versions are pinned in
`.gitea/workflows/pr-checks.yaml`): `python3 scripts/validate_argo_apps.py`
(`--only <app>`, `--list`). Chart downloads need network. Renovate may bump a
workflow `*_VERSION` pin (group "CI tool pins", kept separate from `versions.yaml`);
the matching `*_SHA256` must be updated by hand from the release checksum file.

Excluded, each with a reason in the script:
- `SKIP_KINDS` applies to every rendered object, repo-owned and chart output alike:
  `CustomResourceDefinition` (no schema in either catalog) and `SealedSecret` (the
  catalog schema rejects the `creationTimestamp: null` kubeseal writes).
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

The approver CronJob `argo-apps/apps/renovate-approver` is the single
commenter. Every 15 minutes it runs `argo-apps/apps/renovate-approver/renovate_review.py --mode approve`
from a ConfigMap, in a digest-pinned `python` image, with the `svc_approver`
token from OpenBao `kv/apps/renovate-approver/gitea-token`, key `token`, as
`GITEA_TOKEN_BOT`. It sweeps every open PR and posts or updates one sticky
comment (`<!-- grokbot-review sha=... -->`) even when the approve gate fails
(red CI, bot-touched, or not a Renovate PR). Unchanged comments are left
alone. The comment states that it is the current review and that older
`svc_grokbot` review comments are superseded; those older comments are not
deleted. Quoted text can't @mention or link. The comment starts with
`### Risk: Low|Medium|High` (the highest component rating), then one line
`Signed · pr-checks · Approvable` (`yes` or `no: <reasons>`), a `Model risk`
line, then a table of components with the change, the deterministic risk, the
model's risk and why. It also lists commit authors and an advisory **Security
review** section (`not run (off)`, `pending`, `unavailable`, `review failed`,
or the sanitized severity and findings).
The CronJob processes Renovate PRs first. Approval is skipped (the comment
is still posted) when fewer than 30 seconds remain in the job budget
(`APPROVE_BUDGET_SECONDS`, default 150, 30s less than
`activeDeadlineSeconds` 180). A failure on one PR is logged and the sweep
continues.

Every PR is sent to the reviewer Deployment in the same
namespace (`POST /review`, later `GET /result`) with its component names. The
reviewer sends one
`POST /api/chat` to Ollama in the `ai`
namespace (`OLLAMA_MODEL`, `qwen2.5-coder:14b`) with a security rubric and a
component rubric, the path list, the rating, the components and the diff. It has no tools, no Gitea token and no
API key. The request is `stream: false` with a JSON-schema `format` (severity,
findings, stance, components), `num_ctx` 12288, `num_predict` 1280, temperature 0.1 and no
`keep_alive` (the server keeps the model resident). The diff is cut to 22,000
characters (about 7.3k tokens at the measured 3 characters per token): files
that fit an equal share stay whole, larger files are cut at a line, files past
40 are dropped. A partial review is raised to at least `medium`, its stance is
prefixed with `PARTIAL REVIEW:`, and the first finding lists omitted and
truncated file names. If Ollama reports a prompt token count that leaves no
room for the answer, or omits the count, the review is also marked partial;
that overflow check is unproven until the canary. The timeout is 120s
(`REVIEWER_TIMEOUT_SECONDS`); a 7.7k-token review took 25s on the 3060.
**Model ratings (shadow week, display only).** The same call rates each
component (up to 10, named by the approver) `Low`, `Medium` or `High` in the
structured `components` array (`id`, `name`, `risk`, `why`). The approver
assigns each dep a numeric `id` (its index). Names and version
tokens are reduced to `[A-Za-z0-9._/@+-]` (no spaces or colons) and the list
sits inside the untrusted marker block with the diff; the model is told they
are data, not instructions. The rating is taken only
from `risk`, only when it is exactly one of those three and the `id` is one the
approver asked about; the name is not used for matching. Anything else (missing
id, other value, free text such as
`Risk: Low` in the stance) is shown as `unknown`. Two deps that share a name,
or a truncated name prefix, stay distinct. At most 10 components are sent; any
further dep is `unknown`. A partial review raises
`Low` to `Medium`. The `Model` column shows the rating and a short `why`
(approval phrases redacted before and after `clean()`, so a newline cannot
join `Risk: Low` onto `Approvable`); `Model risk` is the highest component
rating across every dep, or `unknown` if there are none, more than 10, or any
is unknown. The reviewer cache key is the diff plus the normalized component
list (ids, names, changes), so a result stored under the old key does not
reuse. After the first reviewer timeout or connection error in a sweep, later
PRs skip the reviewer and show `unavailable`. A 429 (queue full) is
`unavailable`, never a rating. None of it feeds
the rating, the gate or the approval, which stay the deterministic rules below.
A later gate must keep taking the rating from this field only.
A `done_reason` other than `stop`, or unparseable output, shows as
`review failed`. A failed job for the same SHA can be retried after 10
minutes (`REVIEWER_FAILED_RETRY_SECONDS`).
The result then goes through the same schema check and approver sanitizing
as before. Stance and message fields are capped at 160 characters and
findings at 8. The approver rejects a whitespace-separated token that,
after punctuation is stripped, is 24 or more alphanumerics with at
least 6 letters and 6 digits, or a key-like prefix anchored at a
non-alphanumeric boundary (so words such as `network-policy` and
`automountServiceAccountToken` still pass, as does ordinary review
text with version bumps, ports, short app paths, a bare sha256 hex, a
40-character git SHA, or an `image@sha256:<hex>` digest). All-hex
digest and SHA tokens are replaced with `<digest>` before that token
check. Joined field
groups are checked for those prefixes only, so a prefix spread across
findings is still caught. Approval-like phrases
including approve, approval, approves, LGTM, safe/OK to merge,
"no issues", and `Risk: Low|Medium|High` are redacted. Findings are
fenced after they are capped, so the closing fence always survives
the 1500-character comment budget.
Reviewer output is also passed through `clean()` and `inert()` and is
never used for approval. If the reviewer is down the comment says
`unavailable` and the rating and approvals are unchanged. The job store
evicts the oldest finished job when it would otherwise exceed 200
entries.

The Gitea team is Approvers, with access only on `bare-metal-kubernetes`;
`svc_approver` is its only member and it is on master's approvals whitelist
with Owners. The token has `write:issue`; the team has write on pulls and
issues, which is enough to comment on any PR in this repo.

- Gate (approval only; commenting does not require it): open, non-draft PR
  by `svc_renovate` from a `renovate/*` branch of this repo, every commit
  authored, committed and signed by `svc_renovate`, and every
  `pr-checks / *` job has a successful `(pull_request)` status on that head
  SHA. Skipped `(push)` statuses from Renovate branch pushes are ignored;
  any other status must be success. Each of those statuses must link to a
  successful job of the newest `pr-checks.yaml@refs/pull/N/head` run on that
  SHA, started by `svc_renovate`, and every job of that run needs a status
  (a status posted through the API doesn't count). Files, commits and diffs
  are read for that SHA. Label `bot/skip` skips approval. Non-Renovate PRs
  are rated on paths and the diff, and marked `not a Renovate PR; never auto-approved`.
- Rating: decided from each commit's diff. The highest match wins, and
  anything not known to be low is at least medium. On Renovate PRs every
  changed line must differ only in versions or digests, and the diff's
  version changes must match the PR body's update table exactly; otherwise
  medium. The diff's versions set the update type; the body can only raise
  it. Low is a patch or digest of an Argo CD app image or chart, or of a
  Dockerfile `FROM` / `ARG NAME=` image pin under `images/`, outside the
  critical set (traefik, argo-cd, openbao, external-secrets, cert-manager,
  keycloak, lldap, kube-vip, matched in names, images and paths). A key must
  be on the allowlist (tag, version, targetRevision, image, appVersion, ref,
  FROM, ARG); `min_tls_version` and other `*_version` keys are not. Medium:
  minor bumps, critical-set patches, `versions.yaml` pins, Python packages
  and Ansible collections, the Actions runner, secret/RBAC/policy/ingress
  files, RBAC, CRD, ServiceAccount or NetworkPolicy content in the diff.
  High: major bumps, minor bumps of Kubernetes, CRI-O, Ceph, Rook and Cilium,
  any non-version change in `argo-apps/appsets/`, any change in
  `argo-apps/bootstrap/`, `.gitea/`, `scripts/`, `renovate.json`,
  lint configs, `.secrets.baseline`, `requirements-ci.*`, OpenBao files and
  the kubernetes, crio, cilium, rook and kube-vip roles. Renames count both
  paths. Other paths (run.yaml, upgrade.yaml, setup.sh, ansible.cfg,
  templates/, hosts/, remaining roles/) stay medium until added to the high
  list, which must happen if medium becomes approvable. A `risk-floor/<level>`
  label can raise the rating; nothing lowers it.
- Approve: only when the rating is low, the gate passed, and the token user
  is `svc_approver` and is not the PR author or a commit author or
  committer. It posts or updates the sticky comment first, then an APPROVED
  review pinned to the current head SHA, with the fixed body
  `Risk: Low; approved by the review script`. It re-reads the head before and
  after the review; if the head moved or the review is stale it tries to
  dismiss the review and exits non-zero. A read-only `svc_approver` token
  gets 403 on dismiss, so `ignore_stale_approvals` on master is the guard.
  It skips if this token already approved that SHA, and never merges or
  approves medium or high. Pins are read from `versions.yaml` at the PR
  merge base; an empty or failed fetch is a gate failure (still commented,
  never approved).
- Kill switch: set `suspend: true` on the CronJob in git (not with kubectl),
  or set the CronJob's `REVIEW_MODE` env to `off`. To stop model calls only,
  set `REVIEWER_MODE=off` on ConfigMap `renovate-reviewer-config`, or set
  the reviewer Deployment `replicas: 0`. The Actions comment workflow is
  retired; its repo secret and variable were removed.
- Local dry run (prints the would-be comments, posts nothing):
  `python3 argo-apps/apps/renovate-approver/renovate_review.py --dry-run --token-file <read-only token file>`.
  Tests: `python3 -m unittest discover -s scripts -p 'test_*.py'`.

The reviewer Deployment uses the same pinned `python` image as the
approver CronJob, with `replicas: 1`. The reviewer script is a ConfigMap.
To stop model calls, set `REVIEWER_MODE=off` or `replicas: 0`. To roll
this back, revert the git commit.

Ollama must be running (`kubectl -n ai get deploy ai-applications-ollama`).
On any PR, the reviewer log shows `ollama prompt_tokens=...`
and the sticky comment has a Security review section and a Model column. A `review failed`
with `ollama HTTP 403` means the `ollama` CiliumNetworkPolicy in `ai` is
blocking the call. After this change is applied, delete the leftover
OpenBao path `kv/apps/renovate-approver/cursor-api-key` (and revoke the
Cursor API key). The Kubernetes Secret and ExternalSecret are removed
from git; prune any leftover live objects if Argo does not.
Delete Harbor repo `harbor.clt.milco.casa/homelab/renovate-reviewer` and
its tags; the image has the Cursor CLI baked in. Keep the Harbor robot
account: `.gitea/workflows/ai-base.yaml` shares it.
`.gitea/workflows/ai-base.yaml` still pushes a mutable `:latest` (and has
no `github.ref == master` job guard); tightening that is a separate stream.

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
  `warning` with the reason. The status is not a required check.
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

## Test apps

Side projects deploy for testing from the Gitea org `homelab`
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
namespace: myapp-testing        # must match *-testing
sources:
  - path: deploy/helm/myapp     # Helm chart dir
    type: helm
    valueFiles: [values-testing.yaml]  # optional, relative to path
    releaseName: myapp                 # optional, default <repo>
  - path: deploy/postgres       # Kustomize dir
    type: kustomize             # namespace is forced to `namespace`
```

Top-level keys must not collide with generator params (`path`, `url`,
`branch`, `repository`, `labels`, ...). Any other `type` fails the whole
ApplicationSet, so fix it fast.

- Application name: `<repo>-testing`. Auto-sync with prune,
  `CreateNamespace=true`, default branch.
- AppProject `test-apps` (`argo-apps/bootstrap/test-apps.yaml`): destinations
  `*-testing` only (Go filepath.Match); the only cluster-scoped resource is a
  Namespace matching that glob. No `SecretStore`, `Role`, `RoleBinding`,
  `Endpoints`, `EndpointSlice`, or `traefik.io`, `gateway.networking.k8s.io`,
  and `cilium.io` kinds.
  Sources `https://git.clt.milco.casa/homelab/*` and
  `git@git.clt.milco.casa:homelab/*`.
- Namespaces get `pod-security.kubernetes.io/enforce: restricted` and
  `homelab.milco.casa/testing: "true"` (`managedNamespaceMetadata`).
  ValidatingAdmissionPolicy `testing-namespace-labels`
  (`argo-apps/apps/utils/testing-namespace-policy.yaml`) rejects any `*-testing`
  namespace without them. Pods must meet the restricted profile.
- Services: `ClusterIP` only, no `externalIPs`, no external-dns annotations
  (ValidatingAdmissionPolicy `testing-services`). MetalLB `primary-ip-pool`
  also skips namespaces with the testing label.
- Argo clones over **HTTPS** (`https://git.clt.milco.casa/homelab/<repo>`),
  though people use SSH. HTTPS uses the Let's Encrypt wildcard and the same
  token as the API. SSH would need the Gitea host key in Argo's
  `configs.ssh.extraHosts` plus a deploy key.
- Credentials: OpenBao `kv/apps/argocd/gitea-homelab`, keys `username` and
  `token`. Use a dedicated Gitea user or token with read-only scopes
  `read:organization`, `read:repository`, `read:issue` (labels). ExternalSecrets
  in `argo-apps/bootstrap/gitea-homelab-creds.yaml` make `gitea-homelab-repo-creds`
  (repo-creds template for `https://git.clt.milco.casa/homelab`) and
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
  OpenBao `kv/apps/<namespace>/harbor-<project>`, keys `username` and `password`.
  The app's `deploy/` creates ServiceAccount `openbao-eso` and an ExternalSecret
  against ClusterSecretStore `openbao-testing` that writes it as a
  `kubernetes.io/dockerconfigjson` Secret. That store only reads
  `kv/apps/<own namespace>/*`; store `openbao` is closed to `*-testing`.
  Docker Hub pulls should go through a Harbor proxy-cache project, which is set
  up in Harbor, not here.
- Live setup is manual: Gitea org, label, token, Harbor project and robot,
  and the OpenBao entries. Apply `argo-apps/bootstrap` with the `argo-apps`
  tag. The ApplicationSet syncs from `argo-apps/appsets`.
