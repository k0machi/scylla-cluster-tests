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
- Modify: `sdcm/utils/cost_reporting.py` (`cost_item_from_tags`, `report_costs_from_tags`)
- Modify: `sdcm/cluster_gce.py` (`GCENode.is_spot`)
- Modify: `sdcm/provision/gce/utils.py`
- Modify: `sdcm/provision/oci/virtual_machine_provider.py` (`VirtualMachineProvider.convert_to_vm_instance`)
- Test: `unit_tests/unit/test_cost_reporting.py`

**Internals:**
- `InstanceFacts` dataclass, as the spec states.
- A cached rate lookup: `functools.lru_cache` around `get_hourly_rate` from `sdcm/utils/cloud_catalog/cost.py`, keyed by cloud, region, type, and lifecycle.
- Fact builders in `sdcm/utils/cost_reporting.py`: `aws_instance_facts(region, instance)` for a `describe_instances` dict and a boto3 `Instance`; `gce_instance_facts(instance)`; `azure_vm_facts(v_m)` for an SDK `VirtualMachine`; `vm_instance_facts(cloud, vm_instance)` for a `VmInstance`; `oci_instance_facts(region, instance)`.
- `gce_is_spot(scheduling)` in `sdcm/provision/gce/utils.py`, used by `GCENode.is_spot` and `gce_instance_facts`.
- `oci_instance_type(instance)` and `oci_is_spot(instance)` in `sdcm/provision/oci/virtual_machine_provider.py`, used by `convert_to_vm_instance` and `oci_instance_facts`.
- `azure_vm_facts` uses `AzureProvisioner._get_pricing_model` from `sdcm/provision/azure/provisioner.py`.

- [ ] Write the failing tests: the tag wins over the facts; an untagged instance is priced from its facts; an unknown rate gives no item; the lookup runs once for many instances of one type; each fact builder reads its cloud object correctly; `report_costs_from_tags` takes 3-tuples and 4-tuples.
- [ ] Run them with `uv run sct.py unit-tests -t unit/test_cost_reporting.py` and confirm that the assertions fail.
- [ ] Write the smallest change that makes them pass.
- [ ] Run `uv run sct.py pre-commit`.

## Task 3 — `clean-resources` sends the facts

**Files:**
- Modify: `sdcm/utils/resources_cleanup.py` (`clean_instances_oci`, `clean_instances_aws`, `clean_instances_gce`, `clean_instances_azure`)
- Test: `unit_tests/unit/test_clean_cloud_resources_func.py`

- [ ] Write the failing tests: on each cloud, the cleanup of an untagged instance passes its facts to `report_costs_from_tags`.
- [ ] Confirm that they fail.
- [ ] Pass the facts at each `report_costs_from_tags` call. Keep the AWS and OCI skip of the instances that already terminate.
- [ ] Run `uv run sct.py pre-commit`.

## Task 4 — the cloud sweep sends the facts

**Files:**
- Modify: `utils/cloud_cleanup/__init__.py` (`update_argus_resource_status`)
- Modify: `utils/cloud_cleanup/aws/clean_aws.py`, `utils/cloud_cleanup/gce/clean_gce.py`, `utils/cloud_cleanup/azure/clean_azure.py`, `utils/cloud_cleanup/oci/clean_oci.py`
- Test: `unit_tests/unit/test_cost_reporting.py`

- [ ] Write the failing tests: `update_argus_resource_status` passes the facts through; each sweep builds them from the object it holds.
- [ ] Confirm that they fail.
- [ ] Add the `facts` parameter and pass it from each sweep. Update the docstring of `update_argus_resource_status`.
- [ ] Run `uv run sct.py pre-commit` and the unit tests that tasks 2 to 4 touch.
- [ ] Commit tasks 2 to 4: `feature(cost): price an untagged instance from its type and lifecycle`.

## Task 5 — the safety net in `finish-argus-test-run`

**Files:**
- Modify: `sdcm/utils/resources_cleanup.py` (`clean_cloud_resources`, `clean_resources_according_post_behavior`)
- Modify: `sct.py` (`finish_argus_test_run`)
- Test: `unit_tests/unit/test_clean_cloud_resources_func.py`, `unit_tests/unit/test_sct_finish_argus_test_run.py`

**Internals:**
- `report_costs_of_live_instances(params, client, logdir)`, as the spec states. It lists with `list_instances_aws` and `list_instances_gce` from `sdcm/utils/common.py`, `list_instances_azure` from `sdcm/utils/azure_utils.py`, and `list_instances_oci` from `sdcm/utils/oci_utils.py`, by `TestId`, for `cluster_backend` only.
- `aws_regions_to_clean(config)`: the region selection of `clean_cloud_resources`, with `fallback_to_next_region`, used by both.
- `node_types_to_clean(params, config, logdir)`: the post-behavior decision of `clean_resources_according_post_behavior`, used by both.

- [ ] Write the failing tests: only live instances are priced; the SCT runner is skipped; a NodeType that the post behavior destroys is leaked and a kept one is not; the net runs when the run had already finished; an error in the net does not stop the finalize or fail the command.
- [ ] Confirm that they fail.
- [ ] Extract the two helpers without a change of behavior, then add the net. Call it at the end of `finish_argus_test_run`, on both paths, in a `try`/`except` that logs.
- [ ] Run `uv run sct.py pre-commit`.
- [ ] Commit: `feature(cost): price the instances a run leaves alive when it finishes`.

## Task 6 — the provisioner reports what it terminates

**Files:**
- Modify: `sdcm/sct_provision/aws/layout.py` (`_cleanup_partial_provision`, `_cleanup_dc_region`)
- Modify: `sdcm/sct_provision/aws/cluster.py` (`_terminate_instances`)
- Modify: `sdcm/provision/gce/region_fallback.py` (`cleanup_region`)
- Test: `unit_tests/unit/provisioner/test_az_fallback.py`, `unit_tests/unit/provisioner/test_multi_dc_region_fallback.py`, `unit_tests/unit/provisioner/test_gce_region_fallback.py`, `unit_tests/unit/provisioner/test_gce_spot_last_resort.py`

**Internals:** a guarded Argus client for the provision process, as `resources_cleanup.init_argus_client` builds it. Move `init_argus_client` to `sdcm/utils/argus.py` when an import from `sdcm/sct_provision/` would close a cycle.

- [ ] Write the failing tests: each path sends the cost of its instances before it terminates them; an Argus error does not change the termination.
- [ ] Confirm that they fail.
- [ ] Report with `report_costs_from_tags(..., leaked=False)` and the facts of each instance, before each termination.
- [ ] Run `uv run sct.py pre-commit`.
- [ ] Commit: `feature(cost): report the instances the provisioner terminates itself`.

## Task 7 — documentation

**Files:**
- Modify: `docs/cost-estimation.md` (section "Actual cost in Argus")

- [ ] Describe the price from the instance facts, the safety net, and the provisioner reports. Keep "reports nothing" only for a type that has no price.
- [ ] Set the spec `Status` to `built` when the pull request merges.
- [ ] Commit: `docs(cost): describe how an untagged instance is priced`.

## Verification

- [ ] `uv run python -m pytest unit_tests/unit -n 8` passes.
- [ ] Staging, with `running-staging-jobs`, in `scylla-staging/alexey` only. Minicloud has no price, so it cannot prove this change.
  - [ ] An AWS longevity copy that is aborted during `Provision Resources` after the instances exist: the Argus staging Costs tab shows an item for each instance.
  - [ ] A copy whose cleanup is made to fail: the safety net reports the live instances as leaked.
  - [ ] One normal short run: the cost items are the same as before the change.
- [ ] Record the results in the `Testing` section of the pull request.
