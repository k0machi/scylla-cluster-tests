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

"""What the cloud says about an instance: its type, its region and its lifecycle.

That is enough to price an instance that carries no price tag. Each builder reads the object a
cloud API returns by duck typing, so this module imports no cloud SDK: `sct.py` and the cost
reporting import it, and must stay cheap to import. The node classes and the providers read the
lifecycle through the same rules, so a node and its cleanup cannot disagree on it.

The `*_facts` builders never raise: a cleanup calls them right after deleting an instance, and
a cost report must never stop a deletion.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import Any

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class InstanceFacts:
    """What the cloud says about an instance: enough to price it without a price tag."""

    cloud: str
    region: str
    instance_type: str | None
    is_spot: bool


def never_raises(builder: Callable[..., InstanceFacts]) -> Callable[..., InstanceFacts | None]:
    """Make a facts builder answer None, with a warning, for an object it cannot read."""

    @wraps(builder)
    def wrapper(*args: Any, **kwargs: Any) -> InstanceFacts | None:
        try:
            return builder(*args, **kwargs)
        except Exception:  # noqa: BLE001 - the cost report is advisory
            LOGGER.warning("Could not read the type and lifecycle of an instance to price it", exc_info=True)
            return None

    return wrapper


def aws_is_spot(instance_lifecycle: str | None) -> bool:
    """Whether an EC2 `InstanceLifecycle` is spot. EC2 leaves it unset for an on-demand instance."""
    return bool(instance_lifecycle and "spot" in instance_lifecycle.lower())


def gce_is_spot(scheduling: Any) -> bool:
    """Whether a GCE instance's scheduling is spot.

    SCT requests spot through the provisioning model; `preemptible` is only the legacy flag.
    """
    return getattr(scheduling, "provisioning_model", None) == "SPOT" or bool(getattr(scheduling, "preemptible", False))


def azure_is_spot(priority: Any) -> bool:
    """Whether an Azure VM priority is spot. `Low` is the old name of `Spot`; unset or unknown is `Regular`.

    Takes the string or the SDK's `VirtualMachinePriorityTypes` member; the SDK compares them case-insensitively.
    """
    return str(getattr(priority, "value", priority) or "").lower() in ("spot", "low")


def oci_is_spot(instance: Any) -> bool:
    """Whether an OCI instance is preemptible, OCI's spot."""
    return bool(getattr(instance, "preemptible_instance_config", None))


def oci_instance_type(instance: Any) -> str:
    """The OCI shape, with the OCPU count of a Flex shape, as `oci_instance_type_*` and the catalog spell it.

    A Flex shape is sized at launch, so the bare shape name says nothing about its size.
    """
    instance_type = instance.shape
    shape_config = getattr(instance, "shape_config", None)
    if shape_config and shape_config.ocpus and "Flex" in instance_type:
        instance_type = f"{instance_type}:{int(shape_config.ocpus)}"
    return instance_type


@never_raises
def aws_instance_facts(region: str, instance: dict) -> InstanceFacts:
    """Facts of an EC2 instance as `describe_instances` lists it. A boto3 `Instance` goes to `aws_resource_facts`."""
    return InstanceFacts(
        cloud="aws",
        region=region,
        instance_type=instance.get("InstanceType"),
        is_spot=aws_is_spot(instance.get("InstanceLifecycle")),
    )


@never_raises
def aws_resource_facts(instance: Any) -> InstanceFacts:
    """Facts of a boto3 `Instance` resource, in the region of the client that loaded it."""
    return InstanceFacts(
        cloud="aws",
        region=instance.meta.client.meta.region_name,
        instance_type=instance.instance_type,
        is_spot=aws_is_spot(instance.instance_lifecycle),
    )


@never_raises
def gce_instance_facts(instance: Any) -> InstanceFacts:
    """Facts of a GCE `Instance`. Its zone and machine type are URLs, or their last segment."""
    zone = str(instance.zone).rsplit("/", 1)[-1]
    return InstanceFacts(
        cloud="gce",
        region=zone.rsplit("-", 1)[0],
        instance_type=str(instance.machine_type).rsplit("/", 1)[-1] or None,
        is_spot=gce_is_spot(instance.scheduling),
    )


@never_raises
def azure_vm_facts(v_m: Any) -> InstanceFacts:
    """Facts of an Azure SDK `VirtualMachine`."""
    hardware_profile = getattr(v_m, "hardware_profile", None)
    return InstanceFacts(
        cloud="azure",
        region=v_m.location,
        instance_type=getattr(hardware_profile, "vm_size", None),
        is_spot=azure_is_spot(v_m.priority),
    )


@never_raises
def oci_instance_facts(region: str, instance: Any) -> InstanceFacts:
    """Facts of an OCI `Instance`."""
    return InstanceFacts(
        cloud="oci", region=region, instance_type=oci_instance_type(instance), is_spot=oci_is_spot(instance)
    )


@never_raises
def vm_instance_facts(cloud: str, vm_instance: Any) -> InstanceFacts:
    """Facts of a `VmInstance`, which a provisioner builds with the lifecycle it actually got."""
    return InstanceFacts(
        cloud=cloud,
        region=vm_instance.region,
        instance_type=vm_instance.instance_type,
        is_spot=vm_instance.pricing_model.is_spot(),
    )
