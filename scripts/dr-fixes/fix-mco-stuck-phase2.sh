#!/bin/bash
# Unblock MCO when it is stuck in Phase 2 "waiting for ManagedClusterAddon tokenexchange
# to be available" after the odfmo-controller-manager pod crashed mid-reconcile.
#
# odfmo crashes during Phase 1 (installAgents). On restart it re-enters Phase 2 but
# finds no ManifestWork because Phase 1 never completed. Deleting the stale MCA objects
# forces MCO to re-run installAgents → ManifestWork created → agent pods start →
# onboarding token secret appears → StorageClusterPeer peered → MirrorPeer Ready.
#
# Trigger: MirrorPeer stuck Configuring/Failed AND odfmo log shows
#   "waiting for ManagedClusterAddon tokenexchange to be available"
#   AND no addon-tokenexchange-deploy-0 ManifestWork on the spokes.
#
# Usage: fix-mco-stuck-phase2.sh <hub-kubeconfig>
#        (spoke kubeconfigs are not needed — MCAs are hub-side objects)
set -euo pipefail
KUBECONFIG_PATH=${1:?usage: $0 <hub-kubeconfig>}
OC=(oc --kubeconfig "$KUBECONFIG_PATH")

echo "=== Checking odfmo phase ==="
"${OC[@]}" logs -n openshift-operators \
  -l app.kubernetes.io/name=odf-multicluster-orchestrator --tail=20 2>/dev/null \
  | grep -iE "phase|tokenexchange|ManagedClusterAddon" | tail -5 || true

echo "=== ManagedClusterAddons for tokenexchange ==="
"${OC[@]}" get managedclusteraddon -A --no-headers 2>/dev/null | grep -i tokenexchange || echo "none found"

echo "=== ManifestWork addon-tokenexchange-deploy-0 ==="
"${OC[@]}" get manifestwork -A --no-headers 2>/dev/null | grep -i tokenexchange || echo "none found"

read -rp "Delete all tokenexchange ManagedClusterAddons to force MCO re-run? [y/N] " confirm
if [[ "$confirm" != "y" && "$confirm" != "Y" ]]; then
  echo "Aborted."
  exit 0
fi

# Delete MCA on every cluster (hub will recreate them)
for ns in $("${OC[@]}" get managedclusteraddon -A --no-headers 2>/dev/null \
            | grep -i tokenexchange | awk '{print $1}'); do
  echo "Deleting managedclusteraddon/tokenexchange in namespace $ns"
  "${OC[@]}" delete managedclusteraddon tokenexchange -n "$ns" --ignore-not-found
done

echo "Waiting up to 300s for ManifestWork addon-tokenexchange-deploy-0 to appear..."
for _ in $(seq 1 60); do
  mw=$("${OC[@]}" get manifestwork -A --no-headers 2>/dev/null | grep -c tokenexchange || true)
  if [ "${mw:-0}" -ge 1 ]; then
    echo "ManifestWork created — MCO re-ran installAgents"
    break
  fi
  sleep 5
done

echo "=== MirrorPeer phase ==="
"${OC[@]}" get mirrorpeer -o jsonpath='{.items[0].status.phase}' 2>/dev/null; echo
echo "Wait ~2 min then check MirrorPeer → Ready and StorageClusterPeer → Peered"
