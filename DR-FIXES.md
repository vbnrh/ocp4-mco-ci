# DR stack fixes — OCP 5.0 / ODF 5.0 Regional DR

Written up from the dr1-oct-1-26 / dr2-oct-1-26 run on 2026-10-01, where the DR stack
came up broken at four separate points. Each fix has its own document with the full
root cause, what QE does differently, the permanent fix, and runnable stopgap steps.

| # | Symptom | Root cause | Permanent fix |
|---|---|---|---|
| [01](DR-FIX-01-ux-backend-oauth-image.md) | `ux-backend-server` 1/2, oauth-proxy ImagePullBackOff | CSV points at a GC'd upstream digest; neither ICSP mirror is pullable | ODF catalog bump |
| [02](DR-FIX-02-ux-backend-proxy-networkpolicy.md) | MirrorPeer stuck `Configuring`, agent gets connection refused on :8888 | operator-owned NetworkPolicy excludes `token-exchange-agent` and reverts patches | ODF catalog bump |
| [03](DR-FIX-03-ramen-drclusteroperator-channel.md) | `odr-cluster-operator` never installs on spokes | MCO rewrites ramen's `channelName` to `stable-4.16` when MirrorPeer goes Ready | ODF catalog bump |
| [04](DR-FIX-04-drcluster-config-in-progress.md) | DRCluster `Validated=False(DRClusterConfigInProgress)` with the config already applied | ramen drops the `drcconfig-mw` ManifestWork event and never requeues | upstream ramen bug — nudge required |
| [05](DR-FIX-05-klusterlet-netpols.md) | klusterlet CrashLoopBackOff, local-cluster AVAILABLE=Unknown, MCH stuck "Installing", MirrorPeer failed | MCE creates `open-cluster-management-agent` with `default-deny-all` but omits the 3 allow policies on OCP 5.0 | pipeline pre-create the 3 allow policies |
| [06](DR-FIX-06-mco-stuck-phase2.md) | MirrorPeer stuck, token-exchange-agent pods never created, odfmo logs "waiting for tokenexchange addon" | odfmo crashes during Phase 1 (installAgents); on restart skips to Phase 2 with no ManifestWork | upstream odfmo crash-recovery fix; stopgap: delete stale MCA objects |
| [08](DR-FIX-08-openshift-operators-namespace-wipe.md) | `openshift-operators` namespace deleted/`Terminating`; odfmo, GitOps operator, `ramen-hub-operator-config` all vanish at once | `ramen-dr-cluster` ManifestWork for `local-cluster` claimed `openshift-operators` as a fallback namespace while `drClusterOperator.namespaceName` was blank; OCM garbage-collected it once the ManifestWork moved to `openshift-dr-system`/`openshift-dr-ops` | not root-caused upstream; stopgap: strip stale finalizers, recreate namespace, re-subscribe GitOps + odfmo |

## The short version

Three of the four were **build-version problems, not pipeline bugs.** We were on ODF
`5.0.0-32.konflux`; QE runs `5.0.0-53.konflux`, patches nothing, and their stack comes
up clean. Build 53 ships a pullable oauth-proxy image, a NetworkPolicy that already
admits `openshift-storage`, and `stable-5.0` as MCO's default channel.

So the single highest-value change is the catalog bump, applied in both
`samples/2_cluster_acm_setup/override_config.yaml` and `override_hub_config.yaml`:

```yaml
ocs_registry_image: "quay.io/rhceph-dev/ocs-registry:5.0.0-53.konflux"
```

`5.0.0-53.konflux` is the newest tag that exists (54/56/60 do not) and is
digest-identical to `latest-stable-5.0`
(`sha256:a263aa63f542d0610c8d3a787597311124969f7c96308d94ad760f83618e9099`).

Fix 04 is independent of the build and may recur on any version; keep the nudge script.

## What the pipeline now does on its own

These fixes used to be applied by hand on almost every run. They are now part of
the deployment, in [`src/deployment/dr_fixes.py`](src/deployment/dr_fixes.py) and
wired into the phase that owns each dependency. Every one is idempotent and
condition-gated — it inspects the cluster and only acts on the exact symptom, so
a clean run passes straight through them.

| Fix | Where it runs now | Gate |
|---|---|---|
| 01 | `DiscoveredDR._require_ux_backend_ready`, before MirrorPeer | only when the oauth-proxy sidecar is actually `ImagePullBackOff`/`ErrImagePull` |
| 02 | `DiscoveredDR._expose_provider_endpoints` (unchanged) | additive policy, always applied |
| 03 | `DiscoveredDR._reassert_ramen_dr_cluster_operator`, after MirrorPeer Ready | re-asserted once, then guarded in the background for 45 min because odfmo rewrites repeatedly |
| 04 | `dr_fixes.wait_for_drclusters_validated`, before the DRPolicy wait | nudges only when `drcconfig-mw` is genuinely `Applied=True` |
| 05 | hub: a watcher thread started alongside the ACM install; spokes: after import | applies only the policies that are missing |
| 06 | `DiscoveredDR._validate_mirror_peer` | deletes the MCAs only when they exist *and* no addon ManifestWork does, after a Phase 1 grace period |
| 07 | `Deployment.wait_for_argocd_apis` | MCO now waits for the ArgoCD CRDs instead of being skipped on a GitOps timing race |
| 08 | prevented by 03 — `namespaceName` is never left blank; `dr_fixes.check_shared_namespace_claim` logs loudly if the ManifestWork claims `openshift-operators` anyway | — |
| S3 CA | `DiscoveredDR._add_cacert_ramen_configmap` | per-cluster `default-ingress-cert`, base64-encoded, matched to each profile's endpoint |

Two further causes of manual work were removed at the source:

- **Catalog collision.** The pipeline publishes the ODF registry *under the name*
  `redhat-operators` and disables the stock source, so `openshift-gitops-operator`
  and `redhat-oadp-operator` stopped resolving — which is what produced the
  GitOps failure, the MCO skip (Fix 07), and the hand-patched OADP subscription.
  `resolve_catalog_source()` now adds the stock index **alongside** the ODF
  catalog as `redhat-operators-index` and points only the affected subscriptions
  at it. Swapping the ODF catalog out and back, as was done by hand on
  oct-16-26, breaks `odr-cluster-operator` in the other direction.
- **Managed cluster import.** `aws_import_cluster` waited a flat 90 seconds. It
  now waits for `ManagedClusterConditionAvailable=True` and, if the spoke never
  joins, re-applies the klusterlet manifest from the hub's `<cluster>-import`
  secret.

The scripts below remain the way to repair a cluster that is **already** in a bad
state — the pipeline's versions only run at their proper point in the deployment.

## Scripts

All under [`scripts/dr-fixes/`](scripts/dr-fixes/), all idempotent, all taking a
kubeconfig path as the first argument.

| Script | Fixes | What it does |
|---|---|---|
| `fix-ux-backend-oauth-image.py <kubeconfig>` | 01 | Repoints the ODF CSV's `UX_BACKEND_OAUTH_IMAGE` at the cluster's own release-payload oauth-proxy |
| `np-token-exchange.yaml` | 02 | Additive NetworkPolicy admitting `token-exchange-agent` → `ux-backend-server:8888` |
| `fix-ramen-channel.py <hub-kubeconfig> [channel]` | 03 | Rewrites `drClusterOperator` in `ramen-hub-operator-config`, resolving the CSV from the live packagemanifest |
| `nudge-drclusters.sh <hub-kubeconfig>` | 04 | Annotates every DRCluster to force one ramen reconcile, then waits for `Validated=True` |
| `fix-klusterlet-netpols.sh <hub-kubeconfig>` | 05 | Applies the 3 missing allow NetworkPolicies in `open-cluster-management-agent`; waits for local-cluster AVAILABLE=True |
| `fix-mco-stuck-phase2.sh <hub-kubeconfig>` | 06 | Deletes stale tokenexchange MCA objects so odfmo re-runs Phase 1 and creates the addon ManifestWork |
| `verify-dr-stack.sh <spoke-kubeconfig> <hub-kubeconfig>` | — | End-to-end PASS/FAIL sweep: Submariner, peering, DR control plane, replication |

### Running them against the bastion

The kubeconfigs live inside the `pipeline` container on the bastion (see
[`config/bastion.yaml`](config/bastion.yaml)). The repo is mounted at `/app`.

```bash
BASTION=$(awk '/public_ip/{print $2}' config/bastion.yaml)
SUFFIX=oct-1-26          # the shared cluster-name suffix for this run
K1=/tmp/dr1-$SUFFIX/auth/kubeconfig
K2=/tmp/dr2-$SUFFIX/auth/kubeconfig
rsh() { ssh -n -i ~/.ssh/id_ed25519 -o StrictHostKeyChecking=no ec2-user@"$BASTION" "sudo docker exec pipeline $*"; }

rsh bash /app/scripts/dr-fixes/verify-dr-stack.sh $K1 $K2
```

If the container predates these scripts, `docker cp` them in first:

```bash
scp -i ~/.ssh/id_ed25519 -r scripts/dr-fixes ec2-user@"$BASTION":/tmp/dr-fixes
ssh -i ~/.ssh/id_ed25519 ec2-user@"$BASTION" \
  "sudo docker cp /tmp/dr-fixes pipeline:/app/scripts/dr-fixes"
```

## Order of operations

The fixes are sequential — each unblocks the evidence you need for the next, so
applying them out of order mostly produces confusing symptoms.

```
0. klusterlet recovers, local-cluster AVAILABLE=True   (DR-FIX-05)  ← hub only; check during ACM install phase
        ↓
   MCH Running, MCE ready
        ↓
1. ux-backend-server 2/2            (DR-FIX-01)
        ↓
2. token-exchange-agent can reach :8888   (DR-FIX-02)
        ↓
   MirrorPeer → Ready, StorageClusterPeer → Peered
        ↓
3. ramen channelName → stable-5.0   (DR-FIX-03)   ← must run AFTER MirrorPeer is Ready
        ↓
   odr-cluster-operator Succeeded on spokes, DRClusterConfig created
        ↓
4. nudge DRClusters                  (DR-FIX-04)
        ↓
   DRClusters Validated=True → DRPolicy Validated=True
```

Then enroll workloads **from the ACM UI** — never create DRPCs by hand from the CLI.

## Final state on dr1/dr2-oct-1-26

```
ux-backend-server                2/2 Running on both clusters
MirrorPeer mirrorpeer-sample     Ready ("Setup is completed")
StorageClusterPeer               local-cluster-peer=Peered, dr1-oct-1-26-peer=Peered
odr-cluster-operator             v5.0.0-32.stable Succeeded on both
DRCluster dr1-oct-1-26           Validated=True(Succeeded)
DRCluster local-cluster          Validated=True(Succeeded)
DRPolicy odr-policy-5m           Validated=True(Succeeded)
S3 profiles                      2/2 carry the CA bundle
RBD mirroring                    enabled, peer token imported both ways, rbd-mirror 2/2
```

`cephblockpool.status.mirroringStatus` is empty, which is expected: ODF uses
`mirroring.mode: init-only`, so per-image mirroring (and therefore mirroring health)
only populates once a workload is DR-protected.

## Two things noticed but deliberately not changed

**Provider endpoint exposure.** Our pipeline creates a passthrough Route for
`ocs-provider-server` plus an `ocs-provider-server-router-allow` NetworkPolicy, and
annotates the StorageCluster with `<route-host>:443`. QE does neither — they use the
Submariner ServiceExport DNS name directly:

```
ammahapa-pri-1oc.ocs-provider-server.openshift-storage.svc.clusterset.local:50051
```

That removes a Route, a NetworkPolicy, and the ingress router from the peering path
entirely. Worth evaluating as a simplification, but it is a behaviour change to a
working path, so it was left alone here.

**`_patch_ramen_hub_namespace()` ordering.** See the follow-up section of DR-FIX-03.
