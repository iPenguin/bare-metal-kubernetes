# Bare Metal Kubernetes Cluster

## Description

This repository contains the needed elements to set up a bare metal cluster using ansible.

This repo does basic configuration for the following components:

- **[Ansible](https://www.ansible.com/)** - for automation of deployment
- **[Kubernetes](https://kubernetes.io/)** - for container orchestration
- **[Cilium](https://www.cilium.io/)** - as the CNI
- **[MetalLB](https://metallb.io/)** - for load balancing
- **[Rook](https://rook.io/)/[Ceph](https://ceph.io/)** - for automatic provisioning of storage including s3 buckets
- **[Helm](https://helm.sh/)** - for software management and installation
- **[ArgoCD](https://argo-cd.readthedocs.io/)** - For deployment management
- **Kubernetes [metrics-server](https://github.com/kubernetes-sigs/metrics-server)** - for basic resource monitoring
- **[Prometheus](https://prometheus.io/)/[Grafana](https://grafana.com/)** - for advanced resource monitoring and visualization
- **[LLDAP](https://www.lldap.com/)** - For centralized identity management
- **[OpenBao](https://openbao.org/)** - For app secrets (External Secrets)
- **[gVisor](https://gvisor.dev/)** - sandboxed RuntimeClass `gvisor` on workers (CRI-O 1.37+), used by the agent box and reserved for project-box (docs/apps.md)

## Setup

On a clean machine, or in a [distrobox container](https://distrobox.privatedns.org/),
`setup.sh` installs the apt and pip packages the playbooks need and the repo's
pre-commit hooks:

```sh
eval $(./setup.sh)
ansible-playbook -i hosts/hosts.yaml setup-workstation.yaml
ansible-playbook -i hosts/hosts.yaml setup-workstation-dev.yaml
ansible-playbook -i hosts/hosts.yaml setup-workstation-apps.yaml
```

## Remote access

SSH is not forwarded from the WAN; connect over WireGuard. `configure-os` installs
`/etc/ssh/sshd_config.d/10-hardening.conf`: keys only, no root login, and
`AllowUsers` from `sshd_allow_users` (default: the `remote_users` accounts).
`ansible-playbook run.yaml --tags sshd` applies only that part of `configure-os`.
`ansible-playbook run.yaml --tags apparmor` removes the unused
rootless-build AppArmor profile and restores
`kernel.apparmor_restrict_unprivileged_unconfined=0` where that old
sysctl file exists. The rootless image build itself needs no host change.

## Router egress

Optional Proton VPN egress for the router: [docs/openwrt-proton-vpn.md](docs/openwrt-proton-vpn.md).

## Unattended upgrades

`configure-os` keeps unattended-upgrades on, limited to Ubuntu security and
ESM origins plus the release pocket (security updates can need new
dependencies from there). It does not enable `-updates`. Automatic reboot
is off. All metal nodes share one apt timer schedule: 05:00 package-list
refresh, 06:00 upgrade, 15-minute stagger.

These packages are excluded from unattended-upgrades. Apply them monthly
with `ansible-playbook run.yaml --tags configure-os` (the "Update all
packages" task still upgrades them), then drain and reboot one node at a
time. Do the same rolling reboot after the first apply so kernels and
NVIDIA drivers converge. A pending reboot is `/var/run/reboot-required`;
a held kernel waiting for that run shows in `apt list --upgradable`.

- NVIDIA drivers and userspace (`nvidia-*`, `libnvidia-*`,
  `linux-modules-nvidia-*`, `linux-objects-nvidia-*`,
  `linux-signatures-nvidia-*`, `linux-restricted-modules-*`,
  `xserver-xorg-video-nvidia-*`)
- Kernel images, headers, and modules (`linux-image-*`, `linux-headers-*`,
  `linux-modules-*`, `linux-generic*`)
- Cluster runtime (`cri-o`, `kubelet`, `kubeadm`, `kubectl`, `cri-tools`),
  already dpkg-held by the crio and kubernetes roles

## Lint and CI

`ansible-lint` passes at the `safety` profile (`.ansible-lint`, `.yamllint`). Run it
with `ANSIBLE_INVENTORY=hosts` and a dummy `ANSIBLE_VAULT_PASSWORD_FILE` when the
vault password isn't on the machine. `hosts` is a reserved name, so the host list
in `hosts/group_vars/all/network.yaml` is `network_hosts`.

Gitea Actions workflow `pr-checks` (`.gitea/workflows/pr-checks.yaml`) runs on
pull requests and on pushes to `master`. Its Python checks (pre-commit,
detect-secrets, ansible-lint, playbook syntax, yamllint, the
`minimumReleaseAge` and runner-label scripts, script tests, Argo app rendering
with kubeconform, and gitleaks) share one job so they cannot race
`setup-python` on the shared runner toolcache. A second job runs
`renovate-config-validator` in the digest-pinned Renovate image. CI installs
`pip install --require-hashes -r requirements-ci.lock` (regenerate from
`requirements-ci.txt` with `pip-compile --generate-hashes`). gitleaks, helm, kustomize and kubeconform are downloaded at pinned versions with
sha256 checks (see `docs/apps.md`, "Argo app validation"). gitleaks' allowlists cover the detect-secrets baseline and the pending kubeadm bootstrap token. yamllint uses the repo `.yamllint`, which excludes `argo-apps/`
and `images/`.

## Secrets

New app secrets go in OpenBao at `kv/apps/<namespace>/<secret-name>` and are
synced by an ExternalSecret against ClusterSecretStore `openbao`
(`argo-apps/apps/utils/cluster-secret-store.yaml`). `*-testing` namespaces use
`openbao-testing` and keys `projects/<namespace>/<secret-name>`. Import a live
homelab Secret with `scripts/openbao-import-secret.sh <namespace> <secret-name>`.
Compare a live Secret to OpenBao with `--check`; it prints only match or differ.

## Docs

- [docs/openbao-bootstrap.md](docs/openbao-bootstrap.md): OpenBao stand-up and app secrets
- [docs/apps.md](docs/apps.md): app notes (Plex, ExternalDNS, AI, Harbor, Gitea, Dashy,
  ingress, oauth2-proxy, dig plugin, Argo app validation, Renovate, test apps)
- [docs/openwrt-proton-vpn.md](docs/openwrt-proton-vpn.md): Proton VPN egress on the router
- [docs/rook-csi-drivers.md](docs/rook-csi-drivers.md): Rook 1.20 CSI drivers chart
- [docs/bot-tools.md](docs/bot-tools.md): bot CLI and Python tools in `~/.local/bin`
