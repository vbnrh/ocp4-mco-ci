#!/bin/bash
# Apply the 3 missing NetworkPolicies in open-cluster-management-agent on the hub cluster.
#
# MCE creates open-cluster-management-agent with a default-deny-all NetworkPolicy but
# on OCP 5.0 it omits the 3 companion allow policies. The klusterlet pod cannot reach
# DNS, the API server, or its own sidecar, so it CrashLoopBackOff indefinitely.
# local-cluster stays AVAILABLE=Unknown → MCH stuck "Installing" → MirrorPeer fails.
#
# Apply as soon as the namespace exists on the hub (before or immediately after
# local-cluster import begins). Idempotent — safe to re-apply. See DR-FIX-05.
#
# Usage: fix-klusterlet-netpols.sh <hub-kubeconfig>
set -euo pipefail
KUBECONFIG_PATH=${1:?usage: $0 <hub-kubeconfig>}
OC=(oc --kubeconfig "$KUBECONFIG_PATH" -n open-cluster-management-agent)

# Wait for namespace to exist (created by MCE during hub install)
echo "Waiting for open-cluster-management-agent namespace..."
for _ in $(seq 1 60); do
  "${OC[@]}" get namespace open-cluster-management-agent >/dev/null 2>&1 && break
  sleep 10
done

echo "Applying allow-dns-and-api..."
"${OC[@]}" apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-dns-and-api
  namespace: open-cluster-management-agent
spec:
  podSelector: {}
  policyTypes:
    - Egress
  egress:
    # mDNS / cluster-internal DNS
    - ports:
        - port: 5353
          protocol: UDP
        - port: 5353
          protocol: TCP
    # kube-dns
    - ports:
        - port: 53
          protocol: UDP
        - port: 53
          protocol: TCP
    # HTTPS + OCP API
    - ports:
        - port: 443
          protocol: TCP
        - port: 6443
          protocol: TCP
EOF

echo "Applying klusterlet..."
"${OC[@]}" apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: klusterlet
  namespace: open-cluster-management-agent
spec:
  podSelector:
    matchLabels:
      app: klusterlet
  policyTypes:
    - Ingress
    - Egress
  ingress:
    - from:
        - podSelector: {}
  egress:
    - to:
        - podSelector: {}
    - ports:
        - port: 443
          protocol: TCP
EOF

echo "Applying klusterlet-agent..."
"${OC[@]}" apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: klusterlet-agent
  namespace: open-cluster-management-agent
spec:
  podSelector:
    matchLabels:
      app: klusterlet-agent
  policyTypes:
    - Ingress
    - Egress
  ingress:
    - from:
        - podSelector: {}
  egress:
    - ports:
        - port: 443
          protocol: TCP
        - port: 9443
          protocol: TCP
    - to:
        - podSelector: {}
EOF

echo "Waiting up to 120s for klusterlet to recover..."
for _ in $(seq 1 24); do
  phase=$(oc --kubeconfig "$KUBECONFIG_PATH" get klusterlet klusterlet \
    -o jsonpath='{.status.conditions[?(@.type=="Applied")].status}' 2>/dev/null)
  avail=$(oc --kubeconfig "$KUBECONFIG_PATH" get managedcluster local-cluster \
    -o jsonpath='{.status.conditions[?(@.type=="ManagedClusterConditionAvailable")].status}' 2>/dev/null)
  echo "  klusterlet Applied=$phase  local-cluster AVAILABLE=$avail"
  [ "$avail" = "True" ] && echo "local-cluster AVAILABLE=True — done" && exit 0
  sleep 5
done

echo "Still not available — check klusterlet pod logs:"
echo "  oc --kubeconfig $KUBECONFIG_PATH logs -n open-cluster-management-agent -l app=klusterlet"
exit 1
