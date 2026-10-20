import logging
import tempfile
import threading
import yaml
import time

from src.framework import config
from src.deployment.oadp import OADPDeployment
from src.deployment import dr_fixes
from src.utility import constants
from src.utility import templating
from src.utility.utils import (
    get_kube_config_path,
    get_non_acm_cluster_config,
    get_primary_cluster_config,
    exec_cmd,
)
from src.utility.version import (
    get_semantic_ocs_version_from_config,
    VERSION_4_19,
)
from src.ocs import ocp
from src.utility.exceptions import ResourceWrongStatusException, TimeoutExpiredError
from src.utility.timeout import TimeoutSampler

logger = logging.getLogger(__name__)


class DiscoveredDR(OADPDeployment):
    def __init__(self):
        super().__init__()
        self._hub_kubeconfig = None
        self._ramen_guard = None
        self._ramen_guard_stop = threading.Event()

    @property
    def hub_kubeconfig(self):
        """
        Path to the hub kubeconfig.

        Resolved once and passed explicitly to every hub-scoped call, because
        the deployment switches the global KUBECONFIG as it moves between
        clusters and the ramen guard runs across those switches.
        """
        if self._hub_kubeconfig is None:
            acm_cluster = config.clusters[config.get_acm_index()]
            self._hub_kubeconfig = get_kube_config_path(
                acm_cluster.ENV_DATA["cluster_path"]
            )
        return self._hub_kubeconfig

    @property
    def dr_cluster_operator_channel(self):
        """The odr-cluster-operator channel, read from the hub's own config."""
        acm_cluster = config.clusters[config.get_acm_index()]
        return f"stable-{acm_cluster.ENV_DATA.get('ocs_version', '5.0')}"

    def deploy(self):
        """
        Bring up the DR control plane, in dependency order.

        Each step waits on the state the next one needs, and repairs the known
        failure modes in the only window where the repair sticks. See the
        "Order of operations" section of DR-FIXES.md — applying these out of
        order mostly produces confusing symptoms.
        """
        self.do_deploy_oadp()
        self._require_submariner_connected()
        self._require_ux_backend_ready()
        self._configure_mirror_peer()
        # odfmo rewrites drClusterOperator on the MirrorPeer Ready transition,
        # so this is the first moment the correct value survives — and the last
        # moment before ramen renders the ManifestWork that can claim
        # openshift-operators if namespaceName is still blank (DR-FIX-08).
        self._reassert_ramen_dr_cluster_operator()
        try:
            self._deploy_dr_policy()
        finally:
            # s3StoreProfiles exist once MirrorPeer is ready; CA must be set
            # regardless of DRPolicy outcome
            self._add_cacert_ramen_configmap()

    def _reassert_ramen_dr_cluster_operator(self, guard_seconds=2700):
        """
        DR-FIX-03/DR-FIX-08. Re-apply drClusterOperator once MirrorPeer is
        Ready, then keep it correct for the rest of the DR phase.

        One re-patch is not enough: odfmo writes this ConfigMap repeatedly
        around the MirrorPeer Ready transition, and on oct-19-26 it was still
        blanking the block half an hour later. The guard therefore runs in the
        background rather than blocking the pipeline for the whole window.
        """
        channel = self.dr_cluster_operator_channel
        try:
            dr_fixes.assert_ramen_dr_cluster_operator(
                channel, kubeconfig=self.hub_kubeconfig
            )
        except Exception as ex:
            logger.error(f"Could not re-assert the ramen hub config: {ex}", exc_info=True)

        def _guard():
            try:
                dr_fixes.guard_ramen_hub_config(
                    channel,
                    kubeconfig=self.hub_kubeconfig,
                    duration=guard_seconds,
                    stop_event=self._ramen_guard_stop,
                )
            except Exception:
                logger.error("Ramen hub config guard failed", exc_info=True)

        self._ramen_guard = threading.Thread(
            target=_guard, name="ramen-hub-config-guard", daemon=True
        )
        self._ramen_guard.start()

    def _stop_ramen_guard(self, timeout=60):
        """End the background drClusterOperator guard and wait for it to exit."""
        if not self._ramen_guard:
            return
        self._ramen_guard_stop.set()
        self._ramen_guard.join(timeout=timeout)
        if self._ramen_guard.is_alive():
            logger.warning("Ramen hub config guard did not stop within %ss", timeout)
        self._ramen_guard = None

    def _require_ux_backend_ready(self, timeout=900):
        """
        Peering needs an onboarding token, which ux-backend-server serves behind
        its oauth-proxy sidecar. Wait for the pod on every cluster and repair a
        dead sidecar image (DR-FIX-01) rather than letting MirrorPeer fail later
        with a misleading "secret not found" message.
        """
        for cluster in get_non_acm_cluster_config(include_acm=True):
            name = cluster.ENV_DATA["cluster_name"]
            kubeconfig = get_kube_config_path(cluster.ENV_DATA["cluster_path"])
            dr_fixes.wait_for_ux_backend_ready(
                name, kubeconfig=kubeconfig, timeout=timeout
            )

    def _require_submariner_connected(self, timeout=900):
        """Peering and replication need the tunnel; don't start them without it."""
        for cluster in get_non_acm_cluster_config(include_acm=True):
            name = cluster.ENV_DATA["cluster_name"]
            _ocp = ocp.OCP(cluster_kubeconfig=f"{cluster.ENV_DATA['cluster_path']}/auth/kubeconfig")
            deadline = time.time() + timeout
            while True:
                try:
                    out = _ocp.exec_oc_cmd(
                        "get gateways.submariner.io -n submariner-operator "
                        "-o jsonpath='{.items[*].status.connections[*].status}'",
                        out_yaml_format=False,
                    )
                    raw = getattr(out, "stdout", out)
                    if isinstance(raw, bytes):
                        raw = raw.decode()
                    states = str(raw).strip("'\" \n").split()
                except Exception:
                    states = []
                if states and all(s == "connected" for s in states):
                    logger.info(f"[{name}] Submariner connected")
                    break
                if time.time() > deadline:
                    raise RuntimeError(f"[{name}] Submariner not connected after {timeout}s (states={states}); skipping DR setup")
                time.sleep(30)

    def _expose_provider_endpoints(self):
        """
        Create Routes for ocs-provider-server on each cluster and annotate
        the StorageCluster so the MCO uses the routable endpoint for peering.
        With non-overlapping CIDRs, Submariner routes service traffic directly
        through the tunnel — only the provider gRPC endpoint needs a Route
        because the MCO reads storageProviderPublicEndpoint from the annotation.
        The router-allow NetworkPolicy is required: ODF's default policy on
        ocs-provider-server drops ingress from openshift-ingress, so the Route
        would resolve but the gRPC connection would be refused at the pod.
        """
        for cluster in get_non_acm_cluster_config(include_acm=True):
            cluster_name = cluster.ENV_DATA["cluster_name"]
            kubeconfig = f"{cluster.ENV_DATA['cluster_path']}/auth/kubeconfig"
            _ocp = ocp.OCP(cluster_kubeconfig=kubeconfig)
            ns = "openshift-storage"

            # Allow the ingress router to reach the provider server on 50051
            netpol = {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {
                    "name": "ocs-provider-server-router-allow",
                    "namespace": ns,
                },
                "spec": {
                    "podSelector": {
                        "matchLabels": {"app": "ocsProviderApiServer"}
                    },
                    "policyTypes": ["Ingress"],
                    "ingress": [
                        {
                            "from": [
                                {
                                    "namespaceSelector": {
                                        "matchLabels": {
                                            "kubernetes.io/metadata.name": "openshift-ingress"
                                        }
                                    }
                                }
                            ],
                            "ports": [{"port": 50051, "protocol": "TCP"}],
                        }
                    ],
                },
            }
            with tempfile.NamedTemporaryFile(
                mode="w", prefix="provider-netpol-", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(netpol, f)
                netpol_path = f.name
            logger.info(
                f"[{cluster_name}] Applying ocs-provider-server-router-allow NetworkPolicy"
            )
            _ocp.exec_oc_cmd(f"apply -f {netpol_path} -n {ns}")

            try:
                _ocp.exec_oc_cmd(f"get route ocs-provider-server -n {ns}")
                logger.info(f"[{cluster_name}] Route ocs-provider-server already exists")
            except Exception:
                logger.info(f"[{cluster_name}] Creating Route for ocs-provider-server")
                _ocp.exec_oc_cmd(
                    f"create route passthrough ocs-provider-server "
                    f"--service=ocs-provider-server --port=50051 -n {ns}"
                )

            route_host = _ocp.exec_oc_cmd(
                f"get route ocs-provider-server -n {ns} "
                f"-o jsonpath='{{.spec.host}}'"
            )
            if isinstance(route_host, bytes):
                route_host = route_host.decode().strip("'")
            else:
                route_host = str(route_host).strip("'")

            endpoint = f"{route_host}:443"
            logger.info(f"[{cluster_name}] Annotating StorageCluster with endpoint {endpoint}")
            _ocp.exec_oc_cmd(
                f"annotate storagecluster ocs-storagecluster "
                f"ocs.openshift.io/api-server-exported-address={endpoint} "
                f"--overwrite -n {ns}"
            )
            # odf-operator owns the ux-backend-proxy NetworkPolicy and rewrites its
            # spec on every reconcile, so an in-place patch does not survive. Ship a
            # second policy instead: NetworkPolicies are additive.
            token_netpol = {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {
                    "name": "ux-backend-proxy-token-exchange-allow",
                    "namespace": ns,
                },
                "spec": {
                    "podSelector": {"matchLabels": {"app": "ux-backend-server"}},
                    "policyTypes": ["Ingress"],
                    "ingress": [
                        {
                            "from": [
                                {
                                    "podSelector": {
                                        "matchLabels": {"app": "token-exchange-agent"}
                                    }
                                }
                            ],
                            "ports": [{"port": 8888, "protocol": "TCP"}],
                        }
                    ],
                },
            }
            with tempfile.NamedTemporaryFile(
                mode="w", prefix="token-exchange-netpol-", suffix=".yaml", delete=False
            ) as f:
                yaml.safe_dump(token_netpol, f)
                token_netpol_path = f.name
            logger.info(
                f"[{cluster_name}] Applying ux-backend-proxy-token-exchange-allow NetworkPolicy"
            )
            _ocp.exec_oc_cmd(f"apply -f {token_netpol_path} -n {ns}")

    def _configure_mirror_peer(self):
        self._expose_provider_endpoints()
        config.switch_acm_ctx()
        # Create mirror peer
        odf_running_version = get_semantic_ocs_version_from_config()
        mirror_peer = constants.MIRROR_PEER_RDR_NEW
        if odf_running_version < VERSION_4_19:
            mirror_peer = constants.MIRROR_PEER_RDR_OLD
        mirror_peer_data = templating.load_yaml(mirror_peer)
        mirror_peer_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix="mirror_peer", delete=False
        )
        # Update all the participating clusters in mirror_peer_yaml
        non_acm_clusters = get_non_acm_cluster_config(include_acm=True)
        primary = get_primary_cluster_config()
        non_acm_clusters.remove(primary)
        for cluster in non_acm_clusters:
            logger.info(f"{cluster.ENV_DATA['cluster_name']}")
        index = -1
        # First entry should be the primary cluster
        # in the mirror peer
        for cluster_entry in mirror_peer_data["spec"]["items"]:
            if index == -1:
                cluster_entry["clusterName"] = (
                    "local-cluster"
                    if primary.MULTICLUSTER["acm_cluster"]
                    else primary.ENV_DATA["cluster_name"]
                )
            else:
                cluster_entry["clusterName"] = non_acm_clusters[index].ENV_DATA[
                    "cluster_name"
                ]
            index += 1
        templating.dump_data_to_temp_yaml(mirror_peer_data, mirror_peer_yaml.name)
        exec_cmd(f"oc apply -f {mirror_peer_yaml.name}")
        peer_cluster_names = [
            entry["clusterName"] for entry in mirror_peer_data["spec"]["items"]
        ]
        self._validate_mirror_peer(
            mirror_peer_data["metadata"]["name"], peer_cluster_names
        )
        config.switch_default_cluster_ctx()

    def _validate_mirror_peer(self, resource_name, peer_cluster_names=None):
        """
        Validate mirror peer,
        Begins with CTX: ACM

        Waits for phase 'ExchangedSecret' (< 4.22) or 'Ready' (4.22+).

        Args:
            resource_name (str): MirrorPeer name
            peer_cluster_names (list): ManagedCluster names in the peering, used
                to recover odfmo if it deadlocks before deploying the agents

        Raises:
            ResourceWrongStatusException: If pod is not in expected state

        """
        # Peering cannot progress until the token-exchange agents are actually
        # deployed. odfmo can deadlock in Phase 2 waiting for an addon whose
        # ManifestWork it never wrote (DR-FIX-06), which looks from here like a
        # MirrorPeer that is simply slow.
        if peer_cluster_names:
            dr_fixes.wait_for_token_exchange_agents(
                peer_cluster_names, kubeconfig=self.hub_kubeconfig, timeout=900
            )

        mirror_peer = ocp.OCP(
            kind="MirrorPeer",
            resource_name=resource_name,
        )
        mirror_peer._has_phase = True
        mirror_peer.get()

        def _check_mirror_peer_ready():
            mirror_peer.reload_data()
            phase = mirror_peer.data.get("status", {}).get("phase", "")
            return phase in ("ExchangedSecret", "Ready")

        sampler = TimeoutSampler(900, 15, func=_check_mirror_peer_ready)
        if not sampler.wait_for_func_status(True):
            raise ResourceWrongStatusException(
                f"MirrorPeer {resource_name} did not reach expected phase "
                f"(ExchangedSecret or Ready) within 900s"
            )
        phase = mirror_peer.data.get("status", {}).get("phase", "")
        logger.info(f"Mirror peer is in expected phase '{phase}'")

    def _deploy_dr_policy(self):
        """
        Deploy dr policy with MDR perspective, only on active ACM
        """
        config.switch_acm_ctx()
        # Create DR policy on ACM hub cluster
        dr_policy_hub_data = templating.load_yaml(constants.DR_POLICY_ACM_HUB)

        primary = get_primary_cluster_config()

        # Update DR cluster name and s3profile name
        dr_policy_hub_data["spec"]["drClusters"][0] = (
            "local-cluster"
            if primary.MULTICLUSTER["acm_cluster"]
            else primary.ENV_DATA["cluster_name"]
        )
        # Fill in for the rest of the non-acm clusters
        # index 0 is filled by primary
        index = 1
        for cluster in get_non_acm_cluster_config(include_acm=True):
            if cluster.ENV_DATA["cluster_name"] == primary.ENV_DATA["cluster_name"]:
                continue
            dr_policy_hub_data["spec"]["drClusters"][index] = cluster.ENV_DATA[
                "cluster_name"
            ]

        dr_policy_hub_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix="dr_policy_hub_", delete=False
        )
        templating.dump_data_to_temp_yaml(dr_policy_hub_data, dr_policy_hub_yaml.name)
        self.dr_policy_name = dr_policy_hub_data["metadata"]["name"]
        exec_cmd(f"oc apply -f {dr_policy_hub_yaml.name}")

        # A DRPolicy can only validate once both of its DRClusters have. That
        # takes as long as OLM needs to install odr-cluster-operator on each
        # spoke and ramen needs to apply drcconfig-mw — minutes, not the 180s
        # this used to allow — and ramen can miss the event that would finish
        # it off (DR-FIX-04).
        dr_fixes.wait_for_drclusters_validated(
            kubeconfig=self.hub_kubeconfig, timeout=1800
        )
        dr_fixes.check_shared_namespace_claim(kubeconfig=self.hub_kubeconfig)

        # Check the status of DRPolicy and wait for 'Reason' field to be set to 'Succeeded'
        dr_policy_resource = ocp.OCP(
            kind="DRPolicy",
            resource_name=self.dr_policy_name,
        )
        dr_policy_resource.get()
        sample = TimeoutSampler(
            timeout=600,
            sleep=15,
            func=self._get_status,
            resource_data=dr_policy_resource,
        )
        if not sample.wait_for_func_status(True):
            raise TimeoutExpiredError("DR Policy failed to reach Succeeded state")
        config.switch_default_cluster_ctx()

    def _get_status(self, resource_data):
        resource_data.reload_data()
        conditions = resource_data.data.get("status", {}).get("conditions") or []
        validated = next(
            (c for c in conditions if c.get("type") == "Validated"), None
        )
        condition = validated or (conditions[0] if conditions else {})
        return condition.get("reason") == "Succeeded"

    def _add_cacert_ramen_configmap(self, timeout=900):
        """
        Give every s3StoreProfile the CA of the cluster hosting its bucket.

        Each profile points at a different cluster's S3 route, so they need
        different CAs — applying the hub's bundle to both left the spoke profile
        unverifiable. The source is `default-ingress-cert` in
        `openshift-config-managed`, which is the CA that actually signs those
        routes; `user-ca-bundle` in `openshift-config` is a different (and on
        these clusters often absent) trust store.
        """
        # The guard and this step both rewrite ramen_manager_config.yaml, so
        # retire the guard before touching it — by now drClusterOperator has
        # been held correct through the window that matters.
        self._stop_ramen_guard()
        cluster_cas = {}
        for cluster in get_non_acm_cluster_config(include_acm=True):
            name = cluster.ENV_DATA["cluster_name"]
            kubeconfig = get_kube_config_path(cluster.ENV_DATA["cluster_path"])
            ca = dr_fixes.get_ingress_ca_bundle(kubeconfig)
            if ca:
                cluster_cas[name] = ca
            else:
                logger.warning(f"[{name}] no default-ingress-cert CA bundle found")
        config.switch_acm_ctx()
        try:
            dr_fixes.ensure_s3_profile_cacerts(
                cluster_cas, kubeconfig=self.hub_kubeconfig, timeout=timeout
            )
        finally:
            config.switch_default_cluster_ctx()
