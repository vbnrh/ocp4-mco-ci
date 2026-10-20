import logging
import tempfile

import yaml

from src.ocs import ocp
from src.framework import config
from src.utility import constants, templating
from src.utility.cmd import exec_cmd
from src.utility.utils import get_ocp_version
from src.ocs.resources.catalog_source import resolve_catalog_source
from src.deployment.operator_deployment import OperatorDeployment
from src.utility.exceptions import UnexpectedDeploymentConfiguration

logger = logging.getLogger(__name__)


class GitopsDeployment(OperatorDeployment):
    def __init__(self):
        super().__init__(
            config.ENV_DATA.get("gitops_install_namespace")
            or constants.OPENSHIFT_OPERATORS,
            constants.GITOPS_OPERATOR_NAME,
        )

    def deploy_prereq(self):
        # deploy GitOps operator
        self.gitops_subscription()

    def gitops_subscription(self):
        logger.info("Deploying GitOps operator.")
        # openshift-gitops-operator is not in the ODF registry the pipeline
        # publishes as `redhat-operators`, so resolve the catalog that actually
        # serves it (adding the stock index if needed) instead of trusting the
        # template's hardcoded source.
        catalog_source = resolve_catalog_source(
            constants.GITOPS_OPERATOR_NAME, get_ocp_version()
        )
        self.deploy_operator(
            subscription_yaml=self._subscription_yaml_for(catalog_source)
        )

    def _subscription_yaml_for(self, catalog_source):
        """
        Write a copy of the GitOps subscription template pointing at the given
        catalog source.

        Args:
            catalog_source (str): CatalogSource name to subscribe from

        Returns:
            str: path to the rendered subscription yaml

        """
        with open(constants.GITOPS_SUBSCRIPTION_YAML) as f:
            sub_data = yaml.safe_load(f)
        sub_data["spec"]["source"] = catalog_source
        sub_yaml = tempfile.NamedTemporaryFile(
            mode="w+", prefix="gitops_sub_", suffix=".yaml", delete=False
        )
        yaml.dump(sub_data, sub_yaml, default_flow_style=False)
        sub_yaml.flush()
        return sub_yaml.name

    def gitops_role_binding(self):
        logger.info("Creating GitOps cluster role binding.")
        exec_cmd(f"oc apply -f {constants.GITOPS_ROLE_BINDING_YAML}")

    @staticmethod
    def deploy_gitops(log_cli_level="INFO"):
        logger.info("Creating GitOps CLuster Resource")
        exec_cmd(f"oc apply -f {constants.GITOPS_CLUSTER_YAML}")

        logger.info("Creating GitOps CLuster Placement Resource")
        exec_cmd(f"oc apply -f {constants.GITOPS_PLACEMENT_YAML}")

        logger.info("Creating ManagedClusterSetBinding")

        cluster_set = []
        managed_clusters = (
            ocp.OCP(kind=constants.ACM_MANAGEDCLUSTER).get().get("items", [])
        )
        # ignore local-cluster here
        for i in managed_clusters:
            if (
                i["metadata"]["name"] != constants.ACM_LOCAL_CLUSTER
                or config.MULTICLUSTER["primary_cluster"]
            ):
                cluster_set.append(
                    i["metadata"]["labels"][constants.ACM_CLUSTERSET_LABEL]
                )
        if all(x == cluster_set[0] for x in cluster_set):
            logger.info(f"Found the uniq clusterset {cluster_set[0]}")
        else:
            raise UnexpectedDeploymentConfiguration(
                "There are more then one clusterset added to multiple managedcluters"
            )

        managedclustersetbinding_obj = templating.load_yaml(
            constants.GITOPS_MANAGEDCLUSTER_SETBINDING_YAML
        )
        managedclustersetbinding_obj["metadata"]["name"] = cluster_set[0]
        managedclustersetbinding_obj["spec"]["clusterSet"] = cluster_set[0]
        managedclustersetbinding = tempfile.NamedTemporaryFile(
            mode="w+", prefix="managedcluster_setbinding", delete=False
        )
        templating.dump_data_to_temp_yaml(
            managedclustersetbinding_obj, managedclustersetbinding.name
        )
        exec_cmd(f"oc apply -f {managedclustersetbinding.name}")

        # Grant applicationset-controller access to PlacementDecisions
        # Required for clusterDecisionResource generator in ApplicationSets
        logger.info(
            "Creating placement RBAC for applicationset-controller"
        )
        exec_cmd(f"oc apply -f {constants.GITOPS_PLACEMENT_RBAC_YAML}")

        gitops_obj = ocp.OCP(
            resource_name=constants.GITOPS_CLUSTER_NAME,
            namespace=constants.GITOPS_CLUSTER_NAMESPACE,
            kind=constants.GITOPS_CLUSTER,
        )
        gitops_obj._has_phase = True
        gitops_obj.wait_for_phase("successful", timeout=720)
