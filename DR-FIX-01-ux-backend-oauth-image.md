# DR-FIX-01 — `ux-backend-server` stuck 1/2: oauth-proxy ImagePullBackOff

**Seen on:** dr1-oct-1-26 / dr2-oct-1-26, OCP 5.0.0-0.nightly-2026-09-29-171841, ODF `5.0.0-32.konflux`
**Blocks:** MirrorPeer peering → StorageClusterPeer → DRPolicy. Nothing downstream works.

## Symptom

```
$ oc get pods -n openshift-storage -l app=ux-backend-server
NAME                                 READY   STATUS             RESTARTS   AGE
ux-backend-server-6b9c8f7d44-abcde   1/2     ImagePullBackOff   0          2h
```

and, on the hub:

```
$ oc get mirrorpeer -o jsonpath='{.items[0].status}'
phase: Configuring        # later PeeringFailed
message: failed to fetch onboarding token for provider dr1-oct-1-26.
         secret 47956652-... not found in namespace dr1-oct-1-26
```

## Why it happens

`ux-backend-server` is a two-container pod: the ODF backend plus an `oauth-proxy`
sidecar. The sidecar image is not part of the ODF bundle — it comes from an env var
on the `odf-operator` CSV:

```
UX_BACKEND_OAUTH_IMAGE = quay.io/openshift/origin-oauth-proxy@sha256:3596…
```

On ODF `5.0.0-32.konflux` that digest is dead, and every route to it fails:

| Source | Result | Why |
|---|---|---|
| `quay.io/openshift/origin-oauth-proxy@sha256:3596…` | `manifest unknown` | garbage-collected upstream |
| `quay.io/rhceph-dev/origin-oauth-proxy` (ICSP mirror) | `unauthorized` | the CI robot account has no read grant on the `rhceph-dev/origin-*` repos |
| `brew.quay.io/openshift/origin-oauth-proxy` (ICSP mirror) | no auth | `brew.quay.io` has no entry in the pull secret — only `brew.registry.redhat.io` does |

The ICSP that defines those two mirrors is `df-repo-5.0.0-1790822701`.

> Worth being precise here, because the first read of this was wrong: the pull
> secret and the robot account are **fine**. `quay.io/rhceph-dev/ocs-registry` pulls
> without trouble with the same credentials. The account simply has no grant on the
> `origin-*` mirror repos specifically. Verify before blaming the pull secret:
>
> ```bash
> skopeo inspect --authfile data/pull-secret docker://quay.io/rhceph-dev/ocs-registry:5.0.0-32.konflux   # works
> skopeo inspect --authfile data/pull-secret docker://quay.io/rhceph-dev/origin-oauth-proxy:latest       # unauthorized
> ```

Note the other sidecar mirrored by the same ICSP, `origin-kube-rbac-proxy`, still
resolves upstream — which is why only the oauth sidecar broke, and why this looks
like a one-off rather than a systemic registry problem.

**The chain to DR:** the backend serves `/onboarding/peer-tokens` behind that proxy.
No proxy → no onboarding token → MCO cannot build the provider-mode secret →
MirrorPeer never leaves `Configuring`.

## What QE does

Nothing. They run ODF **`5.0.0-53.konflux`**, where the same env var already points at

```
quay.io/rhceph-dev/openshift-ose-oauth-proxy-rhel9@sha256:fb75f2dbb01de1bb3a6db689805b2906b705dde3e42a87405b991ccf7ae39344
```

— a repo our credentials **can** read (verified). Their `ux-backend-server` comes up
2/2 on a clean install with no intervention.

## Permanent fix — bump the ODF catalog

Already applied in this repo:

```yaml
# samples/2_cluster_acm_setup/override_config.yaml
# samples/2_cluster_acm_setup/override_hub_config.yaml
ocs_registry_image: "quay.io/rhceph-dev/ocs-registry:5.0.0-53.konflux"
```

`5.0.0-53.konflux` is the newest tag that exists (54/56/60 do not) and is digest-identical
to `latest-stable-5.0` (`sha256:a263aa63f542d0610c8d3a787597311124969f7c96308d94ad760f83618e9099`).
It is pinned by tag rather than digest deliberately — see the ODF catalog-pinning note
in the repo history for why `latest-stable-*` tags are not safe to track directly.

## Stopgap — for a cluster already running an affected build

Do **not** rebuild the cluster for this. Repoint the env var at the oauth-proxy image
from the cluster's own OCP release payload — always pullable, because the cluster
booted from that payload.

```bash
python3 scripts/dr-fixes/fix-ux-backend-oauth-image.py /tmp/dr1-<suffix>/auth/kubeconfig
python3 scripts/dr-fixes/fix-ux-backend-oauth-image.py /tmp/dr2-<suffix>/auth/kubeconfig
```

The script finds the `odf-operator` CSV, locates `UX_BACKEND_OAUTH_IMAGE` by name
(its index moves between builds, so do not hardcode one), and JSON-patches it.

### Manual equivalent

```bash
export KUBECONFIG=/tmp/dr1-<suffix>/auth/kubeconfig

# 1. Resolve a pullable oauth-proxy from the cluster's release payload
RELEASE=$(oc get clusterversion version -o jsonpath='{.status.desired.image}')
IMG=$(oc adm release info "$RELEASE" --image-for=oauth-proxy -a data/pull-secret)
echo "$IMG"
# e.g. quay.io/openshift-release-dev/ocp-v5.0-art-dev@sha256:568f321b30189a53e7af2b996b9b8a592e2d2b9bcb7ddc94c96627dcccf675b1

# 2. Find the env var's position in the CSV (do not assume env[2])
CSV=$(oc get csv -n openshift-storage -o name | grep odf-operator | cut -d/ -f2)
oc get csv "$CSV" -n openshift-storage -o json \
  | jq '.spec.install.spec.deployments[0].spec.template.spec.containers[0].env
        | to_entries[] | select(.value.name=="UX_BACKEND_OAUTH_IMAGE")'

# 3. Patch it (adjust the index from step 2)
oc patch csv "$CSV" -n openshift-storage --type=json -p "[{
  \"op\":\"replace\",
  \"path\":\"/spec/install/spec/deployments/0/spec/template/spec/containers/0/env/2/value\",
  \"value\":\"$IMG\"}]"

# 4. OLM rolls the deployment itself
oc get pods -n openshift-storage -l app=ux-backend-server -w
```

Patching the CSV — not the Deployment — matters. OLM owns the Deployment and reverts
any direct edit, including `oc rollout restart` annotations.

## Verify

```bash
oc get pods -n openshift-storage -l app=ux-backend-server      # both 2/2 Running
oc get mirrorpeer -A -o jsonpath='{.items[0].status.phase}'    # progresses past Configuring
```

Confirmed on dr1-oct-1-26 and dr2-oct-1-26: the `ux-backend-server` pod on each
cluster is `2/2 Running`, with the sidecar on
`quay.io/openshift-release-dev/ocp-v5.0-art-dev@sha256:568f321b…`.

## Follow-up worth filing

- Request a read grant on `quay.io/rhceph-dev/origin-*` for the CI robot account, so
  the ICSP mirror actually works the next time an upstream digest is GC'd.
- Ask ODF to stop referencing a mutable upstream `quay.io/openshift/origin-*` digest
  from a shipped CSV.
