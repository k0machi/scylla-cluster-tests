# Send the actual cost of every instance a run pays for

**Jira:** SCT-1377

**Status:** draft

## Overview

Each process that terminates an instance now prices it from the price tag
when the tag exists, and otherwise from what the cloud says about the
instance: its type, its region, and its lifecycle (spot or on-demand). The
processes are the test, the `clean-resources` stage, the scheduled cloud
sweep, and the provisioner. A node prices itself before its first setup step,
so a failed setup still sends its cost. The `finish-argus-test-run` stage
adds a safety net: it prices the instances of the run that are still alive.

## Constraints

- The cost report is advisory. It never raises into a termination, a cleanup,
  a provisioning, or the finalize of a run.
- The price tag stays the first source. It holds the price at creation time,
  and the cleanup and the sweep already read it.
- The safety net must not delay the finalize. The `Finish Argus Test Run`
  stage has a 5-minute timeout.
- The safety net sees only live instances. After `clean-resources`, GCE and
  Azure no longer list the deleted instances, so the cleanup is the last
  point where those instances can be priced.

## Design

```mermaid
sequenceDiagram
    participant P as Provisioner
    participant T as Test
    participant C as clean-resources
    participant F as finish-argus-test-run
    participant S as Cloud sweep
    participant A as Argus
    P->>P: create instances (no price tag)
    P-->>A: cost of partial instances it terminates
    T->>T: node.init(): price and tag first
    T-->>A: cost of each node it terminates
    C->>C: price each instance: tag, else instance facts
    C-->>A: cost of each instance it terminates
    F->>F: list live instances of the run
    F-->>A: cost so far (not leaked)
    S-->>A: cost of each instance it ends (leaked), tag else facts
```

The price of one instance:

```mermaid
flowchart TD
    I[Instance to price] --> T{Price tag?}
    T -- yes --> R[Tag price and tier]
    T -- no --> F{Facts known?}
    F -- no --> N[No cost item]
    F -- yes --> L[Rate lookup: cloud, region, type, lifecycle]
    L --> K{Rate known?}
    K -- no --> N
    K -- yes --> R
    R --> C[Cost item: price x hours since launch]
```

The safety net runs after the status and the finalize of the run, and also
when the run had already finished. Argus keys each cost item by its name, so
a later report of the same instance replaces the earlier one.

| Condition | Behavior |
|---|---|
| The instance has no price tag and its type has no price | Send no cost item for it |
| The rate lookup fails | `get_hourly_rate` returns an unknown rate; send no cost item |
| An instance is alive at finish, whatever its post behavior | Send its cost so far, not leaked. Log a warning, or info when its post behavior is `keep` or `keep-on-failure` |
| An Azure resource group is being deleted at finish | Skip its VMs: the cleanup has sent their cost |
| A live instance at finish is the SCT runner | Skip it |
| Argus or the cloud API fails during the safety net | Log a warning; the stage result does not change |
| The provisioner terminates its own partial instances | Send their cost first, named after the instance id (AWS) or the zone (GCE); a failure of the report does not stop the termination |
| An EC2 instance has no `NodeType` tag, as an EKS worker | Name its cost item after its instance id too, in every report |

## Contracts

### Inputs

The facts of an instance, as each cloud API gives them:

```
AWS    describe_instances / boto3 Instance: InstanceType, InstanceLifecycle ("spot" or absent), region of the client
GCE    Instance: machine_type, zone, scheduling.provisioning_model ("SPOT"), scheduling.preemptible
Azure  VirtualMachine: hardware_profile.vm_size, location, priority ("Spot", "Low", "Regular")
OCI    Instance: shape, shape_config.ocpus, preemptible_instance_config, region of the client
```

An OCI Flex shape is priced as `<shape>:<ocpus>`, as the instance catalog
and `oci_instance_type_*` spell it.

### Outputs

The Argus cost item does not change: `CostItem(name, category, cost,
pricing_tier, leaked)`. More instances send it.

### Module API

`sdcm/utils/instance_facts.py`, a new module with no cloud SDK import. Each
`*_facts` builder reads one cloud's object and returns None, with a warning,
for an object it cannot read:

```python
@dataclass(frozen=True)
class InstanceFacts:
    """What the cloud says about an instance: enough to price it without a price tag."""
    cloud: str
    region: str
    instance_type: str | None
    is_spot: bool


def aws_instance_facts(region: str, instance: dict) -> InstanceFacts | None: ...
def aws_resource_facts(instance: Any) -> InstanceFacts | None: ...
def gce_instance_facts(instance: Any) -> InstanceFacts | None: ...
def azure_vm_facts(v_m: Any) -> InstanceFacts | None: ...
def oci_instance_facts(region: str, instance: Any) -> InstanceFacts | None: ...
def vm_instance_facts(cloud: str, vm_instance: Any) -> InstanceFacts | None: ...
```

`sdcm/utils/cost_reporting.py`:

```python
def cost_item_from_tags(
    name: str,
    tags: dict[str, str] | None,
    started_at: datetime | str | None,
    leaked: bool,
    facts: InstanceFacts | None = None,
) -> CostItem | None: ...


def report_costs_from_tags(
    client: ArgusSCTClient,
    instances: Iterable[tuple[str, dict[str, str] | None, datetime | str | None]
                        | tuple[str, dict[str, str] | None, datetime | str | None, InstanceFacts | None]],
    leaked: bool,
) -> bool: ...


def report_costs_before_termination(
    test_id: str | None,
    describe: Callable[[], Iterable[tuple[str, dict[str, str] | None, datetime | str | None, InstanceFacts | None]]],
) -> bool:
    """Send the cost of instances the provisioner is about to terminate, not leaked. Never raises."""
```

`sdcm/utils/resources_cleanup.py`:

```python
def report_costs_of_live_instances(config: SCTConfiguration, client: ArgusSCTClient) -> bool:
    """Send the cost so far of each live instance of the run. Never raises."""
```

`utils/cloud_cleanup/__init__.py`:

```python
def update_argus_resource_status(
    test_id: str,
    resource_name: str,
    action: Literal["terminate", "stop"],
    tags: dict | None = None,
    launch_time: datetime | str | None = None,
    facts: InstanceFacts | None = None,
): ...
```

## Risks

| Risk | Response |
|---|---|
| A rate lookup for each untagged instance slows the cleanup | Cache the lookup by cloud, region, type, and lifecycle for the process |
| A live AWS spot price differs from the price at creation | The tag still wins when it exists; the fallback is for untagged instances only |
| The safety net lists many regions and hits the 5-minute timeout | List only the regions of the run; run it after the finalize |
| A stopped instance that the sweep terminates later is priced over its whole life | Unchanged from today; the sweep already does this |

## Deferred work

None

## Decisions

- Price in `clean-resources`, because it is the last point where GCE and Azure still list an instance. (spec)
- Add the safety net in `finish-argus-test-run` for the instances that the cleanup left alive. (spec)
- An instance that the safety net finds alive is not leaked, because in SCT leaked means only what the scheduled sweep finds. (review)
- Report the instances that the provisioner terminates itself. (spec)
- Ship the change as one pull request. (spec)
- The facts builders live in a module with no cloud SDK import, because `sct.py` and the cost reporting must stay cheap to import. The node classes and the providers read the lifecycle through the same rules. (build)
- A facts builder never raises, because a cleanup calls it right after a deletion. (build)
- `init_argus_client` moves to `sdcm/utils/argus.py`, so the provisioner opens a guarded Argus client without importing the cleanup module. (build)
- The abandoned-region sweep of AWS reports only the instances that do not terminate yet, because the others sent their cost when they were terminated. (build)
- A cost item for an instance the provisioner gives up on carries the instance id (AWS) or the abandoned zone (GCE), because a zone or region fallback re-creates the nodes under the same names and Argus keys cost items by name. (review)
- A cost item for an EC2 instance without a `NodeType` tag carries the instance id, because all the EKS workers of a run have the name `SCT`. (review)
