#!/bin/bash
# End-to-end health check for a 2-cluster Regional-DR stack (spoke + hub/local-cluster).
#
# Usage: verify-dr-stack.sh <spoke-kubeconfig> <hub-kubeconfig>
#
# Run it straight from the pipeline container on the bastion:
#   ssh ec2-user@<bastion> sudo docker exec pipeline bash /app/scripts/dr-fixes/verify-dr-stack.sh \
#     /tmp/dr1-<suffix>/auth/kubeconfig /tmp/dr2-<suffix>/auth/kubeconfig
#
# Exits with the number of failed checks. INFO lines are not failures: they cover
# state that only exists once a workload has been DR-protected from the ACM UI.
set -u
K1=${1:?usage: $0 <spoke-kubeconfig> <hub-kubeconfig>}
K2=${2:?usage: $0 <spoke-kubeconfig> <hub-kubeconfig>}
oc1(){ oc --kubeconfig "$K1" "$@" 2>/dev/null; }
oc2(){ oc --kubeconfig "$K2" "$@" 2>/dev/null; }

F=0
# p <label> <ok|anything-else> <detail>.  Always quote $2 at the call site: an
# unquoted empty command substitution collapses and shifts <detail> into $2,
# which swallows the diagnostic on exactly the failures you need it for.
p(){ if [ "$2" = ok ]; then printf 'PASS  %-44s (%s)\n' "$1" "$3"
     else printf 'FAIL  %-44s (%s)\n' "$1" "$3"; F=$((F+1)); fi; }
i(){ printf 'INFO  %-44s (%s)\n' "$1" "$2"; }

echo "spoke=$K1"
echo "hub=$K2"
echo

# --- Network -----------------------------------------------------------------
g1=$(oc1 get gateways.submariner.io -n submariner-operator -o jsonpath='{.items[*].status.connections[*].status}')
g2=$(oc2 get gateways.submariner.io -n submariner-operator -o jsonpath='{.items[*].status.connections[*].status}')
bad=$(echo "$g1 $g2" | tr ' ' '\n' | grep -c -v -e '^connected$' -e '^$')
p "NET  Submariner tunnel connected" \
  "$([ -n "$g1" ] && [ -n "$g2" ] && [ "$bad" = 0 ] && echo ok)" \
  "spoke=${g1:-none} hub=${g2:-none}"

n=1
for K in "$K1" "$K2"; do
  O(){ oc --kubeconfig "$K" "$@" 2>/dev/null; }

  # jsonpath joins a list with a single space, so a ready 2-container pod is "true true"
  tot=$(O get pods -n openshift-storage -l app=ux-backend-server --no-headers | grep -c .)
  rdy=$(O get pods -n openshift-storage -l app=ux-backend-server \
        -o jsonpath='{range .items[*]}{.status.containerStatuses[*].ready}{"\n"}{end}' \
        | grep -c '^true true$')
  p "NET  ux-backend-server all containers ready (c$n)" \
    "$([ "${tot:-0}" -ge 1 ] && [ "$rdy" = "$tot" ] && echo ok)" \
    "ready=$rdy/$tot — if short see DR-FIX-01"

  tp=$(O get networkpolicy ux-backend-proxy-token-exchange-allow -n openshift-storage -o name)
  p "NET  token-exchange netpol present (c$n)" \
    "$([ -n "$tp" ] && echo ok)" "${tp:-missing — see DR-FIX-02}"

  an=$(O get storagecluster ocs-storagecluster -n openshift-storage \
        -o jsonpath='{.metadata.annotations.ocs\.openshift\.io/api-server-exported-address}')
  p "NET  provider endpoint annotated (c$n)" "$([ -n "$an" ] && echo ok)" "${an:-none}"
  n=$((n+1))
done

# --- Peering -----------------------------------------------------------------
v=$(oc2 get mirrorpeer -o jsonpath='{.items[0].status.phase}')
p "PEER MirrorPeer Ready" "$([ "$v" = Ready ] && echo ok)" \
  "${v:-none} — if Configuring/PeeringFailed see DR-FIX-01 then DR-FIX-02"
a=$(oc1 get storageclusterpeer -n openshift-storage -o jsonpath='{.items[0].status.state}')
b=$(oc2 get storageclusterpeer -n openshift-storage -o jsonpath='{.items[0].status.state}')
p "PEER StorageClusterPeer Peered x2" \
  "$([ "$a" = Peered ] && [ "$b" = Peered ] && echo ok)" "spoke=${a:-none} hub=${b:-none}"

# --- DR control plane --------------------------------------------------------
ch=$(oc2 get cm ramen-hub-operator-config -n openshift-operators \
      -o jsonpath='{.data.ramen_manager_config\.yaml}' | awk '/^  channelName:/{print $2; exit}')
p "DR   ramen drClusterOperator channel" "$([ "$ch" = "stable-5.0" ] && echo ok)" \
  "${ch:-none} — if stale see DR-FIX-03"

n=1
for K in "$K1" "$K2"; do
  csv=$(oc --kubeconfig "$K" get csv -n openshift-dr-system \
        -o jsonpath='{range .items[?(@.spec.displayName=="Openshift DR Cluster Operator")]}{.metadata.name}={.status.phase}{end}' 2>/dev/null)
  p "DR   odr-cluster-operator Succeeded (c$n)" \
    "$(echo "$csv" | grep -q '=Succeeded$' && echo ok)" "${csv:-not installed — see DR-FIX-03}"
  n=$((n+1))
done

d=$(oc2 get drcluster \
    -o jsonpath='{range .items[*]}{.metadata.name}={.status.conditions[?(@.type=="Validated")].status}({.status.conditions[?(@.type=="Validated")].reason}) {end}')
p "DR   DRClusters Validated=True" \
  "$([ -n "$d" ] && ! echo "$d" | grep -qE '=(False|Unknown)' && echo ok)" \
  "${d:-none}— if stuck see DR-FIX-04"
d=$(oc2 get drpolicy \
    -o jsonpath='{range .items[*]}{.metadata.name}={.status.conditions[?(@.type=="Validated")].status} {end}')
p "DR   DRPolicy Validated=True" \
  "$([ -n "$d" ] && ! echo "$d" | grep -qE '=(False|Unknown)' && echo ok)" "${d:-none}"

cfg=$(oc2 get cm ramen-hub-operator-config -n openshift-operators -o jsonpath='{.data.ramen_manager_config\.yaml}')
np=$(echo "$cfg" | grep -c s3ProfileName); nc=$(echo "$cfg" | grep -c caCertificates)
p "DR   every S3 profile carries the CA" \
  "$([ "$np" -ge 2 ] && [ "$np" = "$nc" ] && echo ok)" "profiles=$np withCA=$nc"

# --- Replication -------------------------------------------------------------
n=1
for K in "$K1" "$K2"; do
  en=$(oc --kubeconfig "$K" get cephblockpool ocs-storagecluster-cephblockpool \
        -n openshift-storage -o jsonpath='{.spec.mirroring.enabled}' 2>/dev/null)
  pr=$(oc --kubeconfig "$K" get cephblockpool ocs-storagecluster-cephblockpool \
        -n openshift-storage -o jsonpath='{.spec.mirroring.peers.secretNames[0]}' 2>/dev/null)
  md=$(oc --kubeconfig "$K" get pods -n openshift-storage -l app=rook-ceph-rbd-mirror \
        --no-headers 2>/dev/null | grep -c Running)
  p "REPL RBD mirroring bootstrapped (c$n)" \
    "$([ "$en" = true ] && [ -n "$pr" ] && [ "${md:-0}" -ge 1 ] && echo ok)" \
    "enabled=${en:-false} peer=${pr:+yes} rbd-mirror=$md"

  r=$(oc --kubeconfig "$K" get dataprotectionapplication velero -n openshift-adp \
      -o jsonpath='{.status.conditions[?(@.type=="Reconciled")].status}' 2>/dev/null)
  p "REPL OADP DataProtectionApplication (c$n)" "$([ "$r" = True ] && echo ok)" \
    "Reconciled=${r:-none}"
  n=$((n+1))
done

# Informational — these only exist once a workload is DR-protected from the ACM UI.
# The DPA sets noDefaultBackupLocation: true, so ramen creates the BackupStorageLocation
# per protected workload from the s3StoreProfiles; zero BSLs before enrollment is correct.
# Likewise cephblockpool.status.mirroringStatus stays empty under mirroring mode
# init-only until the first image is mirrored.
u=$(oc1 get backupstoragelocation -A -o jsonpath='{.items[*].status.phase}')
i "REPL Velero BSLs (spoke)" "${u:-none yet — ramen creates these on workload enrollment}"
d=$(oc2 get drplacementcontrol -A \
    -o jsonpath='{range .items[*]}{.metadata.name}={.status.conditions[?(@.type=="Protected")].status} {end}')
i "REPL DRPCs Protected" "${d:-no DRPC yet — enroll a workload from the ACM UI}"

echo
if [ "$F" = 0 ]; then echo "ALL PASS — DR stack healthy"; else
  echo "$F check(s) FAIL — see the matching DR-FIX-0*.md in the repo root"; fi
exit "$F"
