import logging
import tempfile
import base64
import yaml
import time

from src.framework import config
from src.deployment.oadp import OADPDeployment
from src.utility import constants
from src.utility import templating
from src.utility.utils import (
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

    def deploy(self):
        self.do_deploy_oadp()
        self._require_submariner_connected()
        self._configure_mirror_peer()
        try:
            self._deploy_dr_policy()
        finally:
            # s3StoreProfiles exist once MirrorPeer is ready; CA must be set regardless of DRPolicy outcome
            self._add_cacert_ramen_configmap()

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
        self._validate_mirror_peer(mirror_peer_data["metadata"]["name"])
        config.switch_default_cluster_ctx()

    def _validate_mirror_peer(self, resource_name):
        """
        Validate mirror peer,
        Begins with CTX: ACM

        Waits for phase 'ExchangedSecret' (< 4.22) or 'Ready' (4.22+).

        Raises:
            ResourceWrongStatusException: If pod is not in expected state

        """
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

        sampler = TimeoutSampler(600, 5, func=_check_mirror_peer_ready)
        if not sampler.wait_for_func_status(True):
            raise ResourceWrongStatusException(
                f"MirrorPeer {resource_name} did not reach expected phase "
                f"(ExchangedSecret or Ready) within 600s"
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
        # Check the status of DRPolicy and wait for 'Reason' field to be set to 'Succeeded'
        dr_policy_resource = ocp.OCP(
            kind="DRPolicy",
            resource_name=self.dr_policy_name,
        )
        dr_policy_resource.get()
        sample = TimeoutSampler(
            timeout=180,
            sleep=3,
            func=self._get_status,
            resource_data=dr_policy_resource,
        )
        if not sample.wait_for_func_status(True):
            raise TimeoutExpiredError("DR Policy failed to reach Succeeded state")
        config.switch_default_cluster_ctx()

    def _get_status(self, resource_data):
        resource_data.reload_data()
        reason = resource_data.data.get("status").get("conditions")[0].get("reason")
        if reason == "Succeeded":
            return True
        return False

    def _get_root_ca_cert(self):
        """
        Get root CA certificate
        """
        root_ca_cert = exec_cmd(
            "oc get cm user-ca-bundle -n openshift-config -o jsonpath=\"{['data']['ca-bundle\.crt']}\""
        )
        logger.info("Encoding Ca Cert")
        return base64.b64encode(root_ca_cert.stdout).decode("ascii")

    def _add_cacert_ramen_configmap(self, timeout=600):
        """Add CA cert to every s3StoreProfile in the Ramen hub ConfigMap."""
        config.switch_acm_ctx()
        ca_cert_data_encode = self._get_root_ca_cert()
        deadline = time.time() + timeout
        while True:
            cm = self._get_ramen_resource()
            ramen_config = yaml.safe_load(cm.data["data"][constants.DR_RAMEN_CONFIG_MANAGER_KEY]) or {}
            profiles = ramen_config.get("s3StoreProfiles") or []
            if profiles:
                break
            if time.time() > deadline:
                raise RuntimeError("s3StoreProfiles never appeared in ramen-hub-operator-config")
            logger.info("Waiting for s3StoreProfiles in ramen-hub-operator-config")
            time.sleep(30)
        for s3profile in profiles:
            s3profile["caCertificates"] = ca_cert_data_encode
        logger.info(f"Adding Encoded Ca Cert to {len(profiles)} S3 profile(s)")
        cm_obj = cm.get()
        cm_obj["data"][constants.DR_RAMEN_CONFIG_MANAGER_KEY] = yaml.safe_dump(ramen_config, sort_keys=False)
        self._update_config_map_commit(dict(cm_obj))
        config.switch_default_cluster_ctx()

    def _get_ramen_resource(self):
        dr_ramen_hub_configmap_data = ocp.OCP(
            kind="ConfigMap",
            resource_name=constants.DR_RAMEN_HUB_OPERATOR_CONFIG,
            namespace=constants.OPENSHIFT_OPERATORS,
        )
        dr_ramen_hub_configmap_data.get()
        return dr_ramen_hub_configmap_data

    def _update_config_map_commit(self, config_map_data, prefix=None):
        """
        merge the config and update the resource

        Args:
            config_map_data (dict): base dictionary which will be later converted to yaml content
            prefix (str): Used to identify temp yaml

        """
        logger.debug(
            "Converting Ramen section (which is string) to dict and updating "
            "config_map_data with the same dict"
        )
        ramen_section = {
            f"{constants.DR_RAMEN_CONFIG_MANAGER_KEY}": yaml.safe_load(
                config_map_data["data"].pop(f"{constants.DR_RAMEN_CONFIG_MANAGER_KEY}")
            )
        }
        logger.debug("Merge back the ramen_section with config_map_data")
        config_map_data["data"].update(ramen_section)
        for key in ["annotations", "creationTimestamp", "resourceVersion", "uid"]:
            if config_map_data["metadata"].get(key):
                config_map_data["metadata"].pop(key)

        dr_ramen_configmap_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix=prefix, delete=False
        )
        yaml_serialized = yaml.dump(config_map_data)
        logger.debug(
            "Update yaml stream with a '|' for literal interpretation"
            " which comes exactly right after the key 'ramen_manager_config.yaml'"
        )
        yaml_serialized = yaml_serialized.replace(
            f"{constants.DR_RAMEN_CONFIG_MANAGER_KEY}:",
            f"{constants.DR_RAMEN_CONFIG_MANAGER_KEY}: |",
        )
        logger.info(f"after serialize {yaml_serialized}")
        dr_ramen_configmap_yaml.write(yaml_serialized)
        dr_ramen_configmap_yaml.flush()
        exec_cmd(f"oc apply -f {dr_ramen_configmap_yaml.name}")
