# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
#
# See LICENSE for more details.
#
# Copyright (c) 2026 ScyllaDB

"""The scheduled cloud sweep hands each instance's type, region and lifecycle to its cost report."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from azure.mgmt.compute.models import HardwareProfile, VirtualMachine, VirtualMachinePriorityTypes
from google.cloud import compute_v1
from oci.core.models import Instance as OciInstance
from oci.core.models import InstanceShapeConfig

from sdcm.utils.instance_facts import InstanceFacts
from utils.cloud_cleanup.aws import clean_aws
from utils.cloud_cleanup.azure import clean_azure
from utils.cloud_cleanup.gce import clean_gce
from utils.cloud_cleanup.oci import clean_oci

LAUNCHED_AT = datetime.now(tz=UTC) - timedelta(days=3)


@pytest.mark.parametrize(
    "tags,cost_name",
    [
        pytest.param({"TestId": "1111", "Name": "db-1", "NodeType": "scylla-db"}, "db-1", id="sct-node"),
        pytest.param({"TestId": "1111", "Name": "SCT"}, "SCT (i-1111)", id="eks-worker"),
    ],
)
def test_the_aws_sweep_hands_over_the_instance_facts(tags, cost_name):
    """The AWS sweep reads the type and lifecycle from the boto3 instance, and the region from its client.

    An instance that is not an SCT node, such as an EKS worker, has its cost item named after its instance id too.
    """
    instance = SimpleNamespace(
        id="i-1111",
        tags=[{"Key": key, "Value": value} for key, value in tags.items()],
        launch_time=LAUNCHED_AT,
        instance_type="i4i.large",
        instance_lifecycle="spot",
        meta=SimpleNamespace(client=SimpleNamespace(meta=SimpleNamespace(region_name="eu-north-1"))),
        create_tags=MagicMock(),
        terminate=MagicMock(),
    )
    with patch.object(clean_aws, "update_argus_resource_status") as update_status:
        clean_aws.terminate_instance(instance)
    update_status.assert_called_once_with(
        "1111",
        tags["Name"],
        "terminate",
        tags,
        LAUNCHED_AT,
        InstanceFacts("aws", "eu-north-1", "i4i.large", True),
        cost_name=cost_name,
    )


def test_the_gce_sweep_hands_over_the_instance_facts():
    """The GCE sweep reads the machine type, region and provisioning model from the instance."""
    instance = compute_v1.Instance(
        name="db-1",
        zone="https://www.googleapis.com/compute/v1/projects/p/zones/us-east1-b",
        machine_type="https://www.googleapis.com/compute/v1/projects/p/zones/us-east1-b/machineTypes/n2-highmem-8",
        scheduling=compute_v1.Scheduling(provisioning_model="SPOT"),
        labels={"testid": "1111"},
        creation_timestamp=LAUNCHED_AT.isoformat(),
    )
    instances_client = MagicMock()
    instances_client.aggregated_list.return_value = [("zones/us-east1-b", SimpleNamespace(instances=[instance]))]
    with patch.object(clean_gce, "update_argus_resource_status") as update_status:
        clean_gce.clean_gce_instances(instances_client, "p", dry_run=False)
    update_status.assert_called_once_with(
        "",
        "db-1",
        "terminate",
        {"testid": "1111"},
        LAUNCHED_AT.replace(tzinfo=None),
        InstanceFacts("gce", "us-east1", "n2-highmem-8", True),
    )


def test_the_oci_sweep_hands_over_the_instance_facts():
    """The OCI sweep reads the shape, with the OCPU count of a Flex shape, and the region from the instance."""
    tags = {"CreatedBy": "SCT", "TestId": "1111", "NodeType": "scylla-db"}
    instance = OciInstance(
        id="ocid1.instance.oc1..example",
        display_name="db-1",
        region="us-ashburn-1",
        lifecycle_state="RUNNING",
        shape="VM.Standard.E5.Flex",
        shape_config=InstanceShapeConfig(ocpus=4.0),
        defined_tags={"sct": tags},
        time_created=LAUNCHED_AT,
    )
    with (
        patch.object(clean_oci, "list_instances_oci", return_value=[instance]),
        patch.object(clean_oci, "OciService"),
        patch.object(clean_oci, "update_argus_resource_status") as update_status,
    ):
        clean_oci.clean_oci_instances(default_keep_hours=1)
    update_status.assert_called_once_with(
        "1111",
        "db-1",
        "terminate",
        tags,
        LAUNCHED_AT,
        InstanceFacts("oci", "us-ashburn-1", "VM.Standard.E5.Flex:4", False),
    )


def test_the_azure_sweep_hands_over_the_instance_facts():
    """The Azure sweep reads the size, location and priority from the VM, also when it deletes the whole group."""
    v_m = VirtualMachine(
        location="eastus",
        hardware_profile=HardwareProfile(vm_size="Standard_L8s_v3"),
        priority=VirtualMachinePriorityTypes.SPOT,
        tags={"TestId": "1111"},
    )
    v_m.name = "db-1"
    with (
        patch.object(clean_azure, "azure_service") as azure,
        patch.object(clean_azure, "get_rg_creation_time", return_value=LAUNCHED_AT),
        patch.object(clean_azure, "get_vm_creation_time", return_value=LAUNCHED_AT),
        patch.object(clean_azure, "update_argus_resource_status") as update_status,
    ):
        azure.resource.resource_groups.list.return_value = [SimpleNamespace(name="SCT-1111-eastus", tags={})]
        azure.compute.virtual_machines.list.return_value = [v_m]
        clean_azure.clean_azure_instances()
    update_status.assert_called_once_with(
        test_id="1111",
        resource_name="db-1",
        action="terminate",
        tags={"TestId": "1111"},
        launch_time=LAUNCHED_AT,
        facts=InstanceFacts("azure", "eastus", "Standard_L8s_v3", True),
    )


@pytest.mark.parametrize(
    "dry_run,delete_error",
    [
        pytest.param(True, None, id="dry-run"),
        pytest.param(False, RuntimeError("delete refused"), id="delete-failed"),
    ],
)
def test_the_azure_sweep_reports_nothing_when_the_group_is_not_deleted(dry_run, delete_error):
    """A dry run or a refused deletion ends no VM, so the Azure sweep reports no cost and no termination."""
    v_m = VirtualMachine(
        location="eastus",
        hardware_profile=HardwareProfile(vm_size="Standard_L8s_v3"),
        tags={"TestId": "1111"},
    )
    v_m.name = "db-1"
    with (
        patch.object(clean_azure, "azure_service") as azure,
        patch.object(clean_azure, "get_rg_creation_time", return_value=LAUNCHED_AT),
        patch.object(clean_azure, "get_vm_creation_time", return_value=LAUNCHED_AT),
        patch.object(clean_azure, "update_argus_resource_status") as update_status,
    ):
        azure.resource.resource_groups.list.return_value = [SimpleNamespace(name="SCT-1111-eastus", tags={})]
        azure.resource.resource_groups.begin_delete.side_effect = delete_error
        azure.compute.virtual_machines.list.return_value = [v_m]
        clean_azure.clean_azure_instances(dry_run=dry_run)
    update_status.assert_not_called()
