"""
Self-healing for the known DR stack failure modes.

Every function here is idempotent, waits on the state it actually depends on,
and reports what it did. They exist so the fixes documented in DR-FIXES.md stop
being a manual step after each run:

    DR-FIX-01  ux-backend-server oauth-proxy ImagePullBackOff
    DR-FIX-02  ux-backend-proxy NetworkPolicy blocks token-exchange-agent
    DR-FIX-03  MCO resets ramen's drClusterOperator block
    DR-FIX-04  DRCluster stuck DRClusterConfigInProgress
    DR-FIX-05  klusterlet CrashLoops on missing NetworkPolicies
    DR-FIX-06  odfmo Phase 2 deadlock (token-exchange-agent never deployed)
    DR-FIX-08  openshift-operators garbage-collected after MirrorPeer Ready

Ordering is load-bearing and is enforced by the callers, not here: see the
"Order of operations" section of DR-FIXES.md.
"""

import base64
import json
import logging
import tempfile
import time

import yaml

from src.utility import constants
from src.utility.cmd import exec_cmd

logger = logging.getLogger(__name__)

KLUSTERLET_NAMESPACE = "open-cluster-management-agent"
KLUSTERLET_ALLOW_POLICIES = ("allow-dns-and-api", "klusterlet", "klusterlet-agent")
OPENSHIFT_DR_SYSTEM = "openshift-dr-system"
TOKEN_EXCHANGE_ADDON = "tokenexchange"


def _oc(cmd, kubeconfig=None, timeout=120):
    """
    Run a read-only `oc` command and return trimmed stdout, or "" on failure.

    exec_cmd uses shlex.split without a shell, so cmd must not contain pipes
    or redirections.

    Args:
        cmd (str): the oc sub-command, without the leading `oc`
        kubeconfig (str): kubeconfig path, or None for the active context
        timeout (int): command timeout in seconds

    Returns:
        str: stdout with surrounding whitespace and jsonpath quoting removed

    """
    prefix = f"oc --kubeconfig {kubeconfig} " if kubeconfig else "oc "
    try:
        result = exec_cmd(prefix + cmd, ignore_error=True, silent=True, timeout=timeout)
    except Exception as ex:
        logger.debug(f"oc command failed: {cmd} ({ex})")
        return ""
    if result.returncode != 0:
        return ""
    return result.stdout.decode().strip().strip("'\"")


def _oc_json(cmd, kubeconfig=None, timeout=120):
    """Run an `oc ... -o json` command and return the parsed object, or None."""
    raw = _oc(cmd, kubeconfig=kubeconfig, timeout=timeout)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        logger.debug(f"Could not parse JSON from: {cmd}")
        return None


def _oc_apply(documents, kubeconfig=None, namespace=None):
    """
    Apply one or more manifests from in-memory dicts.

    Args:
        documents (dict|list): manifest(s) to apply
        kubeconfig (str): kubeconfig path, or None for the active context
        namespace (str): optional -n argument

    """
    if isinstance(documents, dict):
        documents = [documents]
    manifest = tempfile.NamedTemporaryFile(
        mode="w+", prefix="dr_fix_", suffix=".yaml", delete=False
    )
    yaml.safe_dump_all(documents, manifest)
    manifest.flush()
    prefix = f"oc --kubeconfig {kubeconfig} " if kubeconfig else "oc "
    ns_arg = f" -n {namespace}" if namespace else ""
    exec_cmd(f"{prefix}apply -f {manifest.name}{ns_arg}")


def _oc_mutate(cmd, kubeconfig=None, timeout=120):
    """Run a mutating `oc` command, tolerating failure."""
    prefix = f"oc --kubeconfig {kubeconfig} " if kubeconfig else "oc "
    return exec_cmd(prefix + cmd, ignore_error=True, timeout=timeout)


def _condition(resource, condition_type):
    """
    Pull one condition out of a resource.

    Read conditions from parsed JSON rather than with a jsonpath filter:
    exec_cmd runs commands through shlex.split, which strips the quotes out of
    `[?(@.type=="Foo")]` and leaves a filter that silently matches nothing.

    Args:
        resource (dict): a parsed Kubernetes object
        condition_type (str): the condition's `type`

    Returns:
        dict: the condition, or {} if absent

    """
    conditions = (resource or {}).get("status", {}).get("conditions", []) or []
    return next((c for c in conditions if c.get("type") == condition_type), {})


def _condition_status(resource, condition_type):
    """Return a condition's `status` string, or "" if the condition is absent."""
    return _condition(resource, condition_type).get("status", "")


def _wait_for(description, predicate, timeout, interval=15):
    """
    Poll a predicate until it returns truthy.

    Args:
        description (str): what is being waited on, for the log
        predicate (callable): returns truthy when the wait is satisfied
        timeout (int): seconds to wait
        interval (int): seconds between polls

    Returns:
        The predicate's truthy value, or None on timeout.

    """
    deadline = time.time() + timeout
    while True:
        try:
            value = predicate()
        except Exception as ex:
            logger.debug(f"Error while waiting for {description}: {ex}")
            value = None
        if value:
            return value
        if time.time() >= deadline:
            logger.warning(f"Timed out after {timeout}s waiting for {description}")
            return None
        logger.info(f"Waiting for {description}")
        time.sleep(interval)


# ---------------------------------------------------------------------------
# DR-FIX-05 — klusterlet NetworkPolicies
# ---------------------------------------------------------------------------


def _klusterlet_netpol_manifests():
    """The 3 allow policies MCE omits on OCP 5.0 alongside its default-deny-all."""
    return [
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {
                "name": "allow-dns-and-api",
                "namespace": KLUSTERLET_NAMESPACE,
            },
            "spec": {
                "podSelector": {},
                "policyTypes": ["Egress"],
                "egress": [
                    {
                        "ports": [
                            {"port": 5353, "protocol": "UDP"},
                            {"port": 5353, "protocol": "TCP"},
                        ]
                    },
                    {
                        "ports": [
                            {"port": 53, "protocol": "UDP"},
                            {"port": 53, "protocol": "TCP"},
                        ]
                    },
                    {
                        "ports": [
                            {"port": 443, "protocol": "TCP"},
                            {"port": 6443, "protocol": "TCP"},
                        ]
                    },
                ],
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "klusterlet", "namespace": KLUSTERLET_NAMESPACE},
            "spec": {
                "podSelector": {"matchLabels": {"app": "klusterlet"}},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [{"from": [{"podSelector": {}}]}],
                "egress": [
                    {"to": [{"podSelector": {}}]},
                    {"ports": [{"port": 443, "protocol": "TCP"}]},
                ],
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "klusterlet-agent", "namespace": KLUSTERLET_NAMESPACE},
            "spec": {
                "podSelector": {"matchLabels": {"app": "klusterlet-agent"}},
                "policyTypes": ["Ingress", "Egress"],
                "ingress": [{"from": [{"podSelector": {}}]}],
                "egress": [
                    {
                        "ports": [
                            {"port": 443, "protocol": "TCP"},
                            {"port": 9443, "protocol": "TCP"},
                        ]
                    },
                    {"to": [{"podSelector": {}}]},
                ],
            },
        },
    ]


def ensure_klusterlet_netpols(cluster_name, kubeconfig=None, timeout=900):
    """
    DR-FIX-05. Apply the 3 allow NetworkPolicies MCE omits in
    `open-cluster-management-agent` on OCP 5.0.

    MCE creates that namespace with a `default-deny-all` policy and, on OCP 5.0,
    without the companion allow policies. The klusterlet then cannot reach DNS
    or the API server, crashes before writing a log line, and the cluster never
    reports Available — which stalls MCH, then MirrorPeer, then everything.

    Waits for the namespace to exist first; applying before MCE creates it is a
    no-op that leaves the race unfixed.

    Args:
        cluster_name (str): cluster name, for logging only
        kubeconfig (str): kubeconfig path, or None for the active context
        timeout (int): seconds to wait for the namespace to appear

    Returns:
        bool: True if the policies are present when this returns

    """
    namespace_exists = _wait_for(
        f"[{cluster_name}] namespace {KLUSTERLET_NAMESPACE}",
        lambda: _oc(
            f"get ns {KLUSTERLET_NAMESPACE} -o jsonpath={{.metadata.name}}",
            kubeconfig=kubeconfig,
        ),
        timeout=timeout,
        interval=20,
    )
    if not namespace_exists:
        logger.warning(
            f"[{cluster_name}] {KLUSTERLET_NAMESPACE} never appeared; "
            f"skipping klusterlet NetworkPolicies"
        )
        return False

    existing = _oc(
        f"get networkpolicy -n {KLUSTERLET_NAMESPACE} "
        f"-o jsonpath={{.items[*].metadata.name}}",
        kubeconfig=kubeconfig,
    ).split()
    missing = [p for p in KLUSTERLET_ALLOW_POLICIES if p not in existing]
    if not missing:
        logger.info(f"[{cluster_name}] klusterlet NetworkPolicies already present")
        return True

    logger.info(
        f"[{cluster_name}] Applying klusterlet allow NetworkPolicies "
        f"(missing: {', '.join(missing)}) — DR-FIX-05"
    )
    _oc_apply(_klusterlet_netpol_manifests(), kubeconfig=kubeconfig)
    return True


def wait_for_managed_cluster_available(
    cluster_name, kubeconfig=None, timeout=1200, interval=30
):
    """
    Wait for a ManagedCluster to report ManagedClusterConditionAvailable=True.

    Args:
        cluster_name (str): ManagedCluster name
        kubeconfig (str): hub kubeconfig path, or None for the active context
        timeout (int): seconds to wait
        interval (int): seconds between polls

    Returns:
        bool: True if the cluster became Available

    """

    def _is_available():
        data = _oc_json(
            f"get managedcluster {cluster_name} -o json", kubeconfig=kubeconfig
        )
        return (
            _condition_status(data, "ManagedClusterConditionAvailable") == "True"
            if data
            else False
        )

    available = _wait_for(
        f"ManagedCluster {cluster_name} Available=True",
        _is_available,
        timeout=timeout,
        interval=interval,
    )
    if available:
        logger.info(f"ManagedCluster {cluster_name} is Available")
    return bool(available)


def reapply_import_manifest(cluster_name, spoke_kubeconfig, hub_kubeconfig=None):
    """
    Re-apply the klusterlet import manifest onto a spoke that never joined.

    ACM renders the manifest into a `<cluster>-import` Secret on the hub and
    relies on the auto-import controller to push it. When that does not happen
    the spoke has no klusterlet at all and MirrorPeer later fails with
    `client info for <cluster>_ocs-storagecluster not found in ConfigMap`.

    Must be called with the hub as the active context.

    Args:
        cluster_name (str): ManagedCluster name (also the hub-side namespace)
        spoke_kubeconfig (str): kubeconfig path for the spoke

    Returns:
        bool: True if the manifest was applied

    """
    secret = _oc_json(
        f"get secret {cluster_name}-import -n {cluster_name} -o json",
        kubeconfig=hub_kubeconfig,
    )
    # Read the key out of parsed JSON: a jsonpath of `{.data.import\.yaml}`
    # loses its backslash to shlex.split and then addresses a nested field
    # that does not exist.
    encoded = (secret or {}).get("data", {}).get("import.yaml", "")
    if not encoded:
        logger.warning(f"No {cluster_name}-import secret on the hub; cannot re-import")
        return False
    manifest = tempfile.NamedTemporaryFile(
        mode="wb", prefix=f"import_{cluster_name}_", suffix=".yaml", delete=False
    )
    manifest.write(base64.b64decode(encoded))
    manifest.flush()
    logger.info(f"Re-applying klusterlet import manifest onto {cluster_name}")
    exec_cmd(f"oc --kubeconfig {spoke_kubeconfig} apply -f {manifest.name}")
    return True


# ---------------------------------------------------------------------------
# DR-FIX-01 — ux-backend-server oauth-proxy image
# ---------------------------------------------------------------------------


def _ux_backend_container_statuses(kubeconfig=None):
    """
    Returns:
        list: containerStatuses across every ux-backend-server pod

    """
    pods = _oc_json(
        f"get pod -n {constants.OPENSHIFT_STORAGE_NAMESPACE} "
        "-l app=ux-backend-server -o json",
        kubeconfig=kubeconfig,
    )
    statuses = []
    for pod in (pods or {}).get("items", []):
        statuses.extend(pod.get("status", {}).get("containerStatuses", []) or [])
    return statuses


def _ux_backend_oauth_waiting_reason(kubeconfig=None):
    """
    Returns:
        str: why the oauth-proxy sidecar is waiting, or "" if it is not

    """
    for status in _ux_backend_container_statuses(kubeconfig):
        if status.get("name") == "oauth-proxy":
            return status.get("state", {}).get("waiting", {}).get("reason", "")
    return ""


def fix_ux_backend_oauth_image(cluster_name, kubeconfig=None):
    """
    DR-FIX-01. Repoint the odf-operator CSV's UX_BACKEND_OAUTH_IMAGE at the
    oauth-proxy from the cluster's own release payload when the shipped digest
    cannot be pulled.

    Only acts when the sidecar is actually failing to pull, so it is safe to
    call unconditionally on builds where the shipped digest is fine.

    The CSV is patched, not the Deployment: OLM owns the Deployment and reverts
    direct edits.

    Args:
        cluster_name (str): cluster name, for logging only
        kubeconfig (str): kubeconfig path, or None for the active context

    Returns:
        bool: True if a patch was applied

    """
    ns = constants.OPENSHIFT_STORAGE_NAMESPACE
    waiting = _ux_backend_oauth_waiting_reason(kubeconfig)
    if waiting not in ("ImagePullBackOff", "ErrImagePull"):
        return False

    logger.warning(
        f"[{cluster_name}] ux-backend-server oauth-proxy is {waiting} — DR-FIX-01"
    )
    release = _oc(
        "get clusterversion version -o jsonpath={.status.desired.image}",
        kubeconfig=kubeconfig,
    )
    if not release:
        logger.warning(f"[{cluster_name}] could not read the ClusterVersion payload")
        return False
    pull_secret = f"{constants.TOP_DIR}/data/pull-secret"
    image = _oc(
        f"adm release info {release} --image-for=oauth-proxy -a {pull_secret}",
        kubeconfig=kubeconfig,
        timeout=300,
    )
    if not image:
        logger.warning(f"[{cluster_name}] could not resolve oauth-proxy from the payload")
        return False

    csv_data = _oc_json(f"get csv -n {ns} -o json", kubeconfig=kubeconfig) or {}
    for csv in csv_data.get("items", []):
        name = csv["metadata"]["name"]
        if not name.startswith("odf-operator"):
            continue
        deployments = (
            csv.get("spec", {})
            .get("install", {})
            .get("spec", {})
            .get("deployments", [])
        )
        for d_idx, deployment in enumerate(deployments):
            containers = (
                deployment.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
            for c_idx, container in enumerate(containers):
                for e_idx, env in enumerate(container.get("env", [])):
                    # The env var's index moves between builds — find it by name.
                    if env.get("name") != "UX_BACKEND_OAUTH_IMAGE":
                        continue
                    if env.get("value") == image:
                        return False
                    path = (
                        f"/spec/install/spec/deployments/{d_idx}/spec/template"
                        f"/spec/containers/{c_idx}/env/{e_idx}/value"
                    )
                    patch = [{"op": "replace", "path": path, "value": image}]
                    patch_file = tempfile.NamedTemporaryFile(
                        mode="w+", prefix="ux_oauth_patch_", suffix=".json", delete=False
                    )
                    json.dump(patch, patch_file)
                    patch_file.flush()
                    prefix = f"oc --kubeconfig {kubeconfig} " if kubeconfig else "oc "
                    exec_cmd(
                        f"{prefix}patch csv {name} -n {ns} --type=json "
                        f"--patch-file {patch_file.name}"
                    )
                    logger.info(f"[{cluster_name}] UX_BACKEND_OAUTH_IMAGE -> {image}")
                    return True
    logger.warning(f"[{cluster_name}] UX_BACKEND_OAUTH_IMAGE not found in any odf CSV")
    return False


def wait_for_ux_backend_ready(cluster_name, kubeconfig=None, timeout=900):
    """
    Wait for ux-backend-server to go fully Ready, repairing the oauth-proxy
    image (DR-FIX-01) if that is what is holding it back.

    MirrorPeer cannot fetch an onboarding token until this pod serves
    /onboarding/peer-tokens, so peering is blocked behind it.

    Args:
        cluster_name (str): cluster name, for logging only
        kubeconfig (str): kubeconfig path, or None for the active context
        timeout (int): seconds to wait

    Returns:
        bool: True if all containers are ready

    """
    ns = constants.OPENSHIFT_STORAGE_NAMESPACE

    def _all_containers_ready():
        statuses = _ux_backend_container_statuses(kubeconfig)
        return bool(statuses) and all(c.get("ready") for c in statuses)

    deadline = time.time() + timeout
    while True:
        if _all_containers_ready():
            logger.info(f"[{cluster_name}] ux-backend-server is ready")
            return True
        fix_ux_backend_oauth_image(cluster_name, kubeconfig=kubeconfig)
        if time.time() >= deadline:
            logger.warning(
                f"[{cluster_name}] ux-backend-server not ready after {timeout}s"
            )
            return False
        time.sleep(30)


# ---------------------------------------------------------------------------
# DR-FIX-06 — odfmo Phase 2 deadlock
# ---------------------------------------------------------------------------


def recover_odfmo_token_exchange(spoke_names, kubeconfig=None):
    """
    DR-FIX-06. Delete stale `tokenexchange` ManagedClusterAddons so odfmo
    re-runs Phase 1 and writes the addon ManifestWork.

    odfmo creates the MCA and its ManifestWork in Phase 1, then waits for the
    addon in Phase 2. If it crashes mid-Phase-1 the MCAs exist without a
    ManifestWork; on restart it sees them and skips to Phase 2, waiting forever
    for an agent that was never deployed.

    Only acts on that exact state — MCAs present, ManifestWork absent — so it
    will not disturb a run where the agent is merely slow, or one where the
    agent is up but blocked by a NetworkPolicy (that is DR-FIX-02).

    Must be called with the hub as the active context.

    Args:
        spoke_names (list): ManagedCluster names to check

    Returns:
        bool: True if any MCA was deleted

    """
    manifestworks = _oc(
        "get manifestwork -A -o jsonpath={.items[*].metadata.name}",
        kubeconfig=kubeconfig,
    )
    if TOKEN_EXCHANGE_ADDON in manifestworks:
        return False

    stale = [
        name
        for name in spoke_names
        if _oc(
            f"get managedclusteraddon {TOKEN_EXCHANGE_ADDON} -n {name} "
            "-o jsonpath={.metadata.name}",
            kubeconfig=kubeconfig,
        )
    ]
    if not stale:
        return False

    logger.warning(
        f"odfmo is stuck in Phase 2 — {TOKEN_EXCHANGE_ADDON} ManagedClusterAddons "
        f"exist on {', '.join(stale)} with no backing ManifestWork. Deleting them "
        f"to force a Phase 1 re-run — DR-FIX-06"
    )
    for name in stale:
        _oc_mutate(
            f"delete managedclusteraddon {TOKEN_EXCHANGE_ADDON} -n {name} "
            "--ignore-not-found",
            kubeconfig=kubeconfig,
        )
    return True


def wait_for_token_exchange_agents(
    spoke_names, kubeconfig=None, timeout=900, interval=30
):
    """
    Wait for the token-exchange-agent ManifestWork to exist on every spoke,
    recovering from the odfmo Phase 2 deadlock if it does not appear.

    Must be called with the hub as the active context.

    Args:
        spoke_names (list): ManagedCluster names
        timeout (int): seconds to wait
        interval (int): seconds between polls

    Returns:
        bool: True once the ManifestWork exists

    """
    # Give odfmo a normal Phase 1 window before concluding it is deadlocked —
    # on a healthy run the ManifestWork shows up well inside a minute.
    grace = min(180, timeout // 3)
    deadline = time.time() + timeout
    recovered = False
    while True:
        works = _oc(
            "get manifestwork -A -o jsonpath={.items[*].metadata.name}",
            kubeconfig=kubeconfig,
        )
        if TOKEN_EXCHANGE_ADDON in works:
            logger.info("token-exchange addon ManifestWork present on the hub")
            return True
        elapsed = timeout - (deadline - time.time())
        if elapsed >= grace and not recovered:
            recovered = recover_odfmo_token_exchange(
                spoke_names, kubeconfig=kubeconfig
            )
        if time.time() >= deadline:
            logger.warning(
                f"token-exchange addon ManifestWork never appeared after {timeout}s"
            )
            return False
        logger.info("Waiting for the token-exchange addon ManifestWork")
        time.sleep(interval)


# ---------------------------------------------------------------------------
# DR-FIX-03 / DR-FIX-08 — ramen-hub-operator-config
# ---------------------------------------------------------------------------


def _get_ramen_hub_config(kubeconfig=None):
    """
    Read ramen-hub-operator-config from the hub.

    Args:
        kubeconfig (str): hub kubeconfig path, or None for the active context

    Returns:
        tuple: (configmap dict, parsed ramen config dict), or (None, None) if
            the ConfigMap does not exist.

    """
    cm = _oc_json(
        f"get cm {constants.DR_RAMEN_HUB_OPERATOR_CONFIG} "
        f"-n {constants.OPENSHIFT_OPERATORS} -o json",
        kubeconfig=kubeconfig,
    )
    if not cm:
        return None, None
    try:
        ramen_config = (
            yaml.safe_load(cm["data"][constants.DR_RAMEN_CONFIG_MANAGER_KEY]) or {}
        )
    except (KeyError, yaml.YAMLError):
        return cm, None
    return cm, ramen_config


def _patch_ramen_hub_config(ramen_config, kubeconfig=None):
    """
    Write a ramen config back to the hub ConfigMap with a merge patch.

    A merge patch on the single key is used instead of re-applying the whole
    ConfigMap so concurrent writes by odfmo to other keys are preserved.

    Args:
        ramen_config (dict): the full ramen_manager_config.yaml content
        kubeconfig (str): hub kubeconfig path, or None for the active context

    """
    patch = {
        "data": {
            constants.DR_RAMEN_CONFIG_MANAGER_KEY: yaml.safe_dump(
                ramen_config, sort_keys=False
            )
        }
    }
    patch_file = tempfile.NamedTemporaryFile(
        mode="w+", prefix="ramen_cm_patch_", suffix=".json", delete=False
    )
    json.dump(patch, patch_file)
    patch_file.flush()
    _oc_mutate(
        f"patch cm {constants.DR_RAMEN_HUB_OPERATOR_CONFIG} "
        f"-n {constants.OPENSHIFT_OPERATORS} --type=merge "
        f"--patch-file {patch_file.name}",
        kubeconfig=kubeconfig,
    )


def _resolve_dr_cluster_operator_csv(channel, kubeconfig=None):
    """
    Read the current odr-cluster-operator CSV for a channel from the live
    packagemanifest, rather than hardcoding a build number.

    Args:
        channel (str): channel name, e.g. stable-5.0

    Returns:
        str: the currentCSV, or "" if it cannot be resolved

    """
    pkg = _oc_json(
        f"get packagemanifest odr-cluster-operator "
        f"-n {constants.MARKETPLACE_NAMESPACE} -o json",
        kubeconfig=kubeconfig,
    )
    if not pkg:
        return ""
    for entry in pkg.get("status", {}).get("channels", []):
        if entry.get("name") == channel:
            return entry.get("currentCSV", "")
    return ""


def assert_ramen_dr_cluster_operator(channel, kubeconfig=None):
    """
    DR-FIX-03. Make `drClusterOperator` in ramen-hub-operator-config correct,
    and report whether it had drifted.

    This also closes the door on DR-FIX-08. A blank `namespaceName` is what lets
    ramen render the `ramen-dr-cluster` ManifestWork claiming the shared
    `openshift-operators` namespace; when that ManifestWork later moves to
    openshift-dr-system/openshift-dr-ops, OCM's work-agent garbage-collects the
    namespace and takes odfmo, the GitOps operator and this very ConfigMap with
    it. Keeping the field populated is the prevention.

    Must be called with the hub as the active context.

    Args:
        channel (str): expected channel, e.g. stable-5.0

    Returns:
        bool: True if the ConfigMap was patched

    """
    cm, ramen_config = _get_ramen_hub_config(kubeconfig=kubeconfig)
    if cm is None:
        logger.warning(
            f"{constants.DR_RAMEN_HUB_OPERATOR_CONFIG} not found in "
            f"{constants.OPENSHIFT_OPERATORS} — see DR-FIX-08"
        )
        return False
    if ramen_config is None:
        logger.warning(f"Could not parse {constants.DR_RAMEN_CONFIG_MANAGER_KEY}")
        return False

    desired = {
        "namespaceName": OPENSHIFT_DR_SYSTEM,
        "catalogSourceName": constants.OPERATOR_CATALOG_SOURCE_NAME,
        "catalogSourceNamespaceName": constants.MARKETPLACE_NAMESPACE,
        "channelName": channel,
        "packageName": "odr-cluster-operator",
        "deploymentAutomationEnabled": True,
    }
    csv_name = _resolve_dr_cluster_operator_csv(channel, kubeconfig=kubeconfig)
    if csv_name:
        desired["clusterServiceVersionName"] = csv_name

    dr_op = ramen_config.setdefault("drClusterOperator", {}) or {}
    ramen_config["drClusterOperator"] = dr_op
    drifted = {k: v for k, v in desired.items() if dr_op.get(k) != v}
    if not drifted:
        return False

    changes = ", ".join(
        f"{key}: {dr_op.get(key)!r} -> {value!r}" for key, value in drifted.items()
    )
    logger.warning(f"drClusterOperator drifted, correcting {changes} — DR-FIX-03")
    dr_op.update(desired)
    _patch_ramen_hub_config(ramen_config, kubeconfig=kubeconfig)
    return True


def guard_ramen_hub_config(
    channel, kubeconfig=None, duration=900, interval=30, stop_event=None
):
    """
    Hold `drClusterOperator` correct for a window after MirrorPeer goes Ready.

    odfmo rewrites this ConfigMap on the MirrorPeer Ready transition, which is
    why patching it earlier in the run does not survive. One re-patch is not
    enough either — odfmo can write again — so re-assert on a short interval
    until the window closes.

    Args:
        channel (str): expected channel, e.g. stable-5.0
        kubeconfig (str): hub kubeconfig path, or None for the active context
        duration (int): seconds to keep guarding
        interval (int): seconds between checks
        stop_event (threading.Event): set this to end the guard early. Anything
            else that rewrites ramen_manager_config.yaml — the S3 CA step, for
            one — must stop the guard first, since both do a read-modify-write
            of the same key and would otherwise drop each other's change.

    Returns:
        int: how many times the config had to be corrected

    """
    logger.info(f"Guarding drClusterOperator={channel} for {duration}s — DR-FIX-03")
    corrections = 0
    deadline = time.time() + duration
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            if assert_ramen_dr_cluster_operator(channel, kubeconfig=kubeconfig):
                corrections += 1
        except Exception as ex:
            logger.warning(f"Could not assert the ramen hub config: {ex}")
        if stop_event is not None:
            if stop_event.wait(interval):
                break
        else:
            time.sleep(interval)
    logger.info(
        f"Guard window closed after {corrections} correction(s) to drClusterOperator"
    )
    return corrections


def check_shared_namespace_claim(
    local_cluster_name=constants.ACM_LOCAL_CLUSTER, kubeconfig=None
):
    """
    DR-FIX-08 early warning. Report whether the `ramen-dr-cluster` ManifestWork
    for the hub's own ManagedCluster claims `openshift-operators`.

    The hub is registered as its own managed cluster, so that ManifestWork
    applies directly onto the hub. If it owns the shared namespace, the next
    time ramen regenerates it against openshift-dr-system/openshift-dr-ops the
    work-agent will garbage-collect openshift-operators and everything in it.

    Must be called with the hub as the active context.

    Args:
        local_cluster_name (str): the hub's own ManagedCluster name

    Returns:
        bool: True if the dangerous claim is present

    """
    work = _oc_json(
        f"get manifestwork ramen-dr-cluster -n {local_cluster_name} -o json",
        kubeconfig=kubeconfig,
    )
    if not work:
        return False
    manifests = work.get("spec", {}).get("workload", {}).get("manifests", [])
    claimed = [
        m.get("metadata", {}).get("name")
        for m in manifests
        if m.get("kind") == "Namespace"
    ]
    if constants.OPENSHIFT_OPERATORS in claimed:
        logger.error(
            f"ramen-dr-cluster ManifestWork on {local_cluster_name} claims "
            f"Namespace/{constants.OPENSHIFT_OPERATORS}. When it next moves to "
            f"{OPENSHIFT_DR_SYSTEM} the work-agent will delete that namespace and "
            f"everything in it — see DR-FIX-08. drClusterOperator.namespaceName "
            f"must be set before ramen renders this ManifestWork."
        )
        return True
    logger.info(f"ramen-dr-cluster ManifestWork claims namespaces: {claimed or 'none'}")
    return False


# ---------------------------------------------------------------------------
# DR-FIX-04 — DRCluster stuck DRClusterConfigInProgress
# ---------------------------------------------------------------------------


def _drcluster_validation(kubeconfig=None):
    """
    Returns:
        dict: DRCluster name -> (Validated status, reason)

    """
    data = _oc_json("get drcluster -o json", kubeconfig=kubeconfig) or {}
    states = {}
    for item in data.get("items", []):
        condition = _condition(item, "Validated")
        states[item["metadata"]["name"]] = (
            condition.get("status", "Unknown"),
            condition.get("reason", ""),
        )
    return states


def wait_for_drclusters_validated(kubeconfig=None, timeout=1800, interval=30):
    """
    DR-FIX-04. Wait for every DRCluster to reach Validated=True, nudging ramen
    when it is stuck on a precondition that is already satisfied.

    ramen's first `ensureDRClusterConfig()` pass is expected to fail: it creates
    the drcconfig-mw ManifestWork and immediately checks whether it is applied.
    It then relies on a later event to requeue — but its watch predicate drops
    the ManifestWork event, and there is no periodic resync on that path, so the
    DRCluster can sit at False forever while its precondition is met. Any write
    triggers the reconcile that resolves it.

    The nudge only fires once drcconfig-mw is genuinely Applied=True. Nudging
    before that just re-reports the same accurate error and masks a real
    DR-FIX-03 failure.

    Must be called with the hub as the active context.

    Args:
        timeout (int): seconds to wait
        interval (int): seconds between polls

    Returns:
        bool: True if all DRClusters validated

    """
    deadline = time.time() + timeout
    while True:
        states = _drcluster_validation(kubeconfig=kubeconfig)
        if states and all(status == "True" for status, _ in states.values()):
            logger.info(f"All DRClusters Validated=True: {sorted(states)}")
            return True

        stuck = [
            name
            for name, (status, reason) in states.items()
            if status != "True" and reason == "DRClusterConfigInProgress"
        ]
        for name in stuck:
            applied = _condition_status(
                _oc_json(
                    f"get manifestwork drcconfig-mw -n {name} -o json",
                    kubeconfig=kubeconfig,
                ),
                "Applied",
            )
            if applied != "True":
                logger.info(
                    f"DRCluster {name} is waiting on drcconfig-mw (Applied={applied or 'none'})"
                )
                continue
            logger.warning(
                f"DRCluster {name} reports DRClusterConfigInProgress while "
                f"drcconfig-mw is Applied=True — nudging ramen (DR-FIX-04)"
            )
            _oc_mutate(
                f"annotate drcluster {name} ramen-nudge={int(time.time())} --overwrite",
                kubeconfig=kubeconfig,
            )

        if time.time() >= deadline:
            logger.error(f"DRClusters did not validate within {timeout}s: {states}")
            return False
        time.sleep(interval)


# ---------------------------------------------------------------------------
# S3 store profile CA certificates
# ---------------------------------------------------------------------------


def get_ingress_ca_bundle(kubeconfig):
    """
    Read a cluster's ingress CA bundle, base64-encoded for caCertificates.

    ramen expects base64-encoded PEM here. Raw PEM produces
    `illegal base64 data at input byte 0`, which knocks MirrorPeer back to
    Configuring and DRClusters to ConfigMapGetFailed.

    Args:
        kubeconfig (str): kubeconfig path for the cluster

    Returns:
        str: base64-encoded PEM, or "" if unavailable

    """
    cm = _oc_json(
        "get cm default-ingress-cert -n openshift-config-managed -o json",
        kubeconfig=kubeconfig,
    )
    pem = (cm or {}).get("data", {}).get("ca-bundle.crt", "")
    if not pem:
        return ""
    return base64.b64encode(pem.encode()).decode("ascii")


def ensure_s3_profile_cacerts(cluster_cas, kubeconfig=None, timeout=900, interval=30):
    """
    Give every s3StoreProfile in ramen-hub-operator-config the CA bundle of the
    cluster its endpoint points at.

    The profiles only exist once MirrorPeer has exchanged secrets, so this waits
    for them rather than assuming they are there. It is also re-runnable: odfmo
    regenerates the profiles without caCertificates after any reinstall, which
    is exactly the state a DR-FIX-08 recovery leaves behind.

    Must be called with the hub as the active context.

    Args:
        cluster_cas (dict): cluster name -> base64-encoded CA bundle
        timeout (int): seconds to wait for s3StoreProfiles to appear
        interval (int): seconds between polls

    Returns:
        bool: True if every profile carries a CA

    """
    deadline = time.time() + timeout
    while True:
        _, ramen_config = _get_ramen_hub_config(kubeconfig=kubeconfig)
        profiles = (ramen_config or {}).get("s3StoreProfiles") or []
        if profiles:
            break
        if time.time() >= deadline:
            logger.error(
                f"s3StoreProfiles never appeared in "
                f"{constants.DR_RAMEN_HUB_OPERATOR_CONFIG} within {timeout}s"
            )
            return False
        logger.info("Waiting for s3StoreProfiles in the ramen hub config")
        time.sleep(interval)

    changed = False
    unmatched = []
    for profile in profiles:
        endpoint = profile.get("s3CompatibleEndpoint", "")
        ca = next(
            (ca for name, ca in cluster_cas.items() if name and name in endpoint), ""
        )
        if not ca:
            unmatched.append(endpoint)
            continue
        if profile.get("caCertificates") != ca:
            profile["caCertificates"] = ca
            changed = True

    if unmatched:
        logger.warning(
            f"No CA matched these s3StoreProfile endpoints: {unmatched}. "
            f"Known clusters: {sorted(cluster_cas)}"
        )
    if changed:
        logger.info(f"Setting caCertificates on {len(profiles)} s3StoreProfile(s)")
        _patch_ramen_hub_config(ramen_config, kubeconfig=kubeconfig)
    else:
        logger.info("All s3StoreProfiles already carry their CA")
    return not unmatched
