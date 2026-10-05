#!/usr/bin/env python3
"""Force drClusterOperator.channelName/catalogSource/package in ramen-hub-operator-config.

The ODF Multicluster Orchestrator rewrites this ConfigMap when the MirrorPeer
reaches Ready and resets channelName to a stale hardcoded default (stable-4.16 on
ODF 5.0.0-32.konflux). ramen-hub then renders the ramen-dr-cluster ManifestWork
with a Subscription on a channel that does not exist in the 5.0 catalog, so
odr-cluster-operator never installs on the spokes and every DRCluster is stuck at
Validated=False / DRClusterConfigInProgress.

Because MCO writes this on the MirrorPeer Ready transition, the pipeline's own
earlier patch is clobbered. Run this AFTER MirrorPeer reports Ready. See DR-FIX-03.

Usage:
    fix-ramen-channel.py <hub-kubeconfig> [channel]        # default channel stable-5.0
"""
import json
import subprocess
import sys

import yaml

KUBECONFIG = sys.argv[1]
CHANNEL = sys.argv[2] if len(sys.argv) > 2 else "stable-5.0"
NS, CM, KEY = "openshift-operators", "ramen-hub-operator-config", "ramen_manager_config.yaml"


def oc(*args, stdin=None):
    return subprocess.run(
        ["oc", "--kubeconfig", KUBECONFIG, *args],
        input=stdin, capture_output=True, text=True, check=True,
    ).stdout


cm = json.loads(oc("get", "cm", CM, "-n", NS, "-o", "json"))
cfg = yaml.safe_load(cm["data"][KEY])
dr = cfg.setdefault("drClusterOperator", {})

pkg = json.loads(oc("get", "packagemanifest", "-n", "openshift-marketplace",
                    "odr-cluster-operator", "-o", "json"))
csv = next(c["currentCSV"] for c in pkg["status"]["channels"] if c["name"] == CHANNEL)

want = {
    "namespaceName": "openshift-dr-system",
    "catalogSourceName": pkg["status"]["catalogSource"],
    "catalogSourceNamespaceName": pkg["status"]["catalogSourceNamespace"],
    "channelName": CHANNEL,
    "packageName": "odr-cluster-operator",
    "clusterServiceVersionName": csv,
    "deploymentAutomationEnabled": True,
}
changed = {k: (dr.get(k), v) for k, v in want.items() if dr.get(k) != v}
if not changed:
    print("already correct:", json.dumps(want))
    sys.exit(0)

dr.update(want)
cm["data"][KEY] = yaml.dump(cfg, default_flow_style=False)
oc("apply", "-f", "-", stdin=json.dumps(cm))
for k, (old, new) in changed.items():
    print(f"  {k}: {old} -> {new}")
print("patched")
