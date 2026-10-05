# DR-FIX-04 — DRCluster stuck `DRClusterConfigInProgress` after the config already applied

**Seen on:** dr2-oct-1-26 (hub), ramen shipped with ODF `5.0.0-32.konflux`
**Blocks:** DRPolicy validation — the last step before workloads can be enrolled.
**Not a build issue.** Unlike DR-FIX-01/02/03, this is a ramen reconcile-trigger gap. It did not reproduce on QE's clusters, but nothing in the newer build fixes it either; it is a race.

## Symptom

Everything upstream is correct — `odr-cluster-operator` is `Succeeded` on both
spokes and the DRClusterConfig CRs exist — and yet:

```bash
$ oc get drcluster -o jsonpath='{range .items[*]}{.metadata.name}: {.status.conditions[?(@.type=="Validated")].status}({.status.conditions[?(@.type=="Validated")].reason}){"\n"}{end}'
dr1-oct-1-26: False(DRClusterConfigInProgress)
local-cluster: False(DRClusterConfigInProgress)

$ oc get manifestwork drcconfig-mw -n dr1-oct-1-26 \
    -o jsonpath='{.status.conditions[?(@.type=="Applied")].status}'
True          # the thing it claims to be waiting for is already done
```

Distinguishing it from DR-FIX-03: there, `oc get csv -n openshift-dr-system` on the
spoke is empty. Here it is `Succeeded`. Same condition, different cause.

## Why it happens

In [`internal/controller/drcluster_controller.go`](https://github.com/RamenDR/ramen):

```go
func (u *drclusterInstance) ensureDRClusterConfig() error {
    drcConfig, err := u.generateDRClusterConfig()
    ...
    if err := u.mwUtil.CreateOrUpdateDRCConfigManifestWork(u.object.Name, *drcConfig); err != nil { ... }

    if !u.mwUtil.IsManifestApplied(u.object.Name, util.MWTypeDRCConfig) {
        return fmt.Errorf("DRClusterConfig is not applied to cluster (%s)", u.object.Name)
    }
    return nil
}
```

and on the error path, `drcluster_controller.go:446`:

```go
u.validatedSetFalseAndUpdate("DRClusterConfigInProgress", err)
```

So the first pass is *expected* to fail: ramen creates the ManifestWork and
immediately checks whether it has been applied, which it has not been yet. The
condition goes False and ramen relies on a later event to re-reconcile.

That later event never arrives. ACM's work-agent eventually reports
`Applied=True` on `drcconfig-mw`, but ramen's ManifestWork watch predicate drops it:

```bash
$ oc logs -n openshift-operators deploy/ramen-hub-operator | grep Filtering
... Filtering ManifestWork (drcconfig-mw/dr1-oct-1-26)
```

The predicate does not map that ManifestWork back to its owning DRCluster, and
nothing requeues it. There is no periodic resync on this path either, so the
DRCluster sits at `False` indefinitely while its actual precondition is satisfied.

Any reconcile at all resolves it — the next pass reads `Applied=True` and flips
the condition. The bug is purely that nothing triggers that pass.

## Fix — force one reconcile

```bash
bash scripts/dr-fixes/nudge-drclusters.sh /tmp/dr2-<suffix>/auth/kubeconfig
```

The script annotates every DRCluster and then polls up to 300s for `Validated=True`.

### Manual equivalent

```bash
export KUBECONFIG=/tmp/dr2-<suffix>/auth/kubeconfig
for c in $(oc get drcluster -o jsonpath='{.items[*].metadata.name}'); do
  oc annotate drcluster "$c" "ramen-nudge=$(date +%s)" --overwrite
done
```

Any spec/metadata write works — an annotation is the least invasive. Deleting and
recreating the DRCluster also works but is much riskier: a DRCluster referenced by
a DRPolicy should not be churned once workloads exist.

**Before reaching for this, rule out the real failures.** The nudge is legitimate
only when the ManifestWork is genuinely `Applied=True` and ramen is simply not
looking. If `drcconfig-mw` is not applied, or the spoke has no
`odr-cluster-operator`, nudging just re-reports the same accurate error — go back
to [DR-FIX-03](DR-FIX-03-ramen-drclusteroperator-channel.md).

```bash
# preconditions that must hold before nudging
oc get manifestwork drcconfig-mw -n <spoke> -o jsonpath='{.status.conditions[?(@.type=="Applied")].status}'  # True
oc --kubeconfig <spoke-kubeconfig> get csv -n openshift-dr-system                                           # Succeeded
oc --kubeconfig <spoke-kubeconfig> get drclusterconfig                                                      # exists
```

## Verify

```bash
oc get drcluster -o jsonpath='{range .items[*]}{.metadata.name}: {.status.conditions[?(@.type=="Validated")].status}({.status.conditions[?(@.type=="Validated")].reason}){"\n"}{end}'
# dr1-oct-1-26: True(Succeeded)
# local-cluster: True(Succeeded)

oc get drpolicy -o jsonpath='{range .items[*]}{.metadata.name}={.status.conditions[?(@.type=="Validated")].status}{"\n"}{end}'
# odr-policy-5m=True
```

Confirmed on dr2-oct-1-26: both DRClusters went `Validated=True(Succeeded)` within
seconds of the annotation, and `odr-policy-5m` validated immediately after.

## Follow-up worth filing

Upstream ramen bug: the DRCluster controller should either map `MWTypeDRCConfig`
ManifestWork events back to the owning DRCluster in its watch predicate, or requeue
with a backoff when `ensureDRClusterConfig()` returns the
"DRClusterConfig is not applied" error. As written, a DRCluster can remain
permanently `Validated=False` while its precondition is satisfied — and it stays
that way across hub-operator restarts.
