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

"""What SCT sends to Argus about a run's cost, and when it sends nothing."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import pytest

from sdcm.cluster import BaseNode
from sdcm.cluster_gce import GCENode
from sdcm.provision.gce.utils import tags_to_gce_labels
from sdcm.provision.oci.virtual_machine_provider import VirtualMachineProvider
from sdcm.utils.cloud_catalog.cost import InstanceRate, RunCostEstimate, get_hourly_rate
from sdcm.utils.cost_reporting import (
    PRICE_TAG,
    PRICING_TIER_TAG,
    aws_cost_item_name,
    cached_hourly_rate,
    cost_item_from_tags,
    instance_cost_item,
    price_tags,
    rate_from_tags,
    report_cost_items,
    report_costs_before_termination,
    report_costs_from_tags,
    report_estimated_cost,
)
from sdcm.utils.instance_facts import InstanceFacts
from utils import cloud_cleanup


class _FakeArgus:
    run_id = "6c1fbb6f-0000-4000-8000-000000000001"

    def __init__(self, error: Exception | None = None):
        self.estimates: list[tuple[str, float]] = []
        self.items: list = []
        self._error = error

    def set_estimated_cost(self, run_id, value):
        if self._error:
            raise self._error
        self.estimates.append((run_id, value))

    def submit_cost_items(self, run_id, items):
        if self._error:
            raise self._error
        self.items.extend(items)


def _estimate(**overrides) -> RunCostEstimate:
    priced = replace(RunCostEstimate.unavailable(duration_hours=4.25, is_spot=True), total=12.2328, partial=False)
    return replace(priced, **overrides)


def test_the_estimate_is_sent_against_the_run_rounded_to_cents():
    """A complete estimate is sent to Argus against the run ID, rounded to cents."""
    client = _FakeArgus()
    assert report_estimated_cost(client, _estimate()) is True
    assert client.estimates == [(_FakeArgus.run_id, 12.23)]


def test_the_lifecycle_figure_is_sent_not_the_on_demand_ceiling():
    """Argus receives the lifecycle (spot) total, while the on-demand ceiling stays local."""
    client = _FakeArgus()
    report_estimated_cost(client, _estimate(on_demand_total=20.99, fallback_to_on_demand=True))
    assert client.estimates[0][1] == 12.23


@pytest.mark.parametrize(
    "estimate",
    [
        pytest.param(RunCostEstimate.unavailable(), id="nothing-priced"),
        pytest.param(_estimate(partial=True), id="partial-floor"),
    ],
)
def test_an_unknown_or_partial_estimate_sends_nothing(estimate):
    """Argus stores any number as real, so a floor would be compared as if it were the answer."""
    client = _FakeArgus()
    assert report_estimated_cost(client, estimate) is False
    assert client.estimates == []


def test_an_argus_failure_is_logged_never_raised():
    """An Argus error while sending the estimate is caught and reported as False."""
    client = _FakeArgus(error=ConnectionError("argus is down"))
    assert report_estimated_cost(client, _estimate()) is False


# --- the price written on an instance when it is created ---------------------------------


def _rate(price, is_spot=False) -> InstanceRate:
    return InstanceRate.from_raw(price, is_spot=is_spot)


def test_price_tags_round_trip():
    """price_tags() encodes the rate in millionths plus its tier, and rate_from_tags() decodes it back."""
    tags = price_tags(_rate(0.4397333, is_spot=True))
    assert tags == {PRICE_TAG: "439733", PRICING_TIER_TAG: "spot"}
    assert rate_from_tags(tags) == (0.439733, "spot")


def test_price_tags_survive_gce_label_normalisation():
    """GCE lowercases keys and restricts values; the price tags must come through unchanged."""
    tags = price_tags(_rate(1.373))
    assert tags_to_gce_labels(tags) == tags


def test_an_unknown_rate_writes_no_tags():
    """No tag reads back as unknown; a zero tag would be reported as a real, free instance."""
    assert price_tags(InstanceRate.unknown()) == {}


@pytest.mark.parametrize("tags", [None, {}, {PRICE_TAG: "0"}, {PRICE_TAG: "abc"}, {"Name": "db-1"}])
def test_missing_or_unusable_price_tags_read_as_unknown(tags):
    """Absent, zero or non-numeric price tags read back as None."""
    assert rate_from_tags(tags) is None


# --- turning a price into a final cost --------------------------------------------------

START = datetime(2026, 10, 4, 8, 0, tzinfo=UTC)


def test_cost_is_price_times_hours_run():
    """An instance's cost is its hourly price times the hours it ran, filed under its node category."""
    item = instance_cost_item("db-1", "scylla-db", 1.5, "on-demand", START, ended_at=START + timedelta(hours=2))
    assert (item.name, item.category, item.cost, item.pricing_tier, item.leaked) == (
        "db-1",
        "db_node",
        3.0,
        "on-demand",
        False,
    )


@pytest.mark.parametrize(
    "node_type, category",
    [
        ("zero-token-db", "zero_db_node"),
        ("scylla-db", "db_node"),
        ("db", "db_node"),
        ("oracle-db", "oracle_db_node"),
        ("loader", "loader"),
        (None, "unknown"),
    ],
)
def test_categories(node_type, category):
    """Each node type maps to its Argus cost category, and a None node type to 'unknown'."""
    assert instance_cost_item("n", node_type, 1.0, None, START, ended_at=START).category == category


def test_a_start_after_the_end_sends_nothing():
    """A start time after the end time yields no cost item."""
    assert instance_cost_item("db-1", "db", 1.0, None, START, ended_at=START - timedelta(minutes=1)) is None


def test_a_naive_start_is_read_as_utc():
    """A timezone-naive start time is treated as UTC."""
    item = instance_cost_item("db-1", "db", 1.0, None, START.replace(tzinfo=None), ended_at=START + timedelta(hours=1))
    assert item.cost == 1.0


def test_cleanup_prices_a_leaked_instance_from_its_tags():
    """A leaked instance is priced from its price tags over its runtime and flagged as leaked."""
    tags = {"NodeType": "loader", **price_tags(_rate(0.5, is_spot=True))}
    item = cost_item_from_tags("loader-1", tags, datetime.now(tz=UTC) - timedelta(hours=4), leaked=True)
    assert item.leaked is True
    assert item.category == "loader"
    assert item.pricing_tier == "spot"
    assert item.cost == pytest.approx(2.0, rel=1e-3)


@pytest.mark.parametrize("key", ["ZeroTokenNode", "zerotokennode"], ids=["aws-tag", "gce-label"])
def test_cleanup_prices_a_zero_token_node_in_its_own_category(key):
    """A zero-token node, tagged on AWS or labelled on GCE, is priced as zero_db_node."""
    tags = {"NodeType": "scylla-db", key: "True", **price_tags(_rate(1.0))}
    assert cost_item_from_tags("db-1", tags, START, leaked=False).category == "zero_db_node"


def test_cleanup_reads_the_node_type_from_lowercased_gce_labels():
    """The node type is read from GCE's lowercased labels."""
    labels = tags_to_gce_labels({"NodeType": "scylla-db", **price_tags(_rate(1.0))})
    assert cost_item_from_tags("db-1", labels, START, leaked=True).category == "db_node"


@pytest.mark.parametrize(
    "tags, started_at",
    [({"NodeType": "loader"}, START), (price_tags(_rate(1.0)), None), (price_tags(_rate(1.0)), "")],
    ids=["created-before-price-tags", "no-launch-time", "empty-gce-launch-time"],
)
def test_cleanup_sends_nothing_it_cannot_price(tags, started_at):
    """An instance without price tags or without a launch time yields no cost item."""
    assert cost_item_from_tags("n", tags, started_at, leaked=True) is None


def test_cleanup_accepts_gce_string_launch_times():
    """GCE's ISO-8601 string launch times are parsed into a positive cost."""
    item = cost_item_from_tags("db-1", price_tags(_rate(1.0)), "2026-10-04T01:00:00.000-07:00", leaked=False)
    assert item.cost > 0


def test_cleanup_cost_reporting_never_raises_into_a_deletion():
    """It runs between deleting an instance and recording the deletion; it must not stop either."""
    client = _FakeArgus()
    assert report_costs_from_tags(client, [("db-1", price_tags(_rate(1.0)), object(), None)], leaked=False) is False
    assert client.items == []


@pytest.mark.parametrize("leaked", [False, True], ids=["job-cleanup-stage", "scheduled-sweep"])
def test_cleanup_reports_each_priced_instance_with_the_callers_leaked_flag(leaked):
    """Only the scheduled sweep marks cost as leaked; a job's own cleanup is a normal teardown."""
    client = _FakeArgus()
    tags = {"NodeType": "loader", **price_tags(_rate(1.0))}
    report_costs_from_tags(
        client, [("loader-1", tags, START, None), ("old-node", {"NodeType": "loader"}, START, None)], leaked
    )
    assert [(i.name, i.leaked) for i in client.items] == [("loader-1", leaked)]


UNPRICED_TYPE = "unpriced.type"


@pytest.fixture(name="rate_lookups")
def fixture_rate_lookups(monkeypatch):
    """Patch the rate lookup behind facts pricing to $0.5/h, with an empty cache; yield the lookups made.

    `UNPRICED_TYPE` has no known rate.
    """
    calls = []

    def fake_rate(cloud, region, instance_type, is_spot=False, catalog_only=False):
        calls.append((cloud, region, instance_type, is_spot))
        if instance_type == UNPRICED_TYPE:
            return InstanceRate.unknown(is_spot=is_spot)
        return _rate(0.5, is_spot=is_spot)

    monkeypatch.setattr("sdcm.utils.cost_reporting.get_hourly_rate", fake_rate)
    monkeypatch.setattr("sdcm.utils.cost_reporting.KNOWN_RATES", {})
    return calls


@pytest.mark.parametrize("is_spot, tier", [(True, "spot"), (False, "on-demand")], ids=["spot", "on-demand"])
def test_cleanup_prices_an_untagged_instance_from_its_facts(rate_lookups, is_spot, tier):
    """An instance with no price tag is priced from its type, region and lifecycle."""
    facts = InstanceFacts("aws", "eu-west-1", "i4i.4xlarge", is_spot)
    started_at = datetime.now(tz=UTC) - timedelta(hours=2)
    item = cost_item_from_tags("db-1", {"NodeType": "scylla-db"}, started_at, leaked=False, facts=facts)
    assert rate_lookups == [("aws", "eu-west-1", "i4i.4xlarge", is_spot)]
    assert (item.category, item.pricing_tier, item.leaked) == ("db_node", tier, False)
    assert item.cost == pytest.approx(1.0, rel=1e-3)


def test_the_price_tag_wins_over_the_facts(rate_lookups):
    """An instance with a price tag is priced from it, without a rate lookup."""
    tags = {"NodeType": "loader", **price_tags(_rate(1.0))}
    facts = InstanceFacts("aws", "eu-west-1", "c6i.2xlarge", True)
    item = cost_item_from_tags("loader-1", tags, datetime.now(tz=UTC) - timedelta(hours=2), leaked=False, facts=facts)
    assert rate_lookups == []
    assert item.pricing_tier == "on-demand"
    assert item.cost == pytest.approx(2.0, rel=1e-3)


@pytest.mark.parametrize(
    "facts",
    [
        pytest.param(None, id="no-facts"),
        pytest.param(InstanceFacts("aws", "eu-west-1", None, False), id="no-instance-type"),
        pytest.param(InstanceFacts("aws", "", "i4i.4xlarge", False), id="no-region"),
        pytest.param(InstanceFacts("aws", "eu-west-1", UNPRICED_TYPE, False), id="unknown-rate"),
    ],
)
def test_cleanup_sends_nothing_for_an_untagged_instance_it_cannot_price(rate_lookups, facts):
    """An untagged instance whose facts give no known rate yields no cost item, never a zero."""
    assert cost_item_from_tags("db-1", {"NodeType": "scylla-db"}, START, leaked=False, facts=facts) is None


def test_cleanup_looks_up_each_rate_once(rate_lookups):
    """Many untagged instances of one type, region and lifecycle cost one rate lookup between them."""
    client = _FakeArgus()
    facts = InstanceFacts("aws", "eu-west-1", "i4i.4xlarge", True)
    tagged = {"NodeType": "loader", **price_tags(_rate(1.0))}
    instances = [(f"db-{index}", {"NodeType": "scylla-db"}, START, facts) for index in range(3)]
    report_costs_from_tags(client, [*instances, ("loader-1", tagged, START, None)], leaked=False)
    assert rate_lookups == [("aws", "eu-west-1", "i4i.4xlarge", True)]
    assert [item.name for item in client.items] == ["db-0", "db-1", "db-2", "loader-1"]


def test_an_unknown_rate_is_looked_up_again(rate_lookups):
    """An unknown rate may come from a transient failure, so the next instance of the type asks again."""
    facts = InstanceFacts("aws", "eu-west-1", UNPRICED_TYPE, False)
    assert cached_hourly_rate("aws", "eu-west-1", UNPRICED_TYPE, False).known is False
    assert cost_item_from_tags("db-1", {}, START, leaked=False, facts=facts) is None
    assert rate_lookups == [("aws", "eu-west-1", UNPRICED_TYPE, False)] * 2


@pytest.mark.parametrize(
    "cost_name,item_name",
    [
        pytest.param(None, "db-1", id="resource-name"),
        pytest.param("SCT (i-1111)", "SCT (i-1111)", id="own-cost-name"),
    ],
)
def test_the_scheduled_sweep_reports_cost_as_leaked(monkeypatch, cost_name, item_name):
    """update_argus_resource_status() in the scheduled sweep reports the terminated instance's cost as leaked.

    The cost item takes the resource name, unless the sweep gives it a name of its own.
    """
    client = _FakeArgus()
    terminated = []
    client.terminate_resource = lambda name, reason: terminated.append(name)
    monkeypatch.setattr(cloud_cleanup, "argus_client_factory", lambda: lambda test_id: client)
    tags = {"NodeType": "scylla-db", **price_tags(_rate(1.0))}
    cloud_cleanup.update_argus_resource_status("test-id", "db-1", "terminate", tags, START, cost_name=cost_name)
    assert [(i.name, i.leaked) for i in client.items] == [(item_name, True)]
    assert terminated == ["db-1"]


@pytest.mark.parametrize(
    "tags,name",
    [
        pytest.param({"Name": "db-1", "NodeType": "scylla-db"}, "db-1", id="sct-node"),
        pytest.param({"Name": "SCT"}, "SCT (i-1111)", id="not-an-sct-node"),
        pytest.param({"NodeType": "scylla-db"}, "i-1111", id="no-name"),
        pytest.param(None, "i-1111", id="no-tags"),
    ],
)
def test_an_ec2_cost_item_is_named_after_its_instance_id_unless_it_is_an_sct_node(tags, name):
    """An SCT node keeps its unique name; any other instance, such as an EKS worker named SCT, gets its id too."""
    assert aws_cost_item_name(tags, "i-1111") == name


def test_report_cost_items_drops_unpriced_items_and_sends_the_rest():
    """Unpriced (None) items are dropped; True is returned only when something was sent."""
    client = _FakeArgus()
    priced = instance_cost_item("db-1", "db", 1.0, None, START, ended_at=START)
    assert report_cost_items(client, [None, priced]) is True
    assert client.items == [priced]
    assert report_cost_items(client, [None]) is False


def test_report_cost_items_never_raises():
    """An Argus error in report_cost_items() is caught and reported as False."""
    client = _FakeArgus(error=ConnectionError("argus is down"))
    assert report_cost_items(client, [instance_cost_item("n", "db", 1.0, None, START, ended_at=START)]) is False


# --- a node prices and tags itself, and reports at teardown -----------------------------


def _node(backend="aws", instance_type="i4i.4xlarge", is_spot=True, add_tags=None):
    tagged = {}
    node = SimpleNamespace(
        parent_cluster=SimpleNamespace(params={"cluster_backend": backend}, node_type="scylla-db"),
        _instance_type=instance_type,
        vm_region="eu-west-1",
        is_spot=is_spot,
        name="db-node-1",
        hourly_rate=None,
        _created_at=datetime.now(tz=UTC) - timedelta(hours=2),
        log=logging.getLogger("test-node"),
        _add_tags=add_tags or tagged.update,
        tagged=tagged,
        _is_zero_token_node=False,
    )
    node._record_hourly_rate = partial(BaseNode._record_hourly_rate, node)
    return node


@pytest.fixture(name="priced_at")
def fixture_priced_at(monkeypatch):
    """Patch the cluster's get_hourly_rate() to return $0.5/h; yield the list of lookups made."""
    calls = []

    def fake_rate(cloud, region, instance_type, is_spot=False, catalog_only=False):
        calls.append((cloud, region, instance_type, is_spot))
        return _rate(0.5, is_spot=is_spot)

    monkeypatch.setattr("sdcm.cluster.get_hourly_rate", fake_rate)
    return calls


def test_a_node_is_priced_at_the_lifecycle_it_got_and_tagged(priced_at):
    """A node looks up its rate for its own lifecycle and tags itself with the price and tier."""
    node = _node(is_spot=False)
    BaseNode._record_hourly_rate(node)
    assert priced_at == [("aws", "eu-west-1", "i4i.4xlarge", False)]
    assert node.tagged == {PRICE_TAG: "500000", PRICING_TIER_TAG: "on-demand"}


@pytest.mark.parametrize("backend, instance_type", [("docker", "i4i.4xlarge"), ("aws", "N/A")])
def test_a_node_with_nothing_to_price_is_left_alone(priced_at, backend, instance_type):
    """A node on an unpriced backend or with no instance type skips the lookup and stays unpriced."""
    node = _node(backend=backend, instance_type=instance_type)
    BaseNode._record_hourly_rate(node)
    assert priced_at == []
    assert node.hourly_rate is None


def test_a_node_that_cannot_be_tagged_still_keeps_its_rate(priced_at):
    """A node keeps its hourly rate when tagging the instance fails."""

    def refuse(_tags):
        raise RuntimeError("tag namespace not defined")

    node = _node(add_tags=refuse)
    BaseNode._record_hourly_rate(node)
    assert node.hourly_rate.price_per_hour == 0.5


def test_teardown_reports_the_node_cost(priced_at):
    """At teardown a priced node reports its cost item to Argus."""
    node = _node()
    BaseNode._record_hourly_rate(node)
    client = _FakeArgus()
    BaseNode._report_cost_in_argus(node, client)
    [item] = client.items
    assert (item.name, item.category, item.pricing_tier, item.leaked) == ("db-node-1", "db_node", "spot", False)
    assert item.cost == pytest.approx(1.0, rel=1e-3)


def test_teardown_of_a_node_with_an_unknown_rate_sends_nothing(monkeypatch):
    """At teardown a node whose instance type has no price sends nothing to Argus."""
    monkeypatch.setattr("sdcm.cluster.get_hourly_rate", lambda *_args, **_kwargs: InstanceRate.unknown())
    client = _FakeArgus()
    BaseNode._report_cost_in_argus(_node(), client)
    assert client.items == []


def test_teardown_of_a_node_never_priced_prices_it_without_tagging(priced_at):
    """A node torn down before init() priced it still reports its cost, and leaves the dying instance untagged."""
    node = _node()
    client = _FakeArgus()
    BaseNode._report_cost_in_argus(node, client)
    assert priced_at == [("aws", "eu-west-1", "i4i.4xlarge", True)]
    assert node.tagged == {}
    [item] = client.items
    assert item.cost == pytest.approx(1.0, rel=1e-3)


def test_a_node_whose_setup_fails_is_already_priced_and_tagged(priced_at):
    """init() prices and tags the node before its first setup step, so a failed setup still leaves a price."""
    node = _node()
    node.logdir = None
    node.resolve_ip_addresses = lambda: None
    node.ssh_login_info = {"user": "centos"}

    def ssh_never_up():
        raise TimeoutError("SSH never came up")

    node._ssh_address = ssh_never_up
    with pytest.raises(TimeoutError):
        BaseNode.init(node)
    assert node.hourly_rate.price_per_hour == 0.5
    assert node.tagged == {PRICE_TAG: "500000", PRICING_TIER_TAG: "spot"}


def test_teardown_reports_a_zero_token_node_in_its_own_category(priced_at):
    """At teardown a zero-token node reports its cost under zero_db_node."""
    node = _node()
    node._is_zero_token_node = True
    BaseNode._record_hourly_rate(node)
    client = _FakeArgus()
    BaseNode._report_cost_in_argus(node, client)
    assert [i.category for i in client.items] == ["zero_db_node"]


# --- the instance details pricing depends on --------------------------------------------


def _oci_instance(shape, ocpus):
    return SimpleNamespace(
        id="ocid1.instance.oc1..test",
        display_name="db-node-1",
        region="iad",
        shape=shape,
        shape_config=SimpleNamespace(ocpus=ocpus),
        preemptible_instance_config=None,
        defined_tags={},
        image_id="ocid1.image.oc1..test",
        time_created=START,
    )


def test_an_oci_flex_node_is_typed_with_its_ocpu_count_so_it_can_be_priced():
    """The catalog keys Flex shapes as <shape>:<ocpus>; the bare shape name prices as unknown."""
    provider = SimpleNamespace(
        get_ip_address=lambda *_a, **_k: "10.0.0.1", get_private_dns_name=lambda _id: "", _region="us-ashburn-1"
    )
    vm = VirtualMachineProvider.convert_to_vm_instance(provider, _oci_instance("VM.Standard.E4.Flex", 16.0), None)
    assert vm.instance_type == "VM.Standard.E4.Flex:16"
    assert get_hourly_rate("oci", "us-ashburn-1", vm.instance_type).known


def test_a_fixed_oci_shape_keeps_its_name():
    """A fixed OCI shape keeps its bare name as the instance type."""
    provider = SimpleNamespace(
        get_ip_address=lambda *_a, **_k: "10.0.0.1", get_private_dns_name=lambda _id: "", _region="us-ashburn-1"
    )
    vm = VirtualMachineProvider.convert_to_vm_instance(provider, _oci_instance("BM.DenseIO.E4.128", 128.0), None)
    assert vm.instance_type == "BM.DenseIO.E4.128"


@pytest.mark.parametrize(
    "provisioning_model, preemptible, expected",
    [("SPOT", False, True), ("STANDARD", True, True), ("STANDARD", False, False)],
    ids=["spot-vm", "legacy-preemptible", "on-demand"],
)
def test_gce_spot_is_read_from_the_provisioning_model(provisioning_model, preemptible, expected):
    """SCT requests GCE spot through the provisioning model only, never the legacy flag."""
    node = SimpleNamespace(
        _instance=SimpleNamespace(
            scheduling=SimpleNamespace(provisioning_model=provisioning_model, preemptible=preemptible)
        )
    )
    assert GCENode.is_spot.fget(node) is expected


def test_the_scheduled_sweep_prices_an_untagged_instance_from_its_facts(monkeypatch, rate_lookups):
    """update_argus_resource_status() prices an instance without a price tag from its facts, as leaked."""
    client = _FakeArgus()
    client.terminate_resource = lambda name, reason: None
    monkeypatch.setattr(cloud_cleanup, "argus_client_factory", lambda: lambda test_id: client)
    facts = InstanceFacts("gce", "us-east1", "n2-highmem-8", True)
    cloud_cleanup.update_argus_resource_status(
        "test-id", "db-1", "terminate", {"NodeType": "scylla-db"}, datetime.now(tz=UTC) - timedelta(hours=2), facts
    )
    [item] = client.items
    assert (item.name, item.pricing_tier, item.leaked) == ("db-1", "spot", True)
    assert item.cost == pytest.approx(1.0, rel=1e-3)


# --- the provisioner reports what it terminates itself ------------------------------------


@pytest.fixture(name="provisioner_argus")
def fixture_provisioner_argus(monkeypatch):
    """Patch the Argus client the provisioner's cost report opens; yield the fake client and the opens."""
    client = _FakeArgus()
    opened = []

    def open_client(test_id):
        opened.append(test_id)
        return client

    monkeypatch.setattr("sdcm.utils.cost_reporting.init_argus_client", open_client)
    return client, opened


def test_the_provisioner_reports_the_instances_it_terminates_as_not_leaked(provisioner_argus):
    """The entries the provisioner describes are priced against its run, not leaked."""
    client, opened = provisioner_argus
    tags = {"NodeType": "scylla-db", **price_tags(_rate(1.0))}
    assert report_costs_before_termination("test-id", lambda: [("db-1", tags, START, None)]) is True
    assert opened == ["test-id"]
    assert [(item.name, item.leaked) for item in client.items] == [("db-1", False)]


def test_the_provisioner_report_never_raises_into_a_termination(provisioner_argus):
    """An error while describing the instances is logged; nothing is sent and nothing is raised."""
    client, opened = provisioner_argus

    def describe():
        raise RuntimeError("instance does not exist")

    assert report_costs_before_termination("test-id", describe) is False
    assert (opened, client.items) == ([], [])


@pytest.mark.parametrize(
    "test_id, entries",
    [pytest.param(None, [("db-1", {}, START, None)], id="no-test-id"), pytest.param("test-id", [], id="no-instance")],
)
def test_the_provisioner_report_opens_no_client_with_nothing_to_send(provisioner_argus, test_id, entries):
    """With no run to report to, or no instance to report, no Argus client is opened."""
    _, opened = provisioner_argus
    assert report_costs_before_termination(test_id, lambda: entries) is False
    assert opened == []
