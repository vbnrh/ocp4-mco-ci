import logging
import tempfile
import yaml

from src.framework import config
from src.utility import constants
from src.utility.cmd import exec_cmd
from src.deployment.operator_deployment import OperatorDeployment
from src.utility.utils import get_non_acm_cluster_config, get_ocp_version
from src.ocs.resources.catalog_source import (
    CatalogSource,
    get_package_catalog_sources,
    resolve_catalog_source,
)


logger = logging.getLogger(__name__)

OADP_DEFAULT_CATALOG_IMAGE = "quay.io/redhat-user-workloads/ocp-art-tenant/art-fbc:oadp-1.6__v5.0__oadp-rhel9-operator"
OADP_CATALOG_NAME = "oadp-catalog"


class OADPDeployment(OperatorDeployment):
    def __init__(self):
        super().__init__(constants.OADP_NAMESPACE, constants.OADP_OPERATOR_NAME)

    def _get_oadp_catalog_image(self):
        return (
            config.MULTICLUSTER.get("oadp_catalog_image")
            or OADP_DEFAULT_CATALOG_IMAGE
        )

    def _ensure_oadp_catalog_source(self):
        """
        Resolve which CatalogSource serves OADP and create a dedicated one
        if needed. Returns the catalog source name to use in the subscription.

        Preference order matters. Any catalog already serving
        redhat-oadp-operator wins — on OCS 5.0+ that is the ODF registry the
        pipeline publishes as `redhat-operators`, which avoids the art-fbc
        unreleased image (Konflux credentials) entirely. Only if nothing serves
        it do we fall back to the dedicated oadp-catalog, and the stock Red Hat
        index after that.

        Checking existing packagemanifests first also avoids the failure seen on
        oct-16-26: a stale `oadp-catalog` was READY but its bundle unpack jobs
        hit DeadlineExceeded, pinning the subscription to a CSV version that
        never installed while the ODF catalog was serving a working one.
        """
        served_by = get_package_catalog_sources(constants.OADP_OPERATOR_NAME)
        if served_by:
            preferred = (
                constants.OPERATOR_CATALOG_SOURCE_NAME
                if constants.OPERATOR_CATALOG_SOURCE_NAME in served_by
                else served_by[0]
            )
            logger.info(f"OADP is served by catalog '{preferred}'")
            return preferred

        catalog_image = self._get_oadp_catalog_image()
        logger.info(f"Creating CatalogSource {OADP_CATALOG_NAME} with image {catalog_image}")
        cs_data = {
            "apiVersion": "operators.coreos.com/v1alpha1",
            "kind": "CatalogSource",
            "metadata": {
                "name": OADP_CATALOG_NAME,
                "namespace": constants.MARKETPLACE_NAMESPACE,
            },
            "spec": {
                "displayName": "OADP Operator Catalog",
                "image": catalog_image,
                "publisher": "Red Hat",
                "sourceType": "grpc",
                "updateStrategy": {"registryPoll": {"interval": "10m"}},
            },
        }
        cs_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix="oadp_catalog_", delete=False
        )
        yaml.dump(cs_data, cs_yaml, default_flow_style=False)
        cs_yaml.flush()
        exec_cmd(f"oc apply -f {cs_yaml.name}")
        cs = CatalogSource(
            resource_name=OADP_CATALOG_NAME,
            namespace=constants.MARKETPLACE_NAMESPACE,
        )
        try:
            cs.wait_for_state("READY")
        except Exception as ex:
            logger.warning(f"CatalogSource {OADP_CATALOG_NAME} never became READY: {ex}")
        # READY is not enough — the catalog has to actually serve the package.
        # Fall through to the stock Red Hat index if it does not.
        return resolve_catalog_source(constants.OADP_OPERATOR_NAME, get_ocp_version())

    def _build_oadp_subscription_yaml(self, catalog_source):
        """Return path to a temp subscription yaml with the correct catalog source."""
        with open(constants.OADP_SUBSCRIPTION_YAML) as f:
            sub_data = yaml.safe_load(f)
        sub_data["spec"]["source"] = catalog_source
        sub_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix="oadp_sub_", suffix=".yaml", delete=False
        )
        yaml.dump(sub_data, sub_yaml, default_flow_style=False)
        sub_yaml.flush()
        return sub_yaml.name

    def do_deploy_oadp(self):
        """
        Deploy OADP Operator

        """
        if not config.multicluster:
            return
        failures = []
        managed_clusters = get_non_acm_cluster_config(include_acm=True)
        for cluster in managed_clusters:
            index = cluster.MULTICLUSTER["multicluster_index"]
            cluster_name = cluster.ENV_DATA["cluster_name"]
            config.switch_ctx(index)
            logger.info(f"Deploying OADP Operator for cluster {cluster_name}")
            # One cluster failing must not skip the other. On oct-16-26 OADP
            # failed on the spoke and the hub was never attempted at all, so
            # both the operator and its DPA had to be installed by hand.
            try:
                catalog_source = self._ensure_oadp_catalog_source()
                sub_yaml_path = self._build_oadp_subscription_yaml(catalog_source)
                self.deploy_operator(
                    subscription_yaml=sub_yaml_path,
                    ns_yaml=constants.OADP_NS_YAML,
                )
                logger.info("Creating Resource DataProtectionApplication")
                exec_cmd(f"oc apply -f {constants.DPA_DISCOVERED_APPS_PATH}")
            except Exception as ex:
                logger.error(
                    f"OADP deployment failed on {cluster_name}: {ex}", exc_info=True
                )
                failures.append(cluster_name)
        config.switch_default_cluster_ctx()
        if failures:
            logger.error(f"OADP is not installed on: {', '.join(failures)}")
