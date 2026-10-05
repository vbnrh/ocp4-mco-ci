#!/usr/bin/env python3
"""Repoint UX_BACKEND_OAUTH_IMAGE in the odf-operator CSV at a pullable oauth-proxy image.

ODF 5.0.0-32.konflux ships

    UX_BACKEND_OAUTH_IMAGE = quay.io/openshift/origin-oauth-proxy@sha256:3596...

That digest has been garbage-collected upstream, and neither mirror offered by the
cluster's ImageContentSourcePolicy is usable with the CI pull secret, so the
oauth-proxy sidecar sits in ImagePullBackOff and ux-backend-server stays 1/2.
With it down, /onboarding/peer-tokens never serves and MirrorPeer cannot peer.

Permanent fix: ODF 5.0.0-53.konflux or later, which ships a pullable
quay.io/rhceph-dev/openshift-ose-oauth-proxy-rhel9 digest. See DR-FIX-01.

This script is the stopgap for a cluster already running an affected build: it
substitutes the oauth-proxy image from that cluster's own OCP release payload,
which is always pullable because the cluster booted from it.

Usage:
    fix-ux-backend-oauth-image.py <kubeconfig> [oauth-proxy-image]

With no image argument the release payload is queried via `oc adm release info`.
"""
import json
import subprocess
import sys

KUBECONFIG = sys.argv[1]
OVERRIDE_IMAGE = sys.argv[2] if len(sys.argv) > 2 else None
NS = "openshift-storage"
ENV_NAME = "UX_BACKEND_OAUTH_IMAGE"


def oc(*args, stdin=None):
    return subprocess.run(
        ["oc", "--kubeconfig", KUBECONFIG, *args],
        input=stdin, capture_output=True, text=True, check=True,
    ).stdout


def resolve_payload_oauth_proxy():
    release = oc("get", "clusterversion", "version",
                 "-o", "jsonpath={.status.desired.image}").strip()
    print(f"release payload: {release}")
    return oc("adm", "release", "info", release,
              "--image-for=oauth-proxy",
              "-a", "/app/data/pull-secret").strip()


csv_name = next(
    line.split("/", 1)[1]
    for line in oc("get", "csv", "-n", NS, "-o", "name").splitlines()
    if "/odf-operator." in line
)
csv = json.loads(oc("get", "csv", csv_name, "-n", NS, "-o", "json"))

# Locate the env var; its index is not stable across builds, so search for it.
target = None
for d_idx, dep in enumerate(csv["spec"]["install"]["spec"]["deployments"]):
    for c_idx, container in enumerate(dep["spec"]["template"]["spec"]["containers"]):
        for e_idx, env in enumerate(container.get("env", [])):
            if env["name"] == ENV_NAME:
                target = (d_idx, c_idx, e_idx, env.get("value"))
if target is None:
    sys.exit(f"{ENV_NAME} not found in {csv_name} — build may already be fixed")

d_idx, c_idx, e_idx, current = target
new_image = OVERRIDE_IMAGE or resolve_payload_oauth_proxy()
print(f"csv:     {csv_name}")
print(f"current: {current}")
print(f"new:     {new_image}")
if current == new_image:
    print("already correct")
    sys.exit(0)

patch = [{
    "op": "replace",
    "path": f"/spec/install/spec/deployments/{d_idx}/spec/template/spec"
            f"/containers/{c_idx}/env/{e_idx}/value",
    "value": new_image,
}]
oc("patch", "csv", csv_name, "-n", NS, "--type=json", "-p", json.dumps(patch))
print("patched — OLM will roll ux-backend-server; watch with:")
print(f"  oc --kubeconfig {KUBECONFIG} get pods -n {NS} -l app=ux-backend-server -w")
