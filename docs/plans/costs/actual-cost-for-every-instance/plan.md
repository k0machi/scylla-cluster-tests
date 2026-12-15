# Send the actual cost of every instance a run pays for — plan

**Spec:** `docs/plans/costs/actual-cost-for-every-instance/spec.md`

A decision during the build that changes what the spec states updates the
spec in the same commit. A line in its `Decisions` section records the
decision when the Design section does not state the reason.

## Rules

- One pull request. One commit for each task, except tasks 2 to 4, which are
  one logical change and go in one commit. The standard is
  `docs/standards/global/commits-and-pull-requests.md`.
- Follow `docs/standards/python/coding-style.md`: imports at the top, the
  module `LOGGER`, lazy logging arguments, Google style docstrings.
- Follow `docs/standards/testing/unit-tests.md`: top-level pytest functions,
  plain asserts, a test for each new path and for each bug fix.
- A cost report never raises. Each new call site catches and logs, as
  `report_cost_items` and `report_costs_from_tags` do now.
- `sdcm/utils/cost_reporting.py` imports no cloud SDK. The fact builders
  take the cloud objects by duck typing.
- Backends: AWS, GCE, Azure, OCI. Docker, K8S and baremetal have no price
  and must not change. Ask for the provision labels of the four clouds on the
  pull request.

## Task 1 — a node prices itself before its setup

**Files:**
- Modify: `sdcm/cluster.py` (`BaseNode.init`, `BaseNode._record_hourly_rate`, `BaseNode._report_cost_in_argus`)
- Test: `unit_tests/unit/test_cost_reporting.py`, `unit_tests/unit/test_cluster_baremetal.py`

**Internals:** `BaseNode._record_hourly_rate(tag_instance: bool = True)`.

- [x] Write the failing tests: a node whose setup fails is already priced and tagged; a node torn down before it was priced is priced without a tag.
- [x] Confirm that both tests fail on the code before the change.
- [x] Call `_record_hourly_rate()` at the start of `BaseNode.init()`; price an unpriced node in `_report_cost_in_argus()` with `tag_instance=False`.
- [x] Stub `_record_hourly_rate` in the baremetal init-order test.
- [x] Run the unit tests and the pre-commit checks.
- [x] Commit: `fix(cost): price a node before its setup can fail`.

## Task 2 — price an instance from its facts

**Files:**
- Create: `sdcm/utils/instance_facts.py`
- Modify: `sdcm/utils/cost_reporting.py` (`cost_item_from_tags`, `report_costs_from_tags`)
- Modify: `sdcm/cluster_aws.py` (`AWSNode.is_spot`), `sdcm/cluster_gce.py` (`GCENode.is_spot`)
- Modify: `sdcm/provision/oci/virtual_machine_provider.py` (`VirtualMachineProvider.convert_to_vm_instance`)
- Modify: `sdcm/provision/azure/provisioner.py` (`AzureProvisioner._get_pricing_model`)
- Test: `unit_tests/unit/test_cost_reporting.py`, `unit_tests/unit/test_instance_facts.py`

**Internals:**
- `sdcm/utils/instance_facts.py`: `InstanceFacts`, the builders that the spec lists, the `never_raises` decorator on them, and the lifecycle rules `aws_is_spot`, `gce_is_spot`, `azure_is_spot`, `oci_is_spot`, and `oci_instance_type`. The node classes and the providers use these rules instead of their own copies.
- `cost_reporting.cached_hourly_rate`: `get_hourly_rate` from `sdcm/utils/cloud_catalog/cost.py`, cached in `KNOWN_RATES` by cloud, region, type, and lifecycle. Only a known rate is kept. An autouse fixture in `unit_tests/unit/conftest.py` clears the cache around each test.
- `cost_reporting.aws_cost_item_name(tags, instance_id)`: the name of an EC2 cost item. An instance without `NodeType`, such as an EKS worker, gets its instance id too.
- `cost_reporting.rate_from_facts(facts)`: the rate of an untagged instance, or None.

- [x] Write the failing tests: the tag wins over the facts; an untagged instance is priced from its facts; an unknown rate gives no item; the lookup runs once for many instances of one type; each fact builder reads its cloud object correctly; `report_costs_from_tags` takes 4-tuples.
- [x] Run them with `uv run sct.py unit-tests -t unit/test_cost_reporting.py` and confirm that the assertions fail.
- [x] Write the smallest change that makes them pass.
- [x] Run `uv run sct.py pre-commit`.

## Task 3 — `clean-resources` sends the facts

**Files:**
- Modify: `sdcm/utils/resources_cleanup.py` (`clean_instances_oci`, `clean_instances_aws`, `clean_instances_gce`, `clean_instances_azure`)
- Test: `unit_tests/unit/test_clean_cloud_resources_func.py`

- [x] Write the failing tests: on each cloud, the cleanup of an untagged instance passes its facts to `report_costs_from_tags`.
- [x] Confirm that they fail.
- [x] Pass the facts at each `report_costs_from_tags` call. Keep the AWS and OCI skip of the instances that already terminate.
- [x] Run `uv run sct.py pre-commit`.

## Task 4 — the cloud sweep sends the facts

**Files:**
- Modify: `utils/cloud_cleanup/__init__.py` (`update_argus_resource_status`)
- Modify: `utils/cloud_cleanup/aws/clean_aws.py`, `utils/cloud_cleanup/gce/clean_gce.py`, `utils/cloud_cleanup/azure/clean_azure.py`, `utils/cloud_cleanup/oci/clean_oci.py`
- Test: `unit_tests/unit/test_cost_reporting.py`, `unit_tests/unit/test_cloud_cleanup_instance_facts.py`

- [x] Write the failing tests: `update_argus_resource_status` passes the facts through; each sweep builds them from the object it holds.
- [x] Confirm that they fail.
- [x] Add the `facts` parameter and pass it from each sweep. Update the docstring of `update_argus_resource_status`.
- [x] Run `uv run sct.py pre-commit` and the unit tests that tasks 2 to 4 touch.
- [x] Commit tasks 2 to 4: `feature(cost): price an untagged instance from its type and lifecycle`.

## Task 5 — the safety net in `finish-argus-test-run`

**Files:**
- Modify: `sdcm/utils/resources_cleanup.py` (`clean_cloud_resources`, `clean_resources_according_post_behavior`)
- Modify: `sct.py` (`finish_argus_test_run`)
- Test: `unit_tests/unit/test_live_instance_costs.py`, `unit_tests/unit/test_sct_finish_argus_test_run.py`

**Internals:**
- `report_costs_of_live_instances(config, client)`, as the spec states, with one lister for each cloud: `live_instances_aws`, `live_instances_gce`, `live_instances_azure`, `live_instances_oci`. Azure lists through `AzureProvisioner.discover_regions`, as its cleanup does. It lists with `list_instances_aws` and `list_instances_gce` from `sdcm/utils/common.py`, `list_instances_azure` from `sdcm/utils/azure_utils.py`, and `list_instances_oci` from `sdcm/utils/oci_utils.py`, by `TestId`, for `cluster_backend` only.
- `aws_regions_to_clean(config)` and `gce_projects_to_clean(config)`: the region and project selection of `clean_cloud_resources`, with `fallback_to_next_region`, used by both.

- [x] Write the failing tests: only live instances are priced; the SCT runner is skipped; every live instance is not leaked; the VMs of an Azure resource group being deleted are skipped; the net runs when the run had already finished; an error in the net does not stop the finalize or fail the command.
- [x] Confirm that they fail.
- [x] Extract the two helpers without a change of behavior, then add the net. Call it at the end of `finish_argus_test_run`, on both paths, in a `try`/`except` that logs.
- [x] Run `uv run sct.py pre-commit`.
- [x] Commit: `feature(cost): price the instances a run leaves alive when it finishes`.

## Task 6 — the provisioner reports what it terminates

**Files:**
- Modify: `sdcm/utils/cost_reporting.py` (`report_costs_before_termination`)
- Modify: `sdcm/utils/argus.py`, `sdcm/utils/resources_cleanup.py` (move `init_argus_client`)
- Modify: `sdcm/provision/aws/utils.py` (`terminate_stray_test_instances`)
- Modify: `sdcm/sct_provision/aws/layout.py` (`_cleanup_partial_provision`, `_cleanup_dc_region`)
- Modify: `sdcm/sct_provision/aws/cluster.py` (`_terminate_instances`)
- Modify: `sdcm/provision/gce/region_fallback.py` (`cleanup_region`)
- Test: `unit_tests/unit/test_cost_reporting.py`, `unit_tests/unit/provisioner/test_az_fallback.py`, `unit_tests/unit/provisioner/test_gce_region_fallback.py`

**Internals:** `ec2_instance_cost_entries(instances)` and `ec2_description_cost_entries(region, descriptions, with_instance_id)` in `sdcm/provision/aws/utils.py`: the cost entries of boto3 instances and of `describe_instances` dicts. The provisioner names its entries after the instance id (AWS) or the abandoned zone (GCE); `live_instances_aws` reuses `ec2_description_cost_entries` with the names of `aws_cost_item_name`. `init_argus_client` moves to `sdcm/utils/argus.py`; `resources_cleanup` imports it from there, so its callers and patches do not change.

- [x] Write the failing tests: each path sends the cost of its instances before it terminates them; the AWS stray sweep skips the instances that already terminate and the SCT runner; an error while describing the instances sends nothing and raises nothing.
- [x] Confirm that they fail.
- [x] Report with `report_costs_before_termination(test_id, describe)` before each termination.
- [x] Run `uv run sct.py pre-commit`.
- [x] Commit: `feature(cost): report the instances the provisioner terminates itself`.

## Task 7 — documentation

**Files:**
- Modify: `docs/cost-estimation.md` (section "Actual cost in Argus")

- [x] Describe the price from the instance facts, the safety net, and the provisioner reports. Keep "reports nothing" only for a type that has no price.
- [ ] Set the spec `Status` to `built` when the pull request merges.
- [x] Commit: `docs(cost): describe how an untagged instance is priced`.

## Verification

- [x] `uv run python -m pytest unit_tests/unit -n 8` passes.
- [x] Staging, with `running-staging-jobs`, in `scylla-staging/alexey` only. Minicloud has no price, so it cannot prove this change.
  - [x] An AWS longevity copy that fails right after `Provision Resources`, before any test code runs: the Argus Costs tab shows an item for each instance.
  - [ ] A copy whose cleanup is made to fail: the safety net reports the live instances, not leaked. Not run: the unit tests cover the net, and the two runs above prove the pricing it uses.
  - [x] One normal short run: each instance has a cost item.
- [x] Record the results in the `Testing` section of the pull request.
