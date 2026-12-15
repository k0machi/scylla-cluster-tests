# Send the actual cost of every instance a run pays for

**Jira:** SCT-1377

## Problem

SCT sends two cost figures to Argus. The pipeline sends an estimate before it
provisions anything. Each instance sends a cost item when it goes away. Argus
adds the cost items to get the actual cost of the run.

Many instances never send a cost item. SCT can price an instance only from
its price tag, and SCT writes that tag late, in the test process. These
instances send nothing:

1. A node that fails during its setup. SCT priced a node at the end of
   `BaseNode.init()`. A failed setup terminates the node before that point.
2. An instance from a pipeline whose `Provision Resources` stage fails.
   `hydra provision-resources` creates the instances in its own process, and
   that process writes no price tag. The `clean-resources` stage then
   terminates instances that have no tag, and sends nothing.
3. An instance from a test that fails before it creates its node objects.
   The cause is the same as in item 2.
4. An instance that the cleanup stage fails to terminate. Only the scheduled
   cloud sweep reports it later, and the sweep also prices from the tag only.
5. An instance that the provisioner terminates itself, after a capacity error
   or during an availability zone or region fallback.

Until ARGUS-253, Argus copied the estimate into the actual cost when a run sent
no cost item. A run that failed in a few minutes then showed the full estimate
as its spend. Argus no longer does this, so the run now shows no actual cost
at all, but the instances of the run still cost money.

## Who it affects

- Every pipeline that provisions cloud instances on AWS, GCE, Azure, or OCI.
  The largest gap is in the pipelines that fail in `Provision Resources`, or
  that a user aborts while the instances start.
- The QA and management readers of the Argus Costs tab and Cost Explorer.
  The figures under-count the spend of failed runs, and the readers cannot see
  which runs are incomplete.

## Evidence

SCT-1377, description:

> The cost reporter currently reports estimated cost very early in the run, but if a test fails immediately after the estimated cost is now kept in argus, which can create a big discrepancy - an estimated cost of 900 USD for a 5 day run can be applied to a run that only lasted 2 minutes total and no resources were provisioned, leading to phantom spend.

SCT-1377, comment:

> FYI - you can check staging argus Costs tab for the manifestation of this issue - top runs contain entries that are 3m long and "spent" 800 USD.

Argus commit `a3c0aea3`, `fix(run-cost): stop taking the estimate as the actual cost` (ARGUS-253):

> The finalize copied the estimate into actual_cost when a run reported no
> cost item, so a run that failed before provisioning read as a full-cost run.
> The actual cost now comes from the cost items alone and stays null without
> them, for a complete and a partial estimate alike.

`sdcm/utils/cost_reporting.py`, `cost_item_from_tags()`:

> Cleanup sees only the live cloud instance, so the price must already be on it. An instance
> created before price tags existed, or one that could not be priced, yields None.

Only `sdcm/cluster.py` calls `price_tags()`. No code in `sdcm/sct_provision/`
or `sdcm/provision/` writes a price tag.

## Definition of done

- Each cloud instance that a run creates sends one cost item to the Argus run,
  when SCT, the cleanup stage, or the provisioner terminates it. This includes
  an instance whose node setup failed, and an instance from a failed
  `Provision Resources` stage.
- An instance that has no price tag sends a cost item when its instance type
  has a known price for its region and its lifecycle (spot or on-demand).
- An instance that is still alive when the run finishes sends its cost up to
  that time, not leaked. In SCT, leaked means only what the scheduled cloud
  sweep finds.
- An unknown price still sends nothing. SCT never sends a zero for an unknown
  cost.
- A failure of the cost report never changes the result of a termination, of
  the cleanup, of the provisioning, or of the run.
- A staging pipeline that is aborted during `Provision Resources` shows a cost
  item for each instance it created, on the Argus Costs tab.

## Out of scope

- The cost of the SCT runner instance itself.
- The cost of resources that are not instances: disks, IP addresses, load
  balancers, and managed Kubernetes or Scylla Cloud clusters.
- The Argus rows that hold a copied estimate from before ARGUS-253. Their
  clean-up is an Argus change.
- The accuracy of the prices: the catalog, the spot price averages, and the
  negotiated discounts.
