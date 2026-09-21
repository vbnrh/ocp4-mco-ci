# RDR 4.22 Deployment Issues & Fixes — May 7, 2026

## Environment
- **Clusters**: `dr1-may-7-26` (managed, us-east-2), `dr2-may-7-26` (hub/ACM, us-west-2)
- **OCP**: 4.22.0-0.nightly (CAPI-based)
- **ODF catalog**: `quay.io/rhceph-dev/ocs-registry:latest-stable-4.22.0`
- **Submariner**: v0.23.1
- **OADP**: 1.6.0 (unreleased)
- **Pipeline repo**: `vm-ocp-ci`, branch `rdr-4.21`

---

## Issue 1: subctl v0.23 Exits Immediately With Piped stdin

### Symptom
`subctl join` exits in ~2 seconds with code 1 after printing only the broker-info line and version. Retries 5 times with 60s delays, then fails the entire submariner deployment.

### Root Cause
The pipeline's `exec_cmd()` always sets `stdin=subprocess.PIPE` (line 50 in `src/utility/cmd.py`). subctl v0.23 does TTY detection for interactive gateway node selection prompts. When stdin is a pipe (not a TTY), it either fails the detection or hits an EOF on an unexpected stdin read and exits immediately.

### Fix
Rewrote `run_subctl_cmd()` in `src/deployment/submariner.py` to use `subprocess.run()` with `stdin=subprocess.DEVNULL` instead of going through `exec_cmd()`:

```python
def run_subctl_cmd(cmd=None):
    cmd = " ".join(["subctl", cmd])
    logger.info(f"Executing command: {cmd}")
    result = subprocess.run(
        shlex.split(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=600,
    )
    if result.stdout:
        logger.info(f"subctl stdout: {result.stdout.decode()}")
    if result.stderr:
        logger.warning(f"subctl stderr: {result.stderr.decode()}")
    if result.returncode:
        raise CommandFailed(
            f"Error during execution of command: {cmd}.\n"
            f"Error is {result.stderr.decode()}"
        )
```

### Additional Note
When running `subctl join` without a labeled gateway node, subctl prompts interactively to select one. With `stdin=subprocess.DEVNULL` this also fails silently. Ensure a worker node is pre-labeled with `submariner.io/gateway=true` before running join:
```bash
oc label node <node-name> submariner.io/gateway=true
```

---

## Issue 2: OADP 1.6 Not Available on 4.22 Nightlies

### Symptom
OADP subscription stays `Pending` — no PackageManifest for `redhat-oadp-operator` exists in any default catalog.

### Root Cause
OADP 1.6 is unreleased for 4.22. The `redhat-operators` catalog on these clusters is actually the OCS-specific catalog (`quay.io/rhceph-dev/ocs-registry:latest-stable-4.22.0`), not the standard Red Hat operators catalog. It does not include OADP.

### Fix — Three Prerequisites Required

**1. CatalogSource** — points to the unreleased OADP FBC image:
```yaml
apiVersion: operators.coreos.com/v1alpha1
kind: CatalogSource
metadata:
  name: redhat-oadp-operator-unreleased-catalog
  namespace: openshift-marketplace
spec:
  displayName: Unreleased Operator Catalog
  image: quay.io/redhat-user-workloads/ocp-art-tenant/art-fbc:oadp-1.6__v4.22__oadp-rhel9-operator
  publisher: Red Hat
  sourceType: grpc
  updateStrategy:
    registryPoll:
      interval: 10m
```

**2. ImageDigestMirrorSet** — redirects `registry.redhat.io/oadp/*` to the quay.io mirror where unreleased images live:
```yaml
apiVersion: config.openshift.io/v1
kind: ImageDigestMirrorSet
metadata:
  name: redhat-oadp-operator-unreleased-catalog
spec:
  imageDigestMirrors:
  - mirrors:
    - quay.io/redhat-user-workloads/ocp-art-tenant/art-images-share
    source: registry.redhat.io/oadp/oadp-operator-bundle
  # ... (20 entries covering all OADP images)
```

**3. Pull secret auth** — cluster pull-secret needs auth for `quay.io/redhat-user-workloads`:
```bash
# Extract auth from a working QE cluster, then patch:
oc get secret pull-secret -n openshift-config -o jsonpath='{.data.\.dockerconfigjson}' | base64 -d > /tmp/pull-secret.json
# Add quay.io/redhat-user-workloads auth entry, then:
oc set data secret/pull-secret -n openshift-config --from-file=.dockerconfigjson=/tmp/pull-secret-merged.json
```

### Ordering Matters
- IDMS and pull secret changes both trigger MCP rollouts (node restarts, ~10-15 min each)
- Apply IDMS + pull secret FIRST, wait for MCP rollout to complete
- THEN create CatalogSource + Subscription
- If subscription is created before MCP completes, OLM will attempt bundle unpacking, fail with `unauthorized` or `manifest unknown`, and cache the failure

### Pipeline Code Fix
Added `_ensure_oadp_catalog_source()` method in `src/deployment/oadp.py` that creates IDMS + CatalogSource before OADP install. Called in `do_deploy_oadp()` before `deploy_operator()`.

Changed `src/templates/oadp-deployment/subscription.yaml` to use `source: redhat-oadp-operator-unreleased-catalog`.

Added `src/templates/oadp-deployment/idms_oadp_unreleased.yaml` with 20 mirror entries.

### What's NOT Automated Yet
Pull secret setup for `quay.io/redhat-user-workloads` is still manual. The auth token was extracted from QE cluster `kmanohar-c1-m6`.

---

## Issue 3: OLM Caches Failed Bundle Unpack Results

### Symptom
After fixing IDMS/pull-secret and recreating the OADP subscription, the InstallPlan still shows `BundleUnpackFailed: DeadlineExceeded`. Deleting and recreating the subscription doesn't help — OLM reuses the cached failed result.

### Root Cause
OLM caches bundle unpack results in completed pods in `openshift-marketplace`. When a subscription is recreated, OLM finds the existing (failed) unpack job and reuses its result instead of retrying.

### Fix — Full Cleanup Cycle
```bash
# 1. Delete the subscription
oc delete sub redhat-oadp-operator -n openshift-adp

# 2. Delete the CatalogSource (forces OLM to drop cached package data)
oc delete catalogsource redhat-oadp-operator-unreleased-catalog -n openshift-marketplace

# 3. Delete ALL completed pods in openshift-marketplace (stale unpack jobs)
oc delete pods -n openshift-marketplace --field-selector=status.phase==Succeeded
oc delete pods -n openshift-marketplace --field-selector=status.phase==Failed

# 4. Restart catalog-operator to clear in-memory cache
oc delete pod -n openshift-operator-lifecycle-manager -l app=catalog-operator

# 5. Wait for catalog-operator to restart, then recreate CatalogSource
oc apply -f catalogsource.yaml
# Wait for CatalogSource to be READY

# 6. Recreate subscription
oc apply -f subscription.yaml
```

All 4 steps (delete sub, delete catalogsource, delete pods, restart catalog-operator) are necessary. Skipping any one can result in OLM reusing cached failures.

---

## Issue 4: Ramen ConfigMap `clusterServiceVersionName` Picks Wrong Channel

### Symptom
On managed clusters, the `ramen-dr-cluster-subscription` in `openshift-dr-system` fails with:
```
ConstraintsNotSatisfiable: no operators found with name odr-cluster-operator.v4.21.2-rhodf
in channel stable-4.22 of package odr-cluster-operator
```

### Root Cause
The `_patch_ramen_hub_namespace()` function in `src/framework/deployment.py` queries the CSV version using:
```
jsonpath={.status.channels[0].currentCSV}
```
`channels[0]` returns the first channel **alphabetically**, which is `stable-4.21` (CSV: `v4.21.2-rhodf`). But the configmap sets `channelName: stable-4.22`, and the `stable-4.22` channel has a different CSV (`v4.22.0-65.stable`).

When ramen-hub creates the subscription on managed clusters, it uses `clusterServiceVersionName` as `startingCSV`. Since `v4.21.2-rhodf` doesn't exist in the `stable-4.22` channel, OLM can't resolve the subscription.

### Fix
Changed the jsonpath to filter by the channel name that matches the configured `channelName`:

```python
# Before (broken):
csv_name = self._cmd_output(
    "oc get packagemanifest -n openshift-marketplace odr-cluster-operator"
    " -o jsonpath={.status.channels[0].currentCSV}"
)

# After (fixed):
channel = dr_op.get("channelName", "stable-4.22")
csv_name = self._cmd_output(
    "oc get packagemanifest -n openshift-marketplace odr-cluster-operator"
    f" -o jsonpath={{.status.channels[?(@.name=='{channel}')].currentCSV}}"
)
```

### Manual Recovery
If the configmap was already applied with the wrong CSV:
```bash
# 1. Patch configmap on hub
oc get configmap ramen-hub-operator-config -n openshift-operators -o json | \
  python3 -c "... fix clusterServiceVersionName ..." | oc apply -f -

# 2. Patch subscriptions on managed clusters (ramen may not auto-update them)
oc patch sub ramen-dr-cluster-subscription -n openshift-dr-system \
  --type=merge -p '{"spec":{"startingCSV":"odr-cluster-operator.v4.22.0-65.stable"}}'
```

---

## Issue 5: ManifestWork `drcconfig-mw` Stuck After CRD Creation

### Symptom
DRClusters remain `Validated=False(DRClusterConfigInProgress)` indefinitely even after odr-cluster-operator has been installed and the DRClusterConfig CRD exists.

### Root Cause
Timeline:
1. Ramen-hub creates `drcconfig-mw` ManifestWork at T+0
2. ACM work-agent tries to apply it, but DRClusterConfig CRD doesn't exist yet → `AppliedManifestFailed: the server doesn't have a resource type "DRClusterConfig"`
3. odr-cluster-operator installs at T+3min, creates the CRD
4. Work-agent does NOT automatically retry the failed ManifestWork (observedGeneration matches generation)

The ManifestWork stays in `Applied=False` state with a stale error message, even though the CRD now exists.

### Fix
Trigger a reconcile by annotating the ManifestWork (changes its generation):
```bash
# On the hub, for each managed cluster namespace:
oc annotate manifestwork drcconfig-mw -n dr1-may-7-26 \
  reconcile-trigger="$(date +%s)" --overwrite
oc annotate manifestwork drcconfig-mw -n local-cluster \
  reconcile-trigger="$(date +%s)" --overwrite
```

After annotation, the work-agent retries and successfully applies the DRClusterConfig. DRClusters transition to `Validated=True(Succeeded)` within seconds.

### Prevention
This is a race condition between ManifestWork creation and CRD availability. In the pipeline's `_patch_ramen_hub_namespace()`, the configmap should be applied BEFORE the MirrorPeer/DRPolicy (which trigger ManifestWork creation). Currently, the configmap is patched right after MCO deployment, before MirrorPeer — so the fix is actually in the ordering of odr-cluster-operator installation vs DRClusterConfig ManifestWork delivery.

A more robust fix would be to add a post-DRPolicy step that checks for stuck ManifestWorks and triggers reconciliation if the CRD exists but the ManifestWork is still failed.

---

## Summary of Code Changes

| File | Change |
|------|--------|
| `src/deployment/submariner.py` | Rewrote `run_subctl_cmd()` to use `subprocess.run()` with `stdin=subprocess.DEVNULL` |
| `src/deployment/oadp.py` | Added `_ensure_oadp_catalog_source()` — creates IDMS + CatalogSource before OADP install |
| `src/templates/oadp-deployment/subscription.yaml` | Changed source to `redhat-oadp-operator-unreleased-catalog` |
| `src/templates/oadp-deployment/idms_oadp_unreleased.yaml` | New: ImageDigestMirrorSet for unreleased OADP images |
| `src/utility/constants.py` | Added `OADP_IDMS_YAML` constant |
| `src/framework/deployment.py` | Fixed `_patch_ramen_hub_namespace()` CSV query to filter by channel name |
| `src/framework/deployment.py` | Added `detect_completed_phases()` for resume-from-failure |
| `src/deployment/discovered_dr.py` | MirrorPeer validation accepts both `ExchangedSecret` and `Ready` phases; timeout 600s |

## Remaining Manual Steps (Not Yet Automated)
1. Pull secret for `quay.io/redhat-user-workloads` — needs to be added to each cluster before OADP install
2. ManifestWork reconciliation trigger — if drcconfig-mw fails due to CRD race condition
3. Gateway node labeling — `submariner.io/gateway=true` must be set before `subctl join`
