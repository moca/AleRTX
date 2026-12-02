# v2: interruptible Capacity Reservations and the vCPU quota maths

← [README](../../README.md) · [Docs index](../README.md)

2026-11-28. Docs only, no AWS calls. This is v1 leftover 10 (`docs/research/v1-leftovers-triage.md`, Q16 in `docs/history/v2-grilling-notes.md`): "Quota math ignores interruptible reservations." All sources were retrieved on 2026-11-28 and are AWS first-party: the EC2 User Guide, the EC2 API Reference, the botocore EC2 service model shipped in this repo's `.venv` (botocore 1.44.9), one What's New post, and one AWS Compute Blog post. Quotes are verbatim. **UNVERIFIED** marks anything that AWS does not state outright.

## Sources

| Key | Page |
|---|---|
| [ICR] | Interruptible Capacity Reservations, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/interruptible-capacity-reservations.html |
| [OWN] | Interruptible Capacity Reservations for capacity owners, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-owner-procedures.html |
| [CON] | Interruptible Capacity Reservations for capacity consumers, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-consumer-procedures.html |
| [MON] | Monitor interruptible Capacity Reservations with EventBridge and CloudTrail, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/monitor-interruptible-cr.html |
| [SHR] | Shared Capacity Reservations, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservation-sharing.html |
| [ODCR] | Reserve compute capacity with EC2 On-Demand Capacity Reservations, https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-capacity-reservations.html |
| [ODQ] | Purchasing On-Demand Instances (On-Demand Instance quotas), https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-on-demand-instances.html |
| [API-CR] | CapacityReservation data type, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CapacityReservation.html |
| [API-ICA] | InterruptibleCapacityAllocation, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InterruptibleCapacityAllocation.html |
| [API-II] | InterruptionInfo, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InterruptionInfo.html |
| [API-DCR] | DescribeCapacityReservations, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_DescribeCapacityReservations.html |
| [API-CCR] | CreateCapacityReservation, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CreateCapacityReservation.html |
| [API-CICRA] | CreateInterruptibleCapacityReservationAllocation, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_CreateInterruptibleCapacityReservationAllocation.html |
| [API-UICRA] | UpdateInterruptibleCapacityReservationAllocation, https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_UpdateInterruptibleCapacityReservationAllocation.html |
| [MODEL] | botocore `data/ec2/2016-11-15/service-2.json` (botocore 1.44.9 in `.venv`; the same in AWS CLI 2.40.4) |
| [BLOG] | AWS Compute Blog, "Optimize unused capacity with Amazon EC2 interruptible capacity reservations", https://aws.amazon.com/blogs/compute/optimize-unused-capacity-with-amazon-ec2-interruptible-capacity-reservations/ |
| [WN-GRP] | What's New 2026-08, https://aws.amazon.com/about-aws/whats-new/2026/08/capacity-reservation-resource-groups-ec2/ |

## How the feature works (the facts the answers depend on)

- **The interruptible reservation is a second reservation in the owner's account, carved out of the source reservation.** [ICR]: "When you create the interruptible reservation, we transfer these instances from your source reservation to the new interruptible reservation within your account." "After creating an interruptible reservation, you can share it with additional AWS accounts or your AWS organization using AWS Resource Access Manager (RAM)."
- **The source reservation's count goes down by the amount allocated.** [BLOG]: "This configuration withdraws 60 instances from their original reservation and creates a new ODCR with interruptible configuration. The original reservation now shows 40 instances, and the new interruptible reservation shows 60." [MON] lists the CloudTrail event "`CapacityReservationModified` — When we modify the source reservation for allocation". The reclamation event's detail includes `"TotalInstanceCount": "current total count in the source"` and `"ReclaimedInstanceCount": "count of instances added to the source"`.
- **Billing is split the same way.** [ICR]: "When you create an interruptible reservation, you're billed for it as an independent new reservation. This splits your billing:" followed by the list
  - "Source reservation: You're billed for total capacity minus allocated capacity"
  - "Interruptible reservation: You're billed for the allocated capacity"
- **Only unused capacity of an open-ended, active source can be allocated.** [OWN]: "Your Capacity Reservation must be in active state with no end date set." "You can only allocate available instances (also called unused capacity)." "You can create only one interruptible allocation per source Capacity Reservation."
- **Reclaiming returns the capacity to the source.** [ICR]: "when you reclaim your capacity, any running consumer instances are terminated, and the capacity is restored to your original source reservation." [OWN]: "Your allocation status changes from **updating** to **active** when complete."
- **A retained interruptible reservation can sit at zero.** [OWN]: "If you expect to share capacity again later, you can configure the interruptible reservation to remain active at zero instances." [API-ICA] `zeroSizePreference`: "A value of `retain` keeps the interruptible Capacity Reservation active at zero capacity so that you can allocate instances to it again later."
- **Consumers launch with a new market type, and the instances get a new lifecycle.** [CON] `run-instances ... --instance-market-options '{"MarketType": "interruptible-capacity-reservation"}'`. [BLOG]: "The instances appear on the Amazon EC2 console with their instance lifecycle as `interruptible-capacity-reservation`". [MODEL] `InstanceLifecycleType` enum: `spot`, `scheduled`, `capacity-block`, `interruptible-capacity-reservation`.
- **Sharing is within the organization.** [OWN]: "You can share interruptible reservations only within your AWS organization using AWS Resource Access Manager (RAM)." Consumers can also be in the owner's own account. [ICR]: "make unused capacity temporarily available for other workloads within your account".

## General rule: regular ODCRs count in full, used or not

- [ODQ]: "Capacity Reservations count toward your On-Demand Instance quotas, even if they are unused."
- [ODCR] Quotas: "The number of instances for which you are allowed to reserve capacity is based on your account's On-Demand Instance quota. You can reserve capacity for as many instances as that quota allows, minus the number of instances that are already running. Capacity Reservations in the `assessing`, `scheduled`, `pending` , `active`, and `delayed` state count towards your On-Demand Instance quota."
- [ODCR] Limitations: "Active and unused Capacity Reservations count toward your On-Demand Instance limits."
- [ODQ]: "On-Demand Instance quotas are managed in terms of the *number of virtual central processing units (vCPUs)* that your running On-Demand Instances are using, regardless of the instance type. Each quota type specifies the maximum number of vCPUs for one or more instance families."
- [SHR] Instance limits (all shared reservations): "All Capacity Reservation usage counts toward the Capacity Reservation owner's On-Demand Instance limits. This includes:" followed by the list
  - "Unused reserved capacity"
  - "Usage by instances owned by the Capacity Reservation owner"
  - "Usage by instances owned by consumers"

  and then: "Instances launched into the shared capacity by consumers count towards the Capacity Reservation owner's On-Demand Instance limit. Consumers' instance limits are a sum of their own On-Demand Instance limits and the capacity available in the shared Capacity Reservations to which they have access."

So a regular ODCR counts at its full `TotalInstanceCount`, used or not, against the owner's family quota (for example L-417A185B P, L-DB2E81BA G and VT, L-1216C47A Standard). This is what `src/alertx/quota.py` already assumes.

## (a) Whose quota does an interruptible reservation's capacity count against?

**The owner's, by the general rules. No AWS page says so for interruptible reservations specifically.**

- The interruptible reservation is a Capacity Reservation in the owner's account ([ICR], quoted above). [ODQ] says "Capacity Reservations count toward your On-Demand Instance quotas, even if they are unused", and [ODCR] says `active` reservations count. Together these put it on the owner's quota.
- A consumer in another account sees it only through a RAM share. [SHR] says shared reservations count toward the owner's limits, and a consumer's limit is its own limit *plus* the shared capacity: "Consumers' instance limits are a sum of their own On-Demand Instance limits and the capacity available in the shared Capacity Reservations to which they have access." [OWN] adds that for interruptible reservations "All other sharing functionality works the same as standard Capacity Reservations."
- **UNVERIFIED:** none of [ICR], [OWN], [CON] or [MON] mentions quotas or limits at all. That the [SHR] "Instance limits" rule applies unchanged to interruptible reservations is an inference from "All other sharing functionality works the same". A cross-account test in an AWS Organization would confirm it: the consumer's `AWS/Usage` `ResourceCount` metric for the family stays flat while it runs instances in the shared interruptible reservation. The sandbox has no second org account, so the v2 live smoke cannot run this test (see below).
- **UNVERIFIED:** whether the source and the interruptible reservation together count as exactly the original reservation on the owner's quota (neither more nor less). It follows from the source count going down by the amount allocated ([BLOG], [MON]) plus "Capacity Reservations count ... even if they are unused". Quota is not mentioned.

## (b) Do instances launched into an interruptible reservation count as running On-Demand instances?

**Not stated. By the shared-reservation rule they count inside the reservation (on the owner's limit), not as extra On-Demand usage.**

- [SHR]: "Instances launched into the shared capacity by consumers count towards the Capacity Reservation owner's On-Demand Instance limit." Instances in any reservation use capacity that the reservation already counts. [ODCR]: "You can reserve capacity for as many instances as that quota allows, minus the number of instances that are already running." That implies instances in a reservation are not counted a second time.
- These instances are not plain On-Demand instances in the API. They launch with `MarketType: interruptible-capacity-reservation` ([CON]) and report `InstanceLifecycle: interruptible-capacity-reservation` ([BLOG], [MODEL]). [ICR] says there is no fallback: "Your instances will be terminated when the owner reclaims capacity - there is no fallback to On-Demand or Spot."
- **UNVERIFIED:** whether an instance with lifecycle `interruptible-capacity-reservation` adds to the consumer's own `Running On-Demand <family> instances` usage. AWS does not say. The same-account case can be checked in the v2 live smoke (see below).

## (c) How DescribeCapacityReservations marks one, and can AleRTX create one?

**Fields.** [API-CR] (types as in [MODEL]; boto3 and the CLI return PascalCase keys, the API Reference prints the camelCase XML names):

- `Interruptible`: Boolean. "Indicates whether this Capacity Reservation is interruptible, meaning instances may be terminated when the owner reclaims capacity." [CON]: "Look for reservations where `Interruptible` is set to `true` in the response."
- `InterruptionInfo`: object, set on the interruptible reservation. "Information about the interruption configuration and association with the source reservation for interruptible Capacity Reservations." Members [API-II]: `SourceCapacityReservationId` (String, "The ID of the source Capacity Reservation from which the interruptible reservation was created.") and `InterruptionType` (String, valid values `adhoc`).
- `InterruptibleCapacityAllocation`: object, set on the source reservation ([OWN]: "In the response, you'll find an `interruptibleCapacityAllocation` object that contains the interruptible Capacity Reservation ID and allocation details."). Members [API-ICA]:
  - `InstanceCount` (Integer): "The current number of instances allocated to the interruptible reservation."
  - `TargetInstanceCount` (Integer): "After your modify request, the requested number of instances allocated to interruptible reservation."
  - `Status` (String: `pending | active | updating | canceling | canceled | failed`): "The current status of the allocation (updating during reclamation, active when complete)."
  - `InterruptibleCapacityReservationId` (String)
  - `InterruptionType` (String: `adhoc`)
  - `ZeroSizePreference` (String: `retain | default`)
- `ZeroSizePreference`: top-level String, `retain | default`. "The zero-size preference configured for the interruptible Capacity Reservation."
- `ReservationType`: valid values are still only `default | capacity-block` ([API-CR], [MODEL] `CapacityReservationType`). There is no interruptible value. **UNVERIFIED:** that an interruptible reservation reports `ReservationType: "default"` (or omits it). No example output is published.
- **UNVERIFIED:** whether a source reservation, or any regular one, returns `Interruptible: false` or omits the key. The model types it `BoxedBoolean` and it is not required.
- `InstanceMatchCriteria`: [CON] says "Interruptible Capacity Reservations are by default targeted Capacity Reservations". **UNVERIFIED:** that the field reads `targeted`.
- Filter: [OWN] uses `--filters Name=interruptible,Values=true`, but the [API-DCR] filter list does not include `interruptible`. AleRTX should not depend on that filter.

**Can a reservation AleRTX creates be interruptible? No.** [API-CCR] and the `CreateCapacityReservationRequest` shape in [MODEL] have no interruptible parameter. The only way to make one is a separate call on an existing source. [API-CICRA]: "Creates an interruptible Capacity Reservation by specifying the number of unused instances you want to allocate from your source reservation." Its parameters are `CapacityReservationId`, `InstanceCount`, `ClientToken`, `DryRun`, `TagSpecifications` and `ZeroSizePreference`. Changes go through [API-UICRA] (`CapacityReservationId`, `TargetInstanceCount`, `ZeroSizePreference`, `DryRun`). [ICR]: "You cannot directly modify or cancel an interruptible Capacity Reservation. To edit it, update the capacity allocated from the source Capacity Reservation."

A user *can* make an AleRTX Hold a source, though: an open-ended Hold (`EndDateType: unlimited`) with unused instances meets the [OWN] prerequisites. The Hold's `TotalInstanceCount` would then drop by the amount allocated. This is outside quota maths; see the side note below.

**Does a consumer account list shared ones, and with which OwnerId?**

- Yes. [CON] (consumer section): "To find all interruptible Capacity Reservations in your account ... Use the describe-capacity-reservations command ... Look for reservations where `Interruptible` is set to `true` in the response." [BLOG]: the consumer "can now find the shared interruptible capacity in their account using the console, SDK, or AWS CLI." [SHR]: "Consumers can only view the total capacity and available capacity in the shared reservation."
- `OwnerId` [API-CR]: "The ID of the AWS account that owns the Capacity Reservation." The interruptible reservation is created "within your account" (the owner's, [ICR]), so for a consumer in another account `OwnerId` is the owner's account ID. **UNVERIFIED:** AWS publishes no example output. The only other possibility would be a sharing exception that the docs would have to mention, and they mention none.

## (d) The owner's view: a source with an interruptible allocation

- The owner sees **two** owned reservations: the source, with `TotalInstanceCount` = original − allocated ([BLOG]: "The original reservation now shows 40 instances, and the new interruptible reservation shows 60") and an `InterruptibleCapacityAllocation` object; and the interruptible reservation, with `Interruptible: true`, `InterruptionInfo.SourceCapacityReservationId` = the source, and its own `TotalInstanceCount` = allocated. [OWN]: "View all interruptible Capacity Reservations in your account ... In the **Interruptible** column, look for reservations marked **Yes**."
- **Quota:** both are Capacity Reservations in the owner's account, so both count ([ODQ], [ODCR]). Their sum is the original count. So the allocated part is **not** subtracted from the owner's quota usage; it has only moved to the second reservation. The owner keeps paying for it while it is unused ([BLOG]: "Reservation owner ... Pays EC2 On-Demand rates for unused capacity in the interruptible ODCR, just like any standard ODCR."). **UNVERIFIED** as a quota statement (see (a)).
- **Do not** subtract `InterruptibleCapacityAllocation.InstanceCount` from the source. The source's `TotalInstanceCount` is already reduced, so subtracting again would undercount. **UNVERIFIED:** that `TotalInstanceCount` on the source (not just the console figure in [BLOG]) is the reduced number. [MON] calls the source's count "current total count in the source" and logs a `CapacityReservationModified` on the source, which supports it.
- During reclamation (`Status: updating`), capacity moves back as consumer instances terminate ([OWN]: "When terminated, the reclaimed instances become available in your source Capacity Reservation for immediate use"). **UNVERIFIED:** whether the source's `TotalInstanceCount` and the interruptible reservation's `TotalInstanceCount` always add up to the original count mid-move. A gap or overlap would skew the quota reading until the inventory stabilizes. AWS gives no timing for this.
- With `ZeroSizePreference: retain` and an allocation of 0, the interruptible reservation stays `active` at zero ([OWN]). **UNVERIFIED:** that it then reports `TotalInstanceCount: 0` (rather than omitting it). "active at zero capacity" strongly suggests 0.
- **A fully allocated source.** AWS sets a ceiling, not a floor: [OWN] "You can only allocate available instances (also called unused capacity)." No page says a minimum must stay in the source, so an unused source of 2 can give both to its interruptible reservation. Under the model above, the source then shows 0 and the interruptible reservation 2, and the owner still holds 2 on its quota. **UNVERIFIED:** AWS's only worked example ([BLOG]) is a partial allocation. It does not say whether a source emptied this way stays `active`, or whether it reports `TotalInstanceCount: 0` or omits the field. Step 6 of the live smoke checks below covers this.
- **What AleRTX does with a zero (all owned reservations, source or not).** An explicitly reported `TotalInstanceCount: 0` counts as 0 and never raises. A **missing** `TotalInstanceCount` (the API marks it optional) with no positive `CommitmentInfo.CommittedInstanceCount` stays "unknown size" and makes that region's quota reading an error, as on main. Being interruptible never turns a missing value into zero. If the live smoke sees a total omitted rather than 0, a follow-up can use the allocation data (`InterruptibleCapacityAllocation.InstanceCount`, `ZeroSizePreference`) to corroborate a zero before AleRTX treats it as one.

## What the v2 live smoke test could check (single account)

The sandbox is one account, so only the owner view and the same-account consumer view can be tested. Use us-east-2 with g4dn.xlarge (4 vCPUs, G family). Two open reservations cost about $1 an hour, and most of the time goes on waiting for metric datapoints.

**What to read at each step.**

- The `AWS/Usage` `ResourceCount` metric (`Service=EC2`, `Resource=vCPU`, `Type=Resource`, `Class=G/OnDemand`). Record each value with its timestamp. A "fresh observation" is a datapoint whose timestamp is later than the moment the step's change reached a stable state (`State: active`, allocation `Status: active`, instance `running` or `terminated`). AWS calls `ResourceCount` "The number of the specified resources running in your account" ([EC2 usage metrics](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/viewing_metrics_with_cloudwatch.html#usage_metrics)), and does not say whether it includes unused reserved capacity.
- The settings Lambda's `lookup` for g4dn.xlarge in us-east-2. It gives the limit, running, reserved and free breakdown. `alertx status` shows only free and limit, and only for requested families.
- Record every reservation and instance ID as it is created.

**Steps.** Do not move on until the step's state is stable and its fresh observation is recorded.

1. **Baseline.** Leak-scan the region for G reservations and instances. Record the `AWS/Usage` value (B) and `lookup` (reserved R).
2. **Source created: expect B + 8.** Create a 2-instance g4dn.xlarge reservation with `EndDateType=unlimited`, and record its ID. Expect the metric at B + 8 and `lookup` reserved at R + 8. This is the control. If the unused reservation does not raise the metric by 8, the metric does not see unused reserved capacity, and a flat reading in steps 3 and 4 settles nothing about quota enforcement. In that case, record it and use `lookup` together with a Create probe instead: a 1-instance Create that should just fit the remaining quota, and one that should exceed it by one instance.
3. **Allocation: expect unchanged.** `create-interruptible-capacity-reservation-allocation --instance-count 1 --zero-size-preference retain`. If the call is rejected as unsupported in the region, stop and record the error. That also answers whether the feature is offered there. Record the new ID, then describe both reservations and save the raw JSON as the test fixture. For the source, record `TotalInstanceCount` (expect 1), `InterruptibleCapacityAllocation` and whether `Interruptible` is present. For the interruptible reservation, record `TotalInstanceCount` (expect 1), `ReservationType`, `InstanceMatchCriteria`, `OwnerId`, `InterruptionInfo` and `ZeroSizePreference`. Expect the metric to stay at B + 8 and `lookup` reserved at R + 8.
4. **Same-account launch: expect unchanged.** Launch one instance into the interruptible reservation (`MarketType: interruptible-capacity-reservation`), and record its `InstanceLifecycle` and `CapacityReservationId`. Expect the metric to stay at B + 8, with `lookup` running unchanged and reserved at R + 8. This answers (b) for the same account.
5. **Retained at zero.** Terminate the instance, then `update-interruptible-capacity-reservation-allocation --target-instance-count 0`. `retain` keeps the reservation at zero. Record its `State` and whether `TotalInstanceCount` is 0 or missing, plus the source's `TotalInstanceCount` (expect 2). Expect `lookup` to return no error, with reserved at R + 8.
6. **Fully allocated source.** `update-interruptible-capacity-reservation-allocation --target-instance-count 2`. Record the source's `State` and whether its `TotalInstanceCount` is 0 or missing, and the interruptible reservation's total (expect 2). Expect `lookup` reserved at R + 8. If the source omits the total, `lookup` reports "Unknown reservation size". Record that for a follow-up (see (d)).
7. **Cleanup: expect back to B.** Set `--target-instance-count 0 --zero-size-preference default`, then cancel the source. Expect the metric back at B and `lookup` back at R. Leak scan.

Still not testable in the sandbox: a cross-account consumer's `OwnerId`, and whether that consumer's own quota is used. That needs a second account in an AWS Organization with RAM sharing, so that item stays open.

## Side notes (not quota)

- **Groups:** [ICR] still says "You can't add interruptible Capacity Reservations to capacity reservation groups." [WN-GRP] (2026-08-25) says the opposite: "Starting today, you can add Amazon EC2 Capacity Blocks for ML and interruptible Capacity Reservations to Capacity Reservation Resource Groups." AleRTX's Holds are never interruptible, so Holds joining groups are not affected.
- **A user can turn an open-ended Hold into a source.** This lowers the Hold's `TotalInstanceCount` and `AvailableInstanceCount` without AleRTX doing anything. It does not break quota maths (see below), but the Hold checks that read the count may report the Hold as shrunk. Out of scope for the quota fix; worth one sentence in the docs if anyone cares.

## Implications for AleRTX quota maths

`src/alertx/quota.py` `_measure` (used by both the Cycle, via `engine.py`, and `alertx status`) does the following:

- It sums `max(TotalInstanceCount, CommitmentInfo.CommittedInstanceCount)` for each reservation in the inventory where `OwnerId` is this account and `ReservationType` is `default` (states `active`, `pending`, `assessing`, `scheduled`, `delayed`; `aws.py:261-268`).
- It adds running instances that have no `InstanceLifecycle` and whose `CapacityReservationId` is not in the inventory.

Against the findings:

| Case | What AleRTX did on main | Correct per AWS | Change |
|---|---|---|---|
| Owner: source reservation | Counts its (reduced) `TotalInstanceCount` | Counts in full ([ODQ], [ODCR]) | None |
| Owner: interruptible reservation (`Interruptible: true`, own `OwnerId`) | Counts its `TotalInstanceCount` (assuming `ReservationType` is `default` or absent, which both pass) | Counts: it is the owner's reservation, and source + interruptible = original | None. Do **not** skip it, and do **not** subtract `InterruptibleCapacityAllocation.InstanceCount` |
| Owner: interruptible reservation retained at zero (`TotalInstanceCount: 0`) | **Raises `ValueError("Unknown reservation size …")`** (`quota.py:123-127`), which breaks quota for the whole region in that Cycle and in `status` | Counts 0 | **Fix: an observed `TotalInstanceCount: 0` counts as 0** |
| Owner: source that gave all its capacity to its interruptible reservation (`TotalInstanceCount: 0`, UNVERIFIED shape) | **Raises**, as above | Counts 0. Its interruptible reservation counts in full | **Same fix.** It applies to any owned reservation, source or not |
| Owner: reservation with no `TotalInstanceCount` and no positive commitment | Raises "Unknown reservation size" | Unknown | None. It stays unknown, interruptible or not |
| Owner: another family's reservation, sized or not | Skipped before its size is read | Not on this family's quota | None. The family is matched before sizing |
| Consumer (other account): shared interruptible reservation | Skipped (`OwnerId` is the owner's) | On the owner's limit, not the consumer's ([SHR]) | None |
| Instances in an interruptible reservation (any account) | Skipped (`InstanceLifecycle` is set, and the reservation is in the inventory) | Already counted inside the reservation ([SHR], [ODCR]) | None |

**Recommendation: no change to which reservations are counted.** Keep "own `OwnerId`, `ReservationType` default, count `TotalInstanceCount`", including reservations where `Interruptible` is true. Make one fix: an owned reservation that reports `TotalInstanceCount: 0` (a `retain`ed interruptible reservation, or a fully allocated source) counts as 0 vCPUs instead of raising. Field-level rule:

> Count an owned (`OwnerId == account`), `ReservationType` default/absent reservation at `max(TotalInstanceCount, CommitmentInfo.CommittedInstanceCount)` whether or not `Interruptible` is true. Never read `InterruptibleCapacityAllocation` for quota. An explicitly reported total of 0 is valid (0 vCPUs). A missing total with no positive commitment is unknown. Match the family before sizing. Keep skipping non-owned reservations and instances with any `InstanceLifecycle`.

For the quota fix's acceptance criteria, the tests should pin each row of the table with the fixture shapes from (c). The source reservation is 40 after allocating 60 to an interruptible reservation, which is 60; the total counted is 100. Allow one allocation per source. Add a retained zero-size interruptible reservation under its own source (no error, 0 counted), a fully allocated source (0 counted, its interruptible reservation in full), a missing total (unknown), a shared interruptible reservation with a foreign `OwnerId` (skipped), and an instance with `InstanceLifecycle: interruptible-capacity-reservation` (skipped). Test both the Cycle and `alertx status`. Once a live smoke records live JSON, replace the fixtures with it and resolve the UNVERIFIED items above.
