# Rook 1.20 CSI drivers chart

Rook 1.20 moves the CSI drivers into the separate `ceph-csi-drivers` chart.
The rook role installs it (`roles/rook/tasks/csi_prepare.yaml`,
`csi_install.yaml`) and checks it before any node drain
(`roles/rook/files/csi_readiness.py`, run from `upgrade_prereqs.yaml`).

Schedule a storage maintenance window, never during node upgrades. Changing
Driver service accounts rolls node plugins and may briefly interrupt CSI
operations.

## Versions and order

- Pinned: Rook 1.20.10, bundled ceph-csi-operator 1.0.4, drivers chart 1.0.4
  (`hosts/group_vars/all/versions.yaml`).
- Fresh install: `rook-ceph` (wait for CRDs/operator), `ceph-csi-drivers`, then
  `rook-ceph-cluster`, then the CSI readiness check.
- Existing installs: the role exports settings before upgrading the operator.
  Rook 1.19 must first be at least 1.19.5; older minors go one supported minor
  at a time with their upstream guides. Preflight refuses older releases,
  downgrades and unreviewed target pins.
- No Harbor dependency: Rook and the CSI images come from `quay.io` and other
  upstream public registries.

Upstream (pinned):
- https://github.com/rook/rook/blob/v1.20.10/Documentation/Upgrade/rook-upgrade.md
- https://github.com/rook/rook/blob/v1.20.10/Documentation/Helm-Charts/csi-drivers-chart.md
- https://github.com/ceph/ceph-csi-operator/tree/v1.0.4/deploy/charts/ceph-csi-drivers

## Settings and ownership

The role writes timestamped exports (Helm release metadata, CSI resources,
RBAC, workload status; no Secrets) to `/root/rook-csi-export/` on the
controller before any operator upgrade or ownership patch.

It renders baseline values, merges the live Driver/OperatorConfig specs, renders
the pinned chart and compares it back to the live specs. Live settings win over
baseline defaults; settings the chart cannot represent fail closed. The
service-account rename is the only Driver setting excluded from preservation:

- Driver names stay `rook-ceph.rbd.csi.ceph.com` and
  `rook-ceph.cephfs.csi.ceph.com`; provisioner names and StorageClasses do not
  change.
- New SAs are `rook-ceph-rbd-csi-ceph-com-{ctrlplugin,nodeplugin}-sa` and
  `rook-ceph-cephfs-csi-ceph-com-{ctrlplugin,nodeplugin}-sa`.
- 23 chart objects: two Drivers, one OperatorConfig, and four sets of
  SA/Role/RoleBinding/ClusterRole/ClusterRoleBinding.
- NFS and NVMe-oF are disabled, and no CephConnection/ClientProfile is
  chart-managed. Rook keeps monitor endpoints and client profiles.
- Snapshot policy is `volumeSnapshot` for new installs; an explicit live policy
  takes precedence.
- Read affinity: the legacy `csi.readAffinity.enabled: true` had no labels, and
  the live CephConnection has no `crushLocationLabels`. That state is kept.
  Enabling read affinity needs a reviewed set of node/CRUSH labels on the
  Rook-owned connection.
- Old driver-placement knobs are removed from `rook-ceph` values; the 1.20 chart
  no longer has them. `csi.installCsiOperator` and
  `csi.createCsiOperatorResources` stay explicit.

Before changing the operator, preflight inventories every rendered object for
ownership collisions, including RBAC. A different Helm release/namespace,
another manager label, owner references, custom SA settings, differing RBAC or
unrepresentable specs stop the migration. Existing short-name recovery RBAC is
never adopted, changed or deleted. No `--take-ownership`, blanket deletes or
recreate strategy.

`rook_csi_adopt_existing` defaults to `false`. If otherwise-compatible objects
lack Helm metadata, preflight fails and prints the label/annotation commands
and export location. Review the exports first. Opt-in adoption patches only
standard Helm metadata, with resourceVersion to fail on concurrent changes; it
never takes foreign-owned objects or skips settings/RBAC checks. Check mode
only previews adoption.

## Run

Confirm Ceph and CSI health and the CephCluster image first:

```sh
helm list -n rook-ceph
kubectl -n rook-ceph get cephclusters.ceph.rook.io -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.cephVersion.image}{"\n"}{end}'
kubectl -n rook-ceph get drivers.csi.ceph.io,operatorconfigs.csi.ceph.io,cephconnections.csi.ceph.io -o yaml --show-managed-fields=true
kubectl -n rook-ceph get deploy,ds,sa
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph -s
```

Then, from the repo root:

```sh
# Review diff and exports:
ansible-playbook -i hosts -i vaults run.yaml --tags rook --check --diff
# Apply in a maintenance window:
ansible-playbook -i hosts -i vaults run.yaml --tags rook
```

Add `-e rook_csi_adopt_existing=true` to both only if preflight reports
unowned, otherwise-compatible objects and the exports have been reviewed. Same
commands for a fresh cluster. Prerequisites: Helm, kubectl, Python 3 with PyYAML
(`python3-yaml`, installed in apply mode), the kubernetes.core collection,
cluster-admin access, `vaults/`, healthy Ceph. Check mode cannot install Python
packages or create CRDs; Helm's dry run may need the CSI CRDs.

The readiness check requires all four chart SAs, fully updated controller
Deployments and fully ready node DaemonSets. The same check runs before any
drain in Kubernetes upgrade prerequisites and fails immediately; the rook
role's post-install wait is up to ten minutes. Check mode skips it.

After rollout, test a new PVC and mount/unmount for each provisioner, verify
existing workloads, and recheck Ceph health. Remove short-name manual RBAC only
later, as a separate reviewed operation: first check all Deployments,
DaemonSets, running and terminating pods, Jobs and bindings for references.
Never remove the repair while old pods still use its accounts.
