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

"""The safety net of finish-argus-test-run: the cost so far of the instances a run left alive."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from google.cloud import compute_v1
from oci.core.models import Instance as OciInstance

from sdcm.provision.provisioner import PricingModel, VmInstance
from sdcm.sct_config import SCTConfiguration
from sdcm.utils import resources_cleanup
from sdcm.utils.instance_facts import InstanceFacts
from sdcm.utils.resources_cleanup import (
    live_instances_aws,
    live_instances_azure,
    live_instances_gce,
    live_instances_oci,
    report_costs_of_live_instances,
)

TEST_ID = "1111"
LAUNCHED_AT = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)


def aws_instance(name: str, node_type: str, state: str = "running") -> dict:
    """An on-demand EC2 instance of the run, as describe_instances lists it."""
    return {
        "InstanceId": f"i-{name}",
        "InstanceType": "i4i.large",
        "LaunchTime": LAUNCHED_AT,
        "State": {"Name": state},
        "Tags": [{"Key": "Name", "Value": name}, {"Key": "NodeType", "Value": node_type}],
    }


def live_aws(name: str, node_type: str) -> tuple:
    """The entry the AWS lister gives for `aws_instance(name, node_type)` in eu-north-1."""
    return (
        name,
        {"Name": name, "NodeType": node_type},
        LAUNCHED_AT,
        InstanceFacts("aws", "eu-north-1", "i4i.large", False),
    )


@pytest.fixture(name="config")
def fixture_config():
    """An AWS run's configuration in eu-north-1, without region fallback."""
    values = {"test_id": TEST_ID, "cluster_backend": "aws", "fallback_to_next_region": False}
    config = MagicMock(spec=SCTConfiguration)
    config.get.side_effect = values.get
    config.region_names = ["eu-north-1"]
    return config


@pytest.fixture(name="report_costs")
def fixture_report_costs():
    """Patch the cost report of the cleanup module; yield the mock."""
    with patch.object(resources_cleanup, "report_costs_from_tags", return_value=True) as report_costs:
        yield report_costs


def test_the_net_reports_every_live_instance_as_not_leaked(config, report_costs):
    """Every live instance gets its cost so far, not leaked: only the scheduled sweep reports leaked cost."""
    instances = [aws_instance("db-1", "scylla-db"), aws_instance("monitor-1", "monitor")]
    with patch.object(resources_cleanup, "list_instances_aws", return_value={"eu-north-1": instances}):
        assert report_costs_of_live_instances(config, client := MagicMock()) is True
    report_costs.assert_called_once_with(
        client, [live_aws("db-1", "scylla-db"), live_aws("monitor-1", "monitor")], leaked=False
    )


WARNED_BOTH = ("WARNING", f"Run {TEST_ID} still has 2 instance(s) alive after its cleanup: db-1, monitor-1")
WARNED_MONITOR = ("WARNING", f"Run {TEST_ID} still has 1 instance(s) alive after its cleanup: monitor-1")
KEPT_DB = ("INFO", f"Run {TEST_ID} keeps 1 instance(s) alive by its post behavior: db-1")


@pytest.mark.parametrize(
    "db_behavior,logged",
    [
        pytest.param("destroy", {WARNED_BOTH}, id="destroy"),
        pytest.param("keep", {WARNED_MONITOR, KEPT_DB}, id="keep"),
        pytest.param("keep-on-failure", {WARNED_MONITOR, KEPT_DB}, id="keep-on-failure"),
    ],
)
def test_the_net_warns_only_about_the_instances_not_kept_on_purpose(config, report_costs, caplog, db_behavior, logged):
    """A live instance is a warning, unless its post behavior keeps it: then it is logged at info."""
    values = {
        "test_id": TEST_ID,
        "cluster_backend": "aws",
        "fallback_to_next_region": False,
        "post_behavior_db_nodes": db_behavior,
        "post_behavior_monitor_nodes": "destroy",
    }
    config.get.side_effect = values.get
    instances = [aws_instance("db-1", "scylla-db"), aws_instance("monitor-1", "monitor")]
    with (
        caplog.at_level("INFO", logger=resources_cleanup.LOGGER.name),
        patch.object(resources_cleanup, "list_instances_aws", return_value={"eu-north-1": instances}),
    ):
        report_costs_of_live_instances(config, MagicMock())
    assert {(record.levelname, record.getMessage()) for record in caplog.records} == logged


def test_the_net_skips_the_sct_runner_and_the_instances_that_already_terminate(config, report_costs):
    """The SCT runner, still up at finish, and the terminating instances are not priced."""
    instances = [
        aws_instance("db-1", "scylla-db"),
        aws_instance("runner", "sct-runner"),
        aws_instance("db-2", "scylla-db", state="shutting-down"),
        aws_instance("db-3", "scylla-db", state="terminated"),
    ]
    with patch.object(resources_cleanup, "list_instances_aws", return_value={"eu-north-1": instances}):
        report_costs_of_live_instances(config, client := MagicMock())
    report_costs.assert_called_once_with(client, [live_aws("db-1", "scylla-db")], leaked=False)


def test_the_net_sends_nothing_when_nothing_is_alive(config, report_costs):
    """A run whose cleanup worked has nothing alive, and the net sends nothing."""
    with patch.object(resources_cleanup, "list_instances_aws", return_value={"eu-north-1": []}):
        assert report_costs_of_live_instances(config, MagicMock()) is False
    report_costs.assert_not_called()


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"test_id": TEST_ID, "cluster_backend": "docker"}, id="backend-without-price"),
        pytest.param({"test_id": None, "cluster_backend": "aws"}, id="no-test-id"),
    ],
)
def test_the_net_lists_nothing_without_a_priced_backend_or_a_test_id(config, report_costs, values):
    """A backend that has no price, or a run with no test id, lists no instance."""
    config.get.side_effect = values.get
    with patch.object(resources_cleanup, "list_instances_aws") as list_instances:
        assert report_costs_of_live_instances(config, MagicMock()) is False
    list_instances.assert_not_called()
    report_costs.assert_not_called()


def test_the_net_never_raises(config, report_costs):
    """A cloud API error is logged; the finish of the run goes on."""
    with patch.object(resources_cleanup, "list_instances_aws", side_effect=RuntimeError("throttled")):
        assert report_costs_of_live_instances(config, MagicMock()) is False
    report_costs.assert_not_called()


def test_live_instances_aws_lists_every_region_of_the_run():
    """Each region of the run is listed by its TestId."""
    with patch.object(resources_cleanup, "list_instances_aws", return_value={}) as list_instances:
        assert live_instances_aws(TEST_ID, ["eu-north-1", "us-east-1"]) == []
    assert list_instances.mock_calls == [
        call(tags_dict={"TestId": TEST_ID}, region_name="eu-north-1", group_as_region=True),
        call(tags_dict={"TestId": TEST_ID}, region_name="us-east-1", group_as_region=True),
    ]


def test_live_instances_aws_names_an_instance_that_is_not_an_sct_node_after_its_id():
    """An instance without NodeType, such as an EKS worker named SCT, gets its instance id in its name."""
    worker = {**aws_instance("SCT", "unused"), "InstanceId": "i-0w1", "Tags": [{"Key": "Name", "Value": "SCT"}]}
    with patch.object(resources_cleanup, "list_instances_aws", return_value={"eu-north-1": [worker]}):
        assert live_instances_aws(TEST_ID, ["eu-north-1"]) == [
            ("SCT (i-0w1)", {"Name": "SCT"}, LAUNCHED_AT, InstanceFacts("aws", "eu-north-1", "i4i.large", False))
        ]


@pytest.mark.parametrize(
    "status, live",
    [("RUNNING", True), ("STAGING", True), ("PROVISIONING", True), ("STOPPING", False), ("TERMINATED", False)],
)
def test_live_instances_gce_keeps_the_starting_and_running_instances(status, live):
    """A GCE instance is live while it starts or runs, and is listed in each project of the run."""
    instance = compute_v1.Instance(
        name="db-1",
        status=status,
        zone="zones/us-east1-b",
        machine_type="machineTypes/n2-highmem-8",
        labels={"nodetype": "scylla-db"},
        creation_timestamp="2026-12-15T00:00:00.000-08:00",
    )
    with patch.object(resources_cleanup, "list_instances_gce", return_value=[instance]) as list_instances:
        found = live_instances_gce(TEST_ID, ["gcp-sct-project-1"])
    list_instances.assert_called_once_with(tags_dict={"TestId": TEST_ID}, verbose=False)
    expected = (
        "db-1",
        {"nodetype": "scylla-db"},
        "2026-12-15T00:00:00.000-08:00",
        InstanceFacts("gce", "us-east1", "n2-highmem-8", False),
    )
    assert found == ([expected] if live else [])


@pytest.mark.parametrize(
    "state, live",
    [("RUNNING", True), ("STARTING", True), ("PROVISIONING", True), ("TERMINATING", False), ("STOPPED", False)],
)
def test_live_instances_oci_keeps_the_starting_and_running_instances(state, live):
    """An OCI instance is live while it starts or runs."""
    instance = OciInstance(
        display_name="db-1",
        region="us-ashburn-1",
        lifecycle_state=state,
        shape="VM.DenseIO2.8",
        defined_tags={"sct": {"NodeType": "scylla-db"}},
        time_created=LAUNCHED_AT,
    )
    with patch.object(resources_cleanup, "list_instances_oci", return_value=[instance]) as list_instances:
        found = live_instances_oci(TEST_ID)
    list_instances.assert_called_once_with(tags_dict={"TestId": TEST_ID}, verbose=False)
    expected = (
        "db-1",
        {"NodeType": "scylla-db"},
        LAUNCHED_AT,
        InstanceFacts("oci", "us-ashburn-1", "VM.DenseIO2.8", False),
    )
    assert found == ([expected] if live else [])


@pytest.mark.parametrize(
    "group_state, listed",
    [
        pytest.param("Succeeded", True, id="provisioned-group"),
        pytest.param("Deleting", False, id="group-being-deleted"),
    ],
)
def test_live_instances_azure_lists_the_vms_outside_the_groups_being_deleted(group_state, listed):
    """The VMs of a resource group that cleanup is deleting are not priced again."""
    v_m = MagicMock(spec=VmInstance)
    v_m.configure_mock(
        name="db-1",
        tags={"NodeType": "scylla-db"},
        creation_time=LAUNCHED_AT,
        region="eastus",
        instance_type="Standard_L8s_v3",
        pricing_model=PricingModel.SPOT,
    )
    provisioner = MagicMock(resource_group_name=f"SCT-{TEST_ID}-eastus")
    provisioner.list_instances.return_value = [v_m]
    group = SimpleNamespace(name=f"SCT-{TEST_ID}-eastus", properties=SimpleNamespace(provisioning_state=group_state))
    with (
        patch.object(resources_cleanup, "AzureService") as azure_service,
        patch.object(
            resources_cleanup.AzureProvisioner, "discover_regions", return_value=[provisioner]
        ) as discover_regions,
    ):
        azure_service.return_value.resource.resource_groups.list.return_value = [group]
        found = live_instances_azure(TEST_ID, ["eastus"])
    discover_regions.assert_called_once_with(TEST_ID, regions=["eastus"], azure_service=azure_service.return_value)
    expected = (
        "db-1",
        {"NodeType": "scylla-db"},
        LAUNCHED_AT,
        InstanceFacts("azure", "eastus", "Standard_L8s_v3", True),
    )
    assert found == ([expected] if listed else [])
