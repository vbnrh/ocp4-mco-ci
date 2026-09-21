## Working Component Versions for 4.22 RDR

Versions verified on dr1-may-21-26 / dr2-may-21-26 (fully healthy deployment on 2026-05-21).

**IMPORTANT:** ODF and CNV catalog tags are rolling (`latest-stable-*`, `nightly-catalog:4.22`) — they pull whatever is newest at deploy time. The CSV versions below are what was actually installed on 2026-05-21. To reproduce this exact stack, pin to these CSV versions or note the build dates.

## Platform
- **OCP**: 4.22.0-0.nightly-2026-05-20-180739
- **Release image**: `registry.ci.openshift.org/ocp/release@sha256:edd1d3ecc6f8cb5e1f2e675934d73302861edbfab46e5ea35d18cdd3a25e4c71`
- **Installer**: CAPI-based openshift-install, requires `OPENSHIFT_INSTALL_EXPERIMENTAL_DISABLE_IMAGE_POLICY=true`

## Storage (ODF 4.22) — build 77
- **odf-operator**: v4.22.0-77.stable
- **ocs-operator**: v4.22.0-77.stable
- **rook-ceph-operator**: v4.22.0-77.stable
- **cephcsi-operator**: v4.22.0-77.stable
- **mcg-operator**: v4.22.0-77.stable
- **odf-csi-addons-operator**: v4.22.0-77.stable
- **Catalog**: `quay.io/rhceph-dev/ocs-registry:latest-stable-4.22.0` (ROLLING TAG — pulled build 77 on 2026-05-21)

## DR (Ramen) — build 77
- **odr-hub-operator**: v4.22.0-77.stable (on hub)
- **odr-cluster-operator**: v4.22.0-77.stable (on both)
- **odf-multicluster-orchestrator**: v4.22.0-77.stable (on hub)

## ACM / MCE — pinned builds
- **advanced-cluster-management**: v2.16.1
- **ACM Catalog**: `quay.io:443/acm-d/acm-dev-catalog:2.16.1-DOWNSTREAM-2026-04-14-12-41-13` (pinned, built 2026-04-14)
- **multicluster-engine**: v2.11.1
- **MCE Catalog**: `quay.io:443/acm-d/mce-dev-catalog:2.11.1-DOWNSTREAM-2026-04-16-18-29-12` (pinned, built 2026-04-16)

## CNV — nightly build 167
- **kubevirt-hyperconverged-operator**: 4.22.0-167
- **Catalog**: `quay.io/openshift-cnv/nightly-catalog:4.22` (ROLLING TAG — pulled build 167 on 2026-05-20)

## OADP — GA release from 4.21 index
- **oadp-operator**: v1.5.5
- **Catalog**: `registry.redhat.io/redhat/redhat-operator-index:v4.21` (stable, not a nightly)

## Submariner
- **subctl**: v0.24.0

## GitOps
- **openshift-gitops-operator**: v1.20.3

## Cluster Topology
- 3 masters (m5.xlarge) + 4 workers (m5.2xlarge) + 1 infra node per cluster
- dr2 = ACM hub, dr1 = managed cluster
- AWS us-east-1, baseDomain: odf-devcluster.com
