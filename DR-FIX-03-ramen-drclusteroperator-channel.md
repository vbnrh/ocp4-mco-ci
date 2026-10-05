# DR-FIX-03 — MCO resets ramen's `drClusterOperator.channelName` to `stable-4.16`

**Seen on:** dr2-oct-1-26 (hub), ODF `5.0.0-32.konflux`
**Blocks:** `odr-cluster-operator` never installs on the spokes → no DRClusterConfig → DRClusters never validate → no DRPolicy.

## Symptom

MirrorPeer is `Ready` and StorageClusterPeers are `Peered`, but:

```bash
$ oc get drcluster -o jsonpath='{range .items[*]}{.metadata.name}: {.status.conditions[?(@.type=="Validated")].status}({.status.conditions[?(@.type=="Validated")].reason}){"\n"}{end}'
dr1-oct-1-26: False(DRClusterConfigInProgress)
local-cluster: False(DRClusterConfigInProgress)

$ oc get csv -n openshift-dr-system        # on either spoke
No resources found
```

The giveaway is in the ManifestWork ramen pushes to each spoke:

```bash
$ oc get manifestwork ramen-dr-cluster -n dr1-oct-1-26 -o yaml | grep -A3 'kind: Subscription'
    channel: stable-4.16        # <- no such channel in the 5.0 catalog
```

## Why it happens

ramen-hub reads `drClusterOperator` out of the `ramen-hub-operator-config` ConfigMap
in `openshift-operators` and uses it to render the `ramen-dr-cluster` ManifestWork
(Namespace + OperatorGroup + Subscription) onto every spoke. Our pipeline already
patches that ConfigMap — see `_patch_ramen_hub_namespace()` in
[`src/framework/deployment.py`](src/framework/deployment.py) — but it does so **too early**.

The ODF Multicluster Orchestrator (`odfmo-controller-manager`) rewrites the same
ConfigMap when the MirrorPeer transitions to Ready, and on `5.0.0-32.konflux` it writes
a stale hardcoded default of `stable-4.16`. Timeline from the live run:

```
04:44:xx  pipeline writes channelName: stable-5.0
07:38:03  odf-multicluster-orchestrator rewrites it to stable-4.16   (right after MirrorPeer → Ready)
```

Confirm ownership rather than guessing:

```bash
oc get cm ramen-hub-operator-config -n openshift-operators -o json \
  | jq '.metadata.managedFields[] | {manager, time}'
# {"manager":"odf-multicluster-orchestrator","time":"2026-10-01T07:38:03Z"}   <- last writer
```

With a nonexistent channel, the Subscription on each spoke cannot resolve, so
`odr-cluster-operator` never installs, so no DRClusterConfig CR is ever created, so
`ensureDRClusterConfig()` in ramen's DRCluster controller keeps failing and the
DRCluster stays `Validated=False / DRClusterConfigInProgress`.

## What QE does

Nothing. On ODF `5.0.0-53.konflux` MCO writes `channelName: stable-5.0`, and
`odr-cluster-operator.v5.0.0-53.stable` installs on their spokes unattended.

## Permanent fix — bump the ODF catalog

Same bump as DR-FIX-01/02: `ocs_registry_image: quay.io/rhceph-dev/ocs-registry:5.0.0-53.konflux`.

## Stopgap — re-patch *after* MirrorPeer goes Ready

Ordering is the whole point. Run this once MirrorPeer reports `Ready`, so MCO has
already done its write and will not clobber yours again.

```bash
python3 scripts/dr-fixes/fix-ramen-channel.py /tmp/dr2-<suffix>/auth/kubeconfig stable-5.0
```

The script resolves the correct `currentCSV` from the live packagemanifest rather
than hardcoding a version, and is idempotent (prints `already correct` and exits 0).

### Manual equivalent

```bash
export KUBECONFIG=/tmp/dr2-<suffix>/auth/kubeconfig

# 1. What should it be?
oc get packagemanifest odr-cluster-operator -n openshift-marketplace \
  -o jsonpath='{range .status.channels[?(@.name=="stable-5.0")]}{.currentCSV}{"\n"}{end}'
# odr-cluster-operator.v5.0.0-32.stable

# 2. Edit the embedded YAML blob — drClusterOperator must read:
oc edit cm ramen-hub-operator-config -n openshift-operators
```

```yaml
drClusterOperator:
  namespaceName: openshift-dr-system
  catalogSourceName: redhat-operators
  catalogSourceNamespaceName: openshift-marketplace
  channelName: stable-5.0
  packageName: odr-cluster-operator
  clusterServiceVersionName: odr-cluster-operator.v5.0.0-32.stable
  deploymentAutomationEnabled: true
```

ramen-hub re-reads the ConfigMap on its next reconcile and rewrites the ManifestWork;
no restart is needed. Note that `oc rollout restart deploy/ramen-hub-operator` is a
**no-op** here anyway — OLM owns the CSV-installed Deployment and strips the
`restartedAt` annotation, so the pod never actually cycles.

## Verify

```bash
# hub
oc get cm ramen-hub-operator-config -n openshift-operators \
  -o jsonpath='{.data.ramen_manager_config\.yaml}' | grep -A8 drClusterOperator

# each spoke — within a few minutes
oc get csv -n openshift-dr-system
# odr-cluster-operator.v5.0.0-32.stable   Openshift DR Cluster Operator   Succeeded
oc get drclusterconfig
```

Confirmed: `odr-cluster-operator.v5.0.0-32.stable` reached `Succeeded` on both
clusters and DRClusterConfig CRs were created.

If the DRClusters still do not validate after this, continue to
[DR-FIX-04](DR-FIX-04-drcluster-config-in-progress.md) — that is a separate, independent bug.

## Pipeline follow-up

`_patch_ramen_hub_namespace()` runs before MirrorPeer is Ready and is therefore
unreliable on builds where MCO writes a stale default. The durable options are
(a) stay on a build where MCO's default is correct, which is what the catalog bump
does, or (b) re-assert the ConfigMap after `_validate_mirror_peer()` returns. Only
(a) is in effect right now.
