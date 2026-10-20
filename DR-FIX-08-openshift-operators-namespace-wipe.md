# DR-FIX-08 — `openshift-operators` namespace garbage-collected after MirrorPeer goes Ready

**Seen on:** dr2-oct-19-26 (hub), ODF `5.0.0-53.konflux`
**Blocks:** everything that lived in `openshift-operators` — `odf-multicluster-orchestrator`,
`openshift-gitops-operator`, `ramen-hub-operator-config` — disappears at once. MirrorPeer,
DRPolicy, DRCluster (all cluster-scoped) and every other namespace are unaffected.

## Symptom

Right after (or shortly after) applying [DR-FIX-03](DR-FIX-03-ramen-drclusteroperator-channel.md),
or during any DR-phase poll once MirrorPeer has gone `Ready`, a `verify-dr-stack.sh` re-run shows
**both** of these flip back to FAIL even though Fix 03 appeared to work:

```
FAIL  DR   ramen drClusterOperator channel         (none — if stale see DR-FIX-03)
FAIL  DR   odr-cluster-operator Succeeded (c1)     (not installed — see DR-FIX-03)
FAIL  DR   odr-cluster-operator Succeeded (c2)     (not installed — see DR-FIX-03)
```

Re-applying Fix 03 looks like it should fix this but doesn't, because the ConfigMap it patches
no longer exists:

```bash
$ oc get cm ramen-hub-operator-config -n openshift-operators
Error from server (NotFound): configmaps "ramen-hub-operator-config" not found

$ oc get ns openshift-operators
NAME                  STATUS        AGE
openshift-operators   Terminating   142m

$ oc get csv -n openshift-operators
No resources found in openshift-operators namespace.
```

**Do not just re-run Fix 03 against this.** The namespace itself is gone or going — there is
nothing to patch until it comes back.

## Diagnostic — confirm before doing anything

```bash
oc get ns openshift-operators -o yaml
```

Look for two things in `metadata.ownerReferences`:

```yaml
ownerReferences:
- apiVersion: config.openshift.io/v1
  kind: ClusterVersion
  controller: true
- apiVersion: work.open-cluster-management.io/v1
  kind: AppliedManifestWork
  name: <hash>-ramen-dr-cluster
```

The `AppliedManifestWork` owner is the giveaway: the `ramen-dr-cluster` ManifestWork (the one
ramen-hub renders to deploy `odr-cluster-operator` onto `local-cluster`) had, at some earlier
point, claimed `openshift-operators` as one of its managed resources. Because `local-cluster`
is the hub registered as its own managed cluster, that ManifestWork's manifests apply directly
onto the hub — so when OCM's work-agent later reconciled a manifest list that no longer
included `Namespace/openshift-operators` (replaced by `openshift-dr-system` /
`openshift-dr-ops`), it garbage-collected the orphaned namespace, cascading to delete
everything inside it.

Also check `status.conditions` for `NamespaceFinalizersRemaining` — if the namespace is stuck
`Terminating`, it's almost always:

```
message: 'Some content in the namespace has finalizers remaining:
  drpolicies.ramendr.openshift.io/policy-protection in N resource instances,
  drpolicies.ramendr.openshift.io/policy-protection-velero in N resource instances'
```

These finalizers are on leftover S3-profile secrets and are normally cleared by
`ramen-hub-operator`'s own reconcile loop — but that controller was destroyed along with the
namespace, so nothing will ever satisfy them. The namespace will stay `Terminating` forever
without intervention.

## Why re-applying `fix-ramen-channel.py` doesn't trigger this again

The ManifestWork, once regenerated to target `openshift-dr-system`/`openshift-dr-ops`, does
not oscillate back — confirm with:

```bash
oc get manifestwork ramen-dr-cluster -n local-cluster \
  -o jsonpath='{range .spec.workload.manifests[*]}{.kind}{"/"}{.metadata.name}{" ns="}{.metadata.namespace}{"\n"}{end}'
```

If this already shows `Namespace/openshift-dr-system` and `Namespace/openshift-dr-ops` (not
`openshift-operators`), the dangerous state has already resolved itself and recovery is just
about restoring what was deleted — there's no need to worry about a second wipe from
re-running Fix 03.

## Recovery

**This touches a shared system namespace — show the diagnostic output above and get
confirmation before running any step**, the same bar as Step 0f teardown in the monitor
prompt. Once confirmed:

### 1. Unblock namespace termination (only if `Terminating` and stuck)

```bash
for s in $(oc get secret -n openshift-operators -o name); do
  oc get "$s" -n openshift-operators -o jsonpath='{.metadata.finalizers}'
done
# for each secret carrying drpolicies.ramendr.openshift.io/policy-protection* finalizers:
oc patch secret <name> -n openshift-operators --type=json -p='[{"op":"remove","path":"/metadata/finalizers"}]'
```

These secrets are S3-profile credentials that `odfmo` regenerates fresh once reinstalled —
stripping their finalizers only unblocks deletion, it doesn't lose data ramen can't recreate.

### 2. Recreate the namespace + its global OperatorGroup

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: openshift-operators
  labels:
    kubernetes.io/metadata.name: openshift-operators
    openshift.io/cluster-monitoring: "true"
    pod-security.kubernetes.io/enforce: privileged
---
apiVersion: operators.coreos.com/v1
kind: OperatorGroup
metadata:
  name: global-operators
  namespace: openshift-operators
```

Wait for CVO first if you have time to spare (it co-owns this namespace as part of the
`OperatorLifecycleManager` capability payload) — but don't count on it: in this run CVO had an
unrelated, pre-existing `UpdatePayloadResourceForbidden` condition from early in the install
and never healed it within several minutes. If the namespace hasn't come back after ~1 minute,
just create it.

### 3. Re-subscribe `odf-multicluster-orchestrator` (same as Fix 07 step 1)

```bash
CSV=$(oc get packagemanifest odf-multicluster-orchestrator -n openshift-marketplace \
  -o jsonpath='{.status.channels[?(@.name=="stable-5.0")].currentCSV}')
cat <<EOF | oc apply -f -
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: odf-multicluster-orchestrator
  namespace: openshift-operators
spec:
  channel: stable-5.0
  name: odf-multicluster-orchestrator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
  installPlanApproval: Automatic
  startingCSV: $CSV
EOF
```

This also pulls in `odr-hub-operator` (the `ramen-hub-operator` deployment) as a dependency —
that's the component that owns `ramen-hub-operator-config`, so this step alone restores it.

### 4. Re-subscribe `openshift-gitops-operator` — **look up the channel, don't hardcode it**

The pipeline's own subscription manifest (visible in its log output) uses `channel: stable`,
but that channel does not exist in the `redhat-operators` catalog — only versioned channels
(`gitops-1.21`, …) and `latest` do. Recreating the subscription with a copy-pasted
`channel: stable` fails resolution (`ConstraintsNotSatisfiable`). Look it up instead:

```bash
oc get packagemanifest openshift-gitops-operator -n openshift-marketplace \
  -o jsonpath='{range .status.channels[*]}{.name}{" -> "}{.currentCSV}{"\n"}{end}'
# use "latest" (or the versioned channel matching the CSV you want)
```

```yaml
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: openshift-gitops-operator
  namespace: openshift-operators
spec:
  channel: latest
  installPlanApproval: Automatic
  name: openshift-gitops-operator
  source: redhat-operators
  sourceNamespace: openshift-marketplace
```

ArgoCD's data-plane pods (`openshift-gitops-server`, `openshift-gitops-application-controller`,
…) live in the separate `openshift-gitops` namespace and are not affected by any of this —
only the operator's own control-plane pod was lost.

### 5. Re-apply the S3 profile CA fix

`ramen-hub-operator-config` regenerates with `s3StoreProfiles` populated (odfmo re-derives
these from the still-live MirrorPeer/secrets) but **without** `caCertificates` — re-run the
"S3 profile CA fix" from Step 4 of the monitor prompt.

### 6. Verify twice

Run `verify-dr-stack.sh` — expect transient `Error`/`CrashLoopBackOff` on
`ramen-hub-operator` and `odfmo-controller-manager` for the first minute or two (API-server
timeouts during their first ConfigMap/MirrorPeer reconcile after reinstall); they self-heal.
Re-run once more a couple of minutes later per the normal "iterate to green" rule before
declaring ALL PASS.

## Gotcha hit during recovery: ambiguous `subscription`/`installplan` resource names

On an ACM-enabled hub, `oc get subscription` and `oc get installplan` without a fully
qualified group resolve to ACM's own `apps.open-cluster-management.io` CRDs (channel-based
app subscriptions), **not** OLM's `operators.coreos.com` ones — you'll get a confusing
`subscriptions.apps.open-cluster-management.io "x" not found` instead of OLM subscription
status. Always use the fully qualified name when diagnosing operator installs on a hub:

```bash
oc get subscriptions.operators.coreos.com -n openshift-operators
oc get installplans.operators.coreos.com -n openshift-operators
```

## Pipeline follow-up

Not yet root-caused on the ramen-hub-operator / OCM side — the controller and its logs from
the actual deletion event no longer exist, so the exact trigger at 06:37:31Z (vs. the config
going blank at ~06:02) could not be confirmed, only reconstructed from the post-incident
ManifestWork/namespace state. If this recurs, capturing `ramen-hub-operator` and
`odfmo-controller-manager` logs *before* intervening (not just the ConfigMap/ManifestWork
state) would close that gap.
