#!/bin/bash
# Kick ramen-hub into re-reconciling every DRCluster.
#
# ramen's DRCluster controller filters ManifestWork events it does not recognise
# ("Filtering ManifestWork (drcconfig-mw/...)") and does not requeue the owning
# DRCluster, so a DRCluster can sit at Validated=False/DRClusterConfigInProgress
# forever even though the DRClusterConfig it was waiting for already applied
# cleanly. Touching an annotation forces one more reconcile, which observes the
# applied ManifestWork and flips the condition to True. See DR-FIX-04.
#
# Usage: nudge-drclusters.sh <hub-kubeconfig>
set -euo pipefail
KUBECONFIG_PATH=${1:?usage: $0 <hub-kubeconfig>}
OC=(oc --kubeconfig "$KUBECONFIG_PATH")

STAMP=$(date +%s)
for c in $("${OC[@]}" get drcluster -o jsonpath='{.items[*].metadata.name}'); do
  echo "nudging drcluster/$c"
  "${OC[@]}" annotate drcluster "$c" "ramen-nudge=$STAMP" --overwrite >/dev/null
done

echo "waiting up to 300s for Validated=True on all DRClusters..."
for _ in $(seq 1 60); do
  states=$("${OC[@]}" get drcluster \
    -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Validated")].status}{" "}{end}')
  if [ -n "$states" ] && ! echo "$states" | tr ' ' '\n' | grep -qv '^\(True\)\?$'; then
    echo "all DRClusters Validated=True"
    exit 0
  fi
  sleep 5
done

echo "still not validated: $("${OC[@]}" get drcluster \
  -o jsonpath='{range .items[*]}{.metadata.name}={.status.conditions[?(@.type=="Validated")].status}({.status.conditions[?(@.type=="Validated")].reason}) {end}')"
exit 1
