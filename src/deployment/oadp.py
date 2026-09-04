import logging
import tempfile
import yaml

from src.framework import config
from src.utility import constants
from src.utility.cmd import exec_cmd
from src.deployment.operator_deployment import OperatorDeployment
from src.utility.utils import get_non_acm_cluster_config
from src.ocs.resources.catalog_source import CatalogSource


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

    def _oadp_in_redhat_operators(self):
        """Check if redhat-oadp-operator is served by the redhat-operators catalog."""
        try:
            result = exec_cmd(
                "oc get packagemanifest redhat-oadp-operator "
                "-n openshift-marketplace "
                "-o jsonpath='{.status.catalogSource}'",
                ignore_error=True,
            )
            source = result.stdout.decode().strip().strip("'")
            return source == "redhat-operators"
        except Exception:
            return False

    def _ensure_oadp_catalog_source(self):
        """
        Resolve which CatalogSource serves OADP and create a dedicated one
        if needed. Returns the catalog source name to use in the subscription.

        On OCS 5.0+, OADP is bundled in the redhat-operators (OCS) catalog —
        no separate catalog is needed and the art-fbc unreleased image
        (which requires Konflux credentials) is avoided entirely.
        On 4.x, a dedicated oadp-catalog CatalogSource is created.
        """
        if self._oadp_in_redhat_operators():
            logger.info("OADP found in redhat-operators catalog — skipping dedicated catalog")
            return "redhat-operators"

        try:
            cs = CatalogSource(
                resource_name=OADP_CATALOG_NAME,
                namespace=constants.MARKETPLACE_NAMESPACE,
            )
            cs.get()
            logger.info(f"CatalogSource {OADP_CATALOG_NAME} already exists")
            return OADP_CATALOG_NAME
        except Exception:
            pass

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
        cs.wait_for_state("READY")
        return OADP_CATALOG_NAME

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
        if config.multicluster:
            managed_clusters = get_non_acm_cluster_config(include_acm=True)
            for cluster in managed_clusters:
                index = cluster.MULTICLUSTER["multicluster_index"]
                config.switch_ctx(index)
                logger.info(
                    f"Deploying OADP Operator for  cluster {cluster.ENV_DATA['cluster_name']}"
                )
                catalog_source = self._ensure_oadp_catalog_source()
                sub_yaml_path = self._build_oadp_subscription_yaml(catalog_source)
                self.deploy_operator(
                    subscription_yaml=sub_yaml_path,
                    ns_yaml=constants.OADP_NS_YAML,
                )
                logger.info("Creating Resource DataProtectionApplication")
                exec_cmd(f"oc apply -f {constants.DPA_DISCOVERED_APPS_PATH}")
            config.switch_default_cluster_ctx()
