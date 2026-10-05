# DR-FIX-02 — `ux-backend-proxy` NetworkPolicy blocks the token-exchange-agent

**Seen on:** dr1-oct-1-26 / dr2-oct-1-26, ODF `5.0.0-32.konflux`
**Blocks:** MirrorPeer peering. Looks identical to [DR-FIX-01](DR-FIX-01-ux-backend-oauth-image.md) from the hub, so check both.

## Symptom

`ux-backend-server` is healthy (2/2 Running) and yet MirrorPeer still fails with the
same onboarding-token error:

```
failed to fetch onboarding token for provider dr1-oct-1-26.
secret 47956652-... not found in namespace dr1-oct-1-26
```

From the agent's own logs:

```bash
$ oc logs -n openshift-storage -l app=token-exchange-agent --tail=20
... dial tcp 172.30.x.x:8888: connect: connection refused
```

The distinguishing signal: the backend is up, the Service exists, but the connection
is refused at the pod rather than timing out at DNS.

## Why it happens

`odf-operator` ships a NetworkPolicy named `ux-backend-proxy` that selects
`app=ux-backend-server` and admits ingress on 8888 only from the console and from
within its own tightly-scoped set of peers. On ODF `5.0.0-32.konflux` the
`token-exchange-agent` is not in that set — but it is exactly the component that
must call `/onboarding/peer-tokens` to drive provider-mode onboarding.

The obvious move — patch `ux-backend-proxy` to add the rule — does not hold.
`odf-operator` owns the object and rewrites `spec` on every reconcile:

```bash
$ oc get networkpolicy ux-backend-proxy -n openshift-storage -o yaml | yq '.metadata.managedFields[].manager'
odf-operator        # op: Update, time: 2026-10-01T07:33:49Z
```

Our pipeline applied the rule at 04:29:56; the operator overwrote it at 07:33:49.
The pipeline looked like it had worked and the cluster quietly regressed hours later.

## What QE does

Nothing. On ODF `5.0.0-53.konflux` the operator-owned policy natively admits the whole
`openshift-storage` namespace:

```yaml
ingress:
  - from:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: openshift-storage
```

which covers the agent, since it runs in that namespace on every spoke.

## Permanent fix — bump the ODF catalog

Same bump as DR-FIX-01: `ocs_registry_image: quay.io/rhceph-dev/ocs-registry:5.0.0-53.konflux`
in both `samples/2_cluster_acm_setup/override_config.yaml` and `override_hub_config.yaml`.

## Stopgap — ship a second, additive policy

NetworkPolicy is **additive**: a pod's allowed ingress is the union of every policy
whose `podSelector` matches it. So instead of fighting the operator for ownership of
`ux-backend-proxy`, add a separate policy it does not manage.

```bash
for K in /tmp/dr1-<suffix>/auth/kubeconfig /tmp/dr2-<suffix>/auth/kubeconfig; do
  oc --kubeconfig "$K" apply -f scripts/dr-fixes/np-token-exchange.yaml -n openshift-storage
done
```

The manifest is [`scripts/dr-fixes/np-token-exchange.yaml`](scripts/dr-fixes/np-token-exchange.yaml):

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: ux-backend-proxy-token-exchange-allow
  namespace: openshift-storage
spec:
  podSelector:
    matchLabels:
      app: ux-backend-server
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              app: token-exchange-agent
      ports:
        - port: 8888
          protocol: TCP
```

Apply it on **every** cluster running a token-exchange-agent — both spokes, and the
hub too when the hub is itself a DRCluster (which it is in this 2-cluster topology).

## Pipeline change

`src/deployment/discovered_dr.py` → `_expose_provider_endpoints()` previously patched
the operator-owned policy in place. It now applies this separate policy instead, so
the fix survives operator reconciles even on affected builds.

## Verify

```bash
oc get networkpolicy -n openshift-storage | grep token-exchange
# ux-backend-proxy-token-exchange-allow   app=ux-backend-server

# prove the path end to end
AGENT=$(oc get pod -n openshift-storage -l app=token-exchange-agent -o name | head -1)
oc exec -n openshift-storage "$AGENT" -- curl -sk -o /dev/null -w '%{http_code}\n' \
  https://ux-backend-proxy.openshift-storage.svc:8888/
```

Confirmed on both clusters; MirrorPeer went `Ready` ("Setup is completed") afterwards.

## General lesson

Before patching any resource in an operator-managed namespace, check
`.metadata.managedFields[].manager`. If an operator owns it, either change the input
the operator reads or add an adjacent object with additive semantics — do not patch
the output and assume it sticks.
