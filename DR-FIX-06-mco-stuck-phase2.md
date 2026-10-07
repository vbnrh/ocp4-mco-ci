# DR-FIX-06 — MCO stuck Phase 2: `odfmo` crash leaves token-exchange-agent never deployed

**Seen on:** dr2-oct-7-26 (hub), OCP 5.0.0-0.nightly-2026-10-02-094431, ODF 5.0.0-53.konflux
**Blocks:** MirrorPeer peering → StorageClusterPeer → DRPolicy. Looks identical to Fix 02 from the outside.

## Symptom

MirrorPeer stuck `Configuring` or `Failed`. StorageClusterPeers never reach `Peered`.
`token-exchange-agent` pods don't exist on either cluster:

```bash
$ oc get pod -n openshift-storage -l app=token-exchange-agent
No resources found
```

On the hub, odfmo logs show it is stuck in Phase 2:

```bash
$ oc logs -n openshift-operators -l app.kubernetes.io/name=odf-multicluster-orchestrator --tail=30
...
waiting for ManagedClusterAddon tokenexchange to be available on cluster dr1-oct-7-26
waiting for ManagedClusterAddon tokenexchange to be available on cluster local-cluster
```

And no ManifestWork for the addon exists on the spokes:

```bash
$ oc get manifestwork -A | grep tokenexchange
(empty)
```

The MCA objects exist but have no backing ManifestWork:

```bash
$ oc get managedclusteraddon -A | grep tokenexchange
dr1-oct-7-26    tokenexchange    ...
local-cluster   tokenexchange    ...
```

## Why it happens

`odfmo-controller-manager` manages the token-exchange-agent lifecycle in two phases:
- **Phase 1 (installAgents):** Create the MCA + ManifestWork `addon-tokenexchange-deploy-0` on each spoke
- **Phase 2:** Wait for the MCA to report `Available`

If odfmo crashes **during Phase 1**, the MCA objects are created (or partially created) but the ManifestWork is never written. On restart, odfmo sees the MCAs already exist and skips directly to Phase 2 — where it waits forever for an addon whose ManifestWork was never deployed.

**Timeline from oct-7-26:**
```
05:52  odfmo-controller-manager crashes mid-Phase1
05:52  MCAs created: tokenexchange on dr1-oct-7-26 + local-cluster
05:52  No ManifestWork addon-tokenexchange-deploy-0 on either cluster
05:52  odfmo restarts → enters Phase 2 → waits → stuck
06:04  MCA tokenexchange deleted on both clusters (fix applied)
06:04  odfmo re-enters Phase 1 → creates ManifestWork on both clusters
06:05  token-exchange-agent Running on both clusters
06:06  MirrorPeer → Ready
```

## Fix — delete the stale MCA objects to force Phase 1 re-run

```bash
bash scripts/dr-fixes/fix-mco-stuck-phase2.sh /tmp/dr2-<suffix>/auth/kubeconfig
```

Or manually:

```bash
export KUBECONFIG=/tmp/dr2-<suffix>/auth/kubeconfig

# Confirm you're in this exact state: MCAs exist, no ManifestWork
oc get managedclusteraddon -A | grep tokenexchange
oc get manifestwork -A | grep tokenexchange       # should be empty

# Check odfmo is stuck in Phase 2
oc logs -n openshift-operators \
  -l app.kubernetes.io/name=odf-multicluster-orchestrator --tail=20 \
  | grep -i "tokenexchange\|phase"

# Delete the MCAs — odfmo will re-create them with the ManifestWork
oc delete managedclusteraddon tokenexchange -n dr1-<suffix> --ignore-not-found
oc delete managedclusteraddon tokenexchange -n local-cluster --ignore-not-found

# Watch odfmo re-run Phase 1
oc logs -n openshift-operators \
  -l app.kubernetes.io/name=odf-multicluster-orchestrator -f --tail=20

# ManifestWork appears within ~30s
oc get manifestwork -A | grep tokenexchange
# token-exchange-agent starts on spokes
oc --kubeconfig /tmp/dr1-<suffix>/auth/kubeconfig \
  get pod -n openshift-storage -l app=token-exchange-agent
```

## Distinguish from Fix 02 (netpol blocking the agent)

| | Fix 02 | Fix 06 |
|---|---|---|
| token-exchange-agent pods | Running | **Missing entirely** |
| ManifestWork addon-tokenexchange-deploy-0 | Present | **Missing** |
| odfmo log | Normal | `"waiting for ManagedClusterAddon tokenexchange"` |
| MCA objects | Present | Present |
| Fix | Add netpol | Delete MCA, force Phase 1 re-run |

## Permanent fix

`odfmo` should handle crash-recovery by detecting Phase 1 incomplete state (MCAs present, ManifestWork absent) and re-running Phase 1 automatically, rather than skipping to Phase 2. File upstream.
