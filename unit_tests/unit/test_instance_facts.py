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

"""What each cloud's instance object says about its type, region and lifecycle."""

from types import SimpleNamespace

import pytest
from azure.mgmt.compute.models import HardwareProfile, VirtualMachine, VirtualMachinePriorityTypes
from google.cloud import compute_v1
from oci.core.models import Instance, InstanceShapeConfig, PreemptibleInstanceConfigDetails, TerminatePreemptionAction

from sdcm.provision.provisioner import PricingModel
from sdcm.utils.instance_facts import (
    InstanceFacts,
    aws_instance_facts,
    aws_resource_facts,
    azure_is_spot,
    azure_vm_facts,
    gce_instance_facts,
    oci_instance_facts,
    vm_instance_facts,
)


@pytest.mark.parametrize(
    "instance, expected",
    [
        pytest.param(
            {"InstanceType": "i4i.4xlarge", "InstanceLifecycle": "spot"},
            InstanceFacts("aws", "eu-west-1", "i4i.4xlarge", True),
            id="describe-dict-spot",
        ),
        pytest.param(
            {"InstanceType": "c6i.2xlarge"},
            InstanceFacts("aws", "eu-west-1", "c6i.2xlarge", False),
            id="describe-dict-on-demand",
        ),
        pytest.param(
            {"InstanceType": "i4i.4xlarge", "InstanceLifecycle": "capacity-block"},
            InstanceFacts("aws", "eu-west-1", "i4i.4xlarge", False),
            id="describe-dict-capacity-block",
        ),
    ],
)
def test_aws_instance_facts(instance, expected):
    """An EC2 instance, as describe_instances lists it, is spot only when its lifecycle says spot."""
    assert aws_instance_facts("eu-west-1", instance) == expected


@pytest.mark.parametrize("lifecycle, is_spot", [("spot", True), (None, False), ("capacity-block", False)])
def test_aws_resource_facts(lifecycle, is_spot):
    """A boto3 EC2 Instance gives its type and lifecycle, and its region is the one of the client that loaded it."""
    instance = SimpleNamespace(
        instance_type="i4i.4xlarge",
        instance_lifecycle=lifecycle,
        meta=SimpleNamespace(client=SimpleNamespace(meta=SimpleNamespace(region_name="eu-north-1"))),
    )
    assert aws_resource_facts(instance) == InstanceFacts("aws", "eu-north-1", "i4i.4xlarge", is_spot)


@pytest.mark.parametrize(
    "scheduling, is_spot",
    [
        pytest.param(compute_v1.Scheduling(provisioning_model="SPOT"), True, id="spot"),
        pytest.param(compute_v1.Scheduling(preemptible=True), True, id="legacy-preemptible"),
        pytest.param(compute_v1.Scheduling(provisioning_model="STANDARD"), False, id="standard"),
    ],
)
def test_gce_instance_facts(scheduling, is_spot):
    """A GCE instance gives its region from its zone URL and its type from its machine type URL."""
    instance = compute_v1.Instance(
        zone="https://www.googleapis.com/compute/v1/projects/p/zones/us-east1-b",
        machine_type="https://www.googleapis.com/compute/v1/projects/p/zones/us-east1-b/machineTypes/n2-highmem-8",
        scheduling=scheduling,
    )
    assert gce_instance_facts(instance) == InstanceFacts("gce", "us-east1", "n2-highmem-8", is_spot)


@pytest.mark.parametrize(
    "priority, is_spot",
    [
        pytest.param(VirtualMachinePriorityTypes.SPOT, True, id="sdk-spot"),
        pytest.param(VirtualMachinePriorityTypes.LOW, True, id="sdk-low"),
        pytest.param(VirtualMachinePriorityTypes.REGULAR, False, id="sdk-regular"),
        pytest.param("spot", True, id="lowercase-string"),
        pytest.param(None, False, id="unset"),
        pytest.param("Bogus", False, id="unknown"),
    ],
)
def test_azure_is_spot(priority, is_spot):
    """An Azure priority is spot for Spot and its old name Low, in any case; anything else is Regular."""
    assert azure_is_spot(priority) is is_spot


def test_azure_vm_facts():
    """An Azure SDK VM gives its location, its size and its priority."""
    v_m = VirtualMachine(
        location="eastus",
        hardware_profile=HardwareProfile(vm_size="Standard_L8s_v3"),
        priority=VirtualMachinePriorityTypes.SPOT,
    )
    assert azure_vm_facts(v_m) == InstanceFacts("azure", "eastus", "Standard_L8s_v3", True)


@pytest.mark.parametrize(
    "instance, expected",
    [
        pytest.param(
            Instance(
                shape="VM.Standard.E5.Flex",
                shape_config=InstanceShapeConfig(ocpus=4.0),
                preemptible_instance_config=PreemptibleInstanceConfigDetails(
                    preemption_action=TerminatePreemptionAction(preserve_boot_volume=False)
                ),
            ),
            InstanceFacts("oci", "us-ashburn-1", "VM.Standard.E5.Flex:4", True),
            id="preemptible-flex",
        ),
        pytest.param(
            Instance(shape="VM.DenseIO2.8", shape_config=InstanceShapeConfig(ocpus=8.0)),
            InstanceFacts("oci", "us-ashburn-1", "VM.DenseIO2.8", False),
            id="on-demand-fixed-shape",
        ),
    ],
)
def test_oci_instance_facts(instance, expected):
    """An OCI instance carries the OCPU count only for a Flex shape, and is spot when preemptible."""
    assert oci_instance_facts("us-ashburn-1", instance) == expected


@pytest.mark.parametrize("pricing_model", [PricingModel.SPOT, PricingModel.ON_DEMAND])
def test_vm_instance_facts(pricing_model):
    """A provisioner's VmInstance gives the lifecycle it actually got."""
    vm_instance = SimpleNamespace(region="eastus", instance_type="Standard_L8s_v3", pricing_model=pricing_model)
    assert vm_instance_facts("azure", vm_instance) == InstanceFacts(
        "azure", "eastus", "Standard_L8s_v3", pricing_model.is_spot()
    )


@pytest.mark.parametrize(
    "builder, args",
    [
        pytest.param(aws_instance_facts, ("eu-west-1", object()), id="aws"),
        pytest.param(gce_instance_facts, (object(),), id="gce"),
        pytest.param(azure_vm_facts, (object(),), id="azure"),
        pytest.param(oci_instance_facts, ("us-ashburn-1", object()), id="oci"),
        pytest.param(vm_instance_facts, ("azure", object()), id="vm-instance"),
    ],
)
def test_a_facts_builder_answers_none_for_an_object_it_cannot_read(builder, args):
    """A cleanup builds facts right after a deletion, so a builder answers None rather than raise."""
    assert builder(*args) is None
