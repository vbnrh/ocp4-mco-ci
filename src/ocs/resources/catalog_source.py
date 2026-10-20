"""
CatalogSource related functionalities
"""

import json
import logging
import tempfile
import time
import yaml
from time import sleep

from src.utility.cmd import exec_cmd
from src.utility import constants
from src.ocs.ocp import OCP
from src.utility.exceptions import ResourceWrongStatusException, CommandFailed
from src.utility.retry import retry
from src.utility.timeout import TimeoutSampler
from src.utility.openshift_ops import OpenshiftOps

logger = logging.getLogger(__name__)

# The pipeline publishes the ODF registry *under the name* redhat-operators and
# disables the stock source (see OperatorDeployment.create_catalog_source). That
# catalog only serves ODF packages, so anything else subscribing from
# `redhat-operators` — openshift-gitops-operator, redhat-oadp-operator — stops
# resolving. Rather than swapping the ODF catalog out and back (which breaks
# odr-cluster-operator in the other direction), add the stock index alongside it
# under its own name and point those subscriptions at whichever catalog actually
# serves them.
STOCK_INDEX_CATALOG_NAME = "redhat-operators-index"
STOCK_INDEX_IMAGE_TEMPLATE = "registry.redhat.io/redhat/redhat-operator-index:v{version}"


class CatalogSource(OCP):
    """
    This class represent CatalogSource and contains all related
    methods we need to do with it.
    """

    def __init__(
        self, resource_name="", namespace=None, cluster_kubeconfig="", *args, **kwargs
    ):
        """
        Initializer function for CatalogSource class
        Args:
            resource_name (str): Name of catalog source
            namespace (str): Namespace to which this catalogsource belongs
        """
        super(CatalogSource, self).__init__(
            resource_name=resource_name,
            namespace=namespace,
            kind="CatalogSource",
            cluster_kubeconfig=cluster_kubeconfig,
            *args,
            **kwargs,
        )

    @retry(ResourceWrongStatusException, tries=4, delay=5, backoff=1)
    def wait_for_state(self, state, timeout=480, sleep=5):
        """
        Wait till state of catalog source resource is the same as required one
        passed in the state parameter.
        Args:
            state (str): Desired state of catalog source object
            timeout (int): Timeout in seconds to wait for desired state
            sleep (int): Time in seconds to sleep between attempts
        Raises:
            ResourceWrongStatusException: In case the catalog source is not in
                expected state.
        """
        self.check_name_is_specified()
        sampler = TimeoutSampler(timeout, sleep, self.check_state, state=state)
        if not sampler.wait_for_func_status(True):
            raise ResourceWrongStatusException(
                f"Catalog source: {self.resource_name} is not in expected "
                f"state: {state}"
            )

    def check_state(self, state):
        """
        Check state of catalog source
        Args:
            state (str): State of CatalogSource object
        Returns:
            bool: True if state of object is the same as desired one, False
                otherwise.
        """
        self.check_name_is_specified()
        try:
            data = self.get()
        except CommandFailed:
            logger.info(f"Cannot find CatalogSource object {self.resource_name}")
            return False
        try:
            current_state = data["status"]["connectionState"]["lastObservedState"]
            logger.info(
                f"Catalog source {self.resource_name} is in state: " f"{current_state}!"
            )
            return current_state == state
        except KeyError:
            logger.info(
                f"Problem while reading state status of catalog source "
                f"{self.resource_name}, data: {data}"
            )
        return False


def get_package_catalog_sources(package_name):
    """
    List the CatalogSources currently serving a package on the active cluster.

    `oc get packagemanifest <name>` returns an arbitrary one when several
    catalogs serve the same package, so select by name across all of them
    instead.

    Args:
        package_name (str): PackageManifest name, e.g. openshift-gitops-operator

    Returns:
        list: catalog source names serving the package (may be empty)

    """
    result = exec_cmd(
        f"oc get packagemanifest -n {constants.MARKETPLACE_NAMESPACE} "
        f"--field-selector metadata.name={package_name} -o json",
        ignore_error=True,
        silent=True,
    )
    if result.returncode != 0:
        return []
    try:
        items = json.loads(result.stdout.decode()).get("items", [])
    except ValueError:
        return []
    return [
        item.get("status", {}).get("catalogSource")
        for item in items
        if item.get("status", {}).get("catalogSource")
    ]


def wait_for_package_manifest(package_name, timeout=600, sleep_time=15):
    """
    Wait until at least one catalog serves the package.

    Args:
        package_name (str): PackageManifest name
        timeout (int): seconds to wait
        sleep_time (int): seconds between polls

    Returns:
        list: catalog source names serving the package (empty on timeout)

    """
    deadline = time.time() + timeout
    while True:
        sources = get_package_catalog_sources(package_name)
        if sources:
            return sources
        if time.time() >= deadline:
            logger.warning(
                f"PackageManifest {package_name} not served by any catalog "
                f"after {timeout}s"
            )
            return []
        logger.info(f"Waiting for PackageManifest {package_name} to appear")
        time.sleep(sleep_time)


def ensure_stock_index_catalog_source(ocp_version, timeout=600):
    """
    Create (idempotently) the stock Red Hat operator index as an *additional*
    CatalogSource, leaving the ODF catalog published as `redhat-operators`
    untouched.

    Args:
        ocp_version (str): major.minor OCP version used to tag the index image
        timeout (int): seconds to wait for the catalog to report READY

    Returns:
        str: the catalog source name

    """
    from src.framework import config

    image = config.ENV_DATA.get("redhat_operator_index_image") or (
        STOCK_INDEX_IMAGE_TEMPLATE.format(version=ocp_version)
    )
    catalog = CatalogSource(
        resource_name=STOCK_INDEX_CATALOG_NAME,
        namespace=constants.MARKETPLACE_NAMESPACE,
    )
    cs_data = {
        "apiVersion": "operators.coreos.com/v1alpha1",
        "kind": "CatalogSource",
        "metadata": {
            "name": STOCK_INDEX_CATALOG_NAME,
            "namespace": constants.MARKETPLACE_NAMESPACE,
        },
        "spec": {
            "displayName": "Red Hat Operators Index",
            "image": image,
            "publisher": "Red Hat",
            "sourceType": "grpc",
            "updateStrategy": {"registryPoll": {"interval": "15m"}},
        },
    }
    cs_yaml = tempfile.NamedTemporaryFile(
        mode="w+", prefix="stock_index_catalog_", suffix=".yaml", delete=False
    )
    yaml.dump(cs_data, cs_yaml, default_flow_style=False)
    cs_yaml.flush()
    logger.info(f"Ensuring CatalogSource {STOCK_INDEX_CATALOG_NAME} ({image})")
    exec_cmd(f"oc apply -f {cs_yaml.name}")
    catalog.wait_for_state("READY", timeout=timeout)
    return STOCK_INDEX_CATALOG_NAME


def resolve_catalog_source(package_name, ocp_version, timeout=600):
    """
    Return the CatalogSource that can actually install a package on the active
    cluster, creating the stock Red Hat index first if nothing serves it.

    Args:
        package_name (str): PackageManifest name
        ocp_version (str): major.minor OCP version, used only if the stock
            index has to be created
        timeout (int): seconds to wait for the catalog/packagemanifest

    Returns:
        str: catalog source name

    Raises:
        ResourceWrongStatusException: if no catalog serves the package even
            after adding the stock index

    """
    sources = get_package_catalog_sources(package_name)
    if sources:
        # Prefer the pipeline's own catalog when it serves the package, so the
        # pinned ODF build keeps winning for ODF-owned operators.
        preferred = (
            constants.OPERATOR_CATALOG_SOURCE_NAME
            if constants.OPERATOR_CATALOG_SOURCE_NAME in sources
            else sources[0]
        )
        logger.info(f"Package {package_name} is served by catalog '{preferred}'")
        return preferred

    logger.warning(
        f"No catalog serves {package_name} — the stock "
        f"'{constants.OPERATOR_CATALOG_SOURCE_NAME}' source was replaced by the "
        f"ODF registry. Adding '{STOCK_INDEX_CATALOG_NAME}' alongside it."
    )
    ensure_stock_index_catalog_source(ocp_version, timeout=timeout)
    sources = wait_for_package_manifest(package_name, timeout=timeout)
    if STOCK_INDEX_CATALOG_NAME in sources:
        return STOCK_INDEX_CATALOG_NAME
    if sources:
        return sources[0]
    raise ResourceWrongStatusException(
        f"Package {package_name} is not served by any CatalogSource, including "
        f"{STOCK_INDEX_CATALOG_NAME}"
    )


def disable_specific_source(source_name, cluster_kubeconfig=""):
    """
    Disable specific default source
    Args:
        source_name (str): Source name (e.g. redhat-operators)
    """
    logger.info(f"Disabling default source: {source_name}")
    OpenshiftOps.set_kubeconfig(cluster_kubeconfig)
    exec_cmd(
        constants.PATCH_SPECIFIC_SOURCES_CMD.format(
            disable="true", source_name=source_name
        )
    )
    logger.info(f"Waiting 20 seconds after disabling source: {source_name}")
    sleep(20)
