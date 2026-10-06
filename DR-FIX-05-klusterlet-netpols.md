# DR-FIX-05 — Hub klusterlet CrashLoops: missing NetworkPolicies in `open-cluster-management-agent`

**Seen on:** dr2-oct-6-26 (hub), OCP 5.0.0-0.nightly-2026-10-02-094431, MCE bundled with ACM 5.0
**Blocks:** Everything. local-cluster stays AVAILABLE=Unknown → MCH stuck "Installing" → MirrorPeer fails → no DR stack.

## Symptom

Pipeline exits after ~2h with these FAILs:
```
[FAIL] MCH status: Installing   (never reaches Running)
[FAIL] MirrorPeer: Failed       (local-cluster_ocs-storagecluster not found in ConfigMap)
[FAIL] DRPolicy: not found
```

On the hub cluster directly:
```bash
$ oc get pod -n open-cluster-management-agent
NAME                         READY   STATUS             RESTARTS   AGE
klusterlet-xxx               0/1     CrashLoopBackOff   27         62m

$ oc logs -n open-cluster-management-agent klusterlet-xxx
<no output — pod crashes before writing anything>

$ oc get managedcluster local-cluster -o jsonpath='{.status.conditions[?(@.type=="ManagedClusterConditionAvailable")].status}'
Unknown
```

## Why it happens

MCE creates the `open-cluster-management-agent` namespace with a `default-deny-all`
NetworkPolicy (blocks all ingress **and** egress) but on OCP 5.0 omits the 3 companion
allow policies that were present on OCP 4.x. The klusterlet pod starts, tries to
reach DNS or the API server, gets dropped by the deny-all before the allow policies
can be applied, and crashes immediately — leaving no logs and no way to recover on its
own.

The 3 missing policies:

| Name | Purpose |
|---|---|
| `allow-dns-and-api` | Egress: DNS (53/5353) + HTTPS (443/6443) for all pods |
| `klusterlet` | Ingress+Egress from/to pod-local peers + 443 outbound |
| `klusterlet-agent` | Same as klusterlet + port 9443 |

Without these the klusterlet cannot phone home, `local-cluster` stays `AVAILABLE=Unknown`,
MCE/MCH cannot progress to `Running`, and MirrorPeer fails because the ConfigMap it
reads only lists managed clusters with Available=True.

**Timeline from oct-6-26:**
```
01:48  MCE creates namespace + default-deny-all
03:11  default-deny-all present (seen in managedFields)
03:11–04:14  klusterlet in CrashLoopBackOff (62m, 27 restarts, no logs)
04:14  fix-klusterlet-netpols.sh applied 3 allow policies
04:15  klusterlet recovered, local-cluster AVAILABLE=True
04:16  MirrorPeer → Ready, StorageClusterPeer → Peered
04:35  ALL PASS
```

## Permanent fix — pipeline change needed

The pipeline should apply these 3 policies immediately after the hub OCP cluster is
up and before (or concurrent with) ACM/MCE installation. The right place is in
`src/framework/deployment.py` where the hub post-install steps run, guarded by
`if cluster.MULTICLUSTER.get("acm_cluster")`.

This is a new bug relative to oct-1-26 (which deployed without this failure). It may
be a regression in the OCP 5.0 nightly between the two runs, or a timing-dependent
race that oct-1-26 happened to win.

## Stopgap — apply the 3 missing policies

Run as soon as you see klusterlet in CrashLoopBackOff on the hub — do **not** wait
for the pipeline to give up. The policies are idempotent.

```bash
python3 scripts/dr-fixes/fix-klusterlet-netpols.sh <hub-kubeconfig>
```

Or from the bastion:
```bash
ssh ec2-user@<bastion> sudo docker exec pipeline bash \
  /app/scripts/dr-fixes/fix-klusterlet-netpols.sh /tmp/dr2-<suffix>/auth/kubeconfig
```

The script waits for the namespace to exist, applies the 3 policies, then polls for
`local-cluster AVAILABLE=True` (typically < 2 minutes after apply).

### Manual equivalent

```bash
export KUBECONFIG=/tmp/dr2-<suffix>/auth/kubeconfig
NS=open-cluster-management-agent

# 1. Check what's there
oc get networkpolicy -n $NS

# 2. If only default-deny-all exists, apply the three allow policies
oc apply -n $NS -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-dns-and-api
  namespace: open-cluster-management-agent
spec:
  podSelector: {}
  policyTypes: [Egress]
  egress:
    - ports: [{port: 5353, protocol: UDP}, {port: 5353, protocol: TCP}]
    - ports: [{port: 53, protocol: UDP}, {port: 53, protocol: TCP}]
    - ports: [{port: 443, protocol: TCP}, {port: 6443, protocol: TCP}]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: klusterlet
  namespace: open-cluster-management-agent
spec:
  podSelector:
    matchLabels:
      app: klusterlet
  policyTypes: [Ingress, Egress]
  ingress:
    - from: [{podSelector: {}}]
  egress:
    - to: [{podSelector: {}}]
    - ports: [{port: 443, protocol: TCP}]
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: klusterlet-agent
  namespace: open-cluster-management-agent
spec:
  podSelector:
    matchLabels:
      app: klusterlet-agent
  policyTypes: [Ingress, Egress]
  ingress:
    - from: [{podSelector: {}}]
  egress:
    - ports: [{port: 443, protocol: TCP}, {port: 9443, protocol: TCP}]
    - to: [{podSelector: {}}]
EOF

# 3. klusterlet recovers on its own once it can reach DNS
oc get pod -n $NS -w
oc get managedcluster local-cluster -o jsonpath='{.status.conditions[?(@.type=="ManagedClusterConditionAvailable")].status}'
# → True within ~90s
```

## How to catch it early (before the pipeline gives up)

Poll during the ACM install phase (~01:48–03:30 in a normal run):
```bash
oc get pod -n open-cluster-management-agent --no-headers 2>/dev/null | grep -v Running
# If klusterlet shows CrashLoopBackOff with AGE > 5m → apply the fix
oc get networkpolicy -n open-cluster-management-agent
# If only default-deny-all → confirmed missing policies
```

## Verify

```bash
oc get managedcluster local-cluster -o jsonpath='{.status.conditions[?(@.type=="ManagedClusterConditionAvailable")].status}'
# True
oc get mch -A -o jsonpath='{.items[0].status.phase}'
# Running
oc get mirrorpeer -o jsonpath='{.items[0].status.phase}'
# Ready
```
