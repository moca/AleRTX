# R3: can tags / Capacity Reservation groups replace "grow an existing ODCR"?

← [README](../../README.md) · [Docs index](../README.md)

2026-11-25. Three independent researchers (1, 2 and 3 below), identical brief, docs-only (no AWS calls). This note summarises their reports.

## Owner's hypothesis
"Tags are the best way to make reservations available to workloads (Karpenter selects by tag; groups hold many reservations), so drop growing existing reservations and recommend tag-based consumption." Must generalise beyond EKS + Karpenter.

## Verdict (unanimous on facts)
Half right. **Tags are not a general consumption mechanism; Capacity Reservation groups are.**

- Only **Karpenter (>= v1.3, on by default >= v1.6) and EKS Auto Mode** select reservations by tag. Karpenter re-discovers every minute, so a reservation created later with matching tags is used with no config edit. Karpenter does not use open matching: even open reservations must be selected.
- **Plain EC2 / launch templates cannot target by tag.** `CapacityReservationTarget` has only `CapacityReservationId` and `CapacityReservationResourceGroupArn`. Otherwise implicit `open` matching.
- **CR groups (`AWS::EC2::CapacityReservationPool`) have explicit membership only.** A group has a Configuration or a ResourceQuery, not both, so no tag-query pools. Members added with `resource-groups:GroupResources`, active reservations only, may finish asynchronously (`Pending`). A reservation added later absorbs instances that had fallen back to On-Demand.
- **Groups are the general hook:** ASG, EC2 Fleet (instant), EKS managed node groups (via launch template), ECS (ASG providers; Managed Instances `reservationGroupArn`), Batch, ParallelCluster, PCS, EMR instance fleets. AWS docs for ASG, EC2 Fleet and ParallelCluster recommend a group when several reservations feed one workload ("Every time that you create a new ODCR, add it to the Group Reservation").
- **SageMaker (training jobs, HyperPod) does not consume account EC2 ODCRs** (training plans / SageMaker Capacity Reservations). Neither grow nor siblings help. Deadline service-managed fleets likewise.
- No AWS page recommends "one reservation grown over time" as a practice (absence, not a statement).

## What "AleRTX creates its own reservation + user's tags + joins user's group" covers
| Consumer | Covered with no user change? |
|---|---|
| Open matching (EC2, ASG, EMR, ParallelCluster, Batch) | Yes (sibling with same attributes, open) |
| Karpenter / Auto Mode with tag selector | Yes (tags copied) |
| Anything targeting a CR group | Yes (AleRTX calls GroupResources) |
| Launch pinned to one reservation ID (LT, ASG, Karpenter `id:`) | No: one-time switch to a group (or tag term) |
| RAM-shared reservation | Needs the sibling added to the share (out of scope) |
| SageMaker / HyperPod | Not served either way |

## Recommendations
- Researcher 1: **B** drop grow; Candidate names a reference reservation (`like: cr-…`) whose attributes + user tags are copied; Request-level `tags` and `groups`; Alert prints a manual `move-capacity-reservation-instances` for users who need literally one reservation; AleRTX never runs Move/Split itself.
- Researcher 2: **B** drop grow; per-Request tags, optional group, match criteria; print one-time migration commands; AleRTX never creates the user's group.
- Researcher 3: **C** hybrid: B as default, keep consented grow only for ID-pinned reservations, because v2 promised v1 parity ("my capacity stays in one reservation"). Notes that C saves little of the ~430 grow lines.

## The maintainers' spot-checks (2026-11-25, fetched live)
| Claim | Result |
|---|---|
| `CapacityReservationTarget` = ID or group ARN only | VERIFIED (API ref, two members) |
| Karpenter "does not support open matching for ODCRs" | VERIFIED (karpenter.sh tasks/odcrs) |
| Karpenter tag terms "select all capacity reservations accessible from the account with matching tags" | VERIFIED (karpenter.sh nodeclasses) |
| Karpenter poll `capacityReservationPollPeriod = time.Minute` | VERIFIED (source, main, line 37) |
| Group: Configuration or ResourceQuery, "but not both" | VERIFIED (ARG CreateGroup) |
| Later-added member: "EC2 automatically moves the instances into its reserved capacity" | VERIFIED (cr-groups-lifecycle) |
| ASG: "Only a single Capacity Reservation ID or Capacity Reservation Resource Group ARN" | VERIFIED |
| EC2 Fleet: "rather add the targeted Capacity Reservations to a resource group" | VERIFIED |
| ParallelCluster: "Every time that you create a new ODCR, add it to the Group Reservation"; tag-based groups unsupported | VERIFIED |
| EKS Auto Mode: selector terms disable open ODCR use for any NodeClass in the cluster | VERIFIED |
| Only active reservations can join a group | VERIFIED (cr-groups-add) |

## Still UNVERIFIED (live spike)
- Whether `GroupResources` also evaluates EC2 permissions on the reservation.
- Members-per-group limit.
- Whether a cancelled reservation leaves its group automatically.
- Pending delay of GroupResources on a fresh reservation.

The EC2 User Guide says “If you move all of the capacity from the source reservation, the Capacity Reservation will be automatically canceled.” Confirm that the destination still has compatible attributes before running the command in the Hold Alert. [Move capacity between Capacity Reservations](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-move.html) · [AWS CLI reference](https://docs.aws.amazon.com/cli/latest/reference/ec2/move-capacity-reservation-instances.html)

The v2 live smoke must confirm that a Hold created from a reference in a placement group has that reference's placement group ARN in DescribeCapacityReservations.
