# v2 spike: Capacity Reservation groups, live

← [README](../../README.md) · [Docs index](../README.md)

Run by the maintainers on 2026-11-26, 08:30–08:45 UTC, in a sandbox account, us-east-2 (us-east-2a = use2-az1).
- **Session:** the maintainers' project role. One part also used a session restricted to resource-groups actions only.
- **Resources:** one group (`alertx-spike<n>-crg`, the name carrying the spike's number, with `AWS::EC2::CapacityReservationPool` plus `allowed-resource-types = AWS::EC2::CapacityReservation`); two targeted g4dn.xlarge Linux/UNIX reservations (reservations A and B), each with `EndDateType=limited` at +60 min; three short-lived g4dn.xlarge instances (AL2023, default subnet in us-east-2a).
- **Tags:** everything carried the sandbox's `Project` tag.

## Results

| # | Question | Result |
|---|---|---|
| 1 | Time from `GroupResources` to membership | **Synchronous.** The call returned `Succeeded` (empty `Pending`) for an active reservation. `ListGroupResources` showed the member on the first poll, 1.8 s later. |
| 2 | Does `GroupResources` also need EC2 permissions on the reservation? | **No.** A session whose policy allowed only `resource-groups:GroupResources`, `ListGroupResources`, `GetGroup` and `GetGroupConfiguration` was refused `ec2:DescribeCapacityReservations` (UnauthorizedOperation), yet added reservation B: `Succeeded`, and B was listed as a member. |
| 3 | Does a cancelled reservation leave its group by itself? | **Yes, at once.** Both reservations were cancelled at 08:39:25, and the group was empty on the first poll in the same second. It stayed empty for the 4.5 min watched. |
| 4 | Does a launch targeting the group land in a reservation? | **Yes, but `describe-instances` reports it late.** The first launch targeted the group 35 s after the joins. `run-instances` and `describe-instances` (5 s and 20 s later) showed `CapacityReservationId: null`, and both reservations still showed `AvailableInstanceCount 1`. Within 78 s B's `AvailableInstanceCount` had dropped to 0 (A's was 0 from the control launch below), and the next time the instance was checked, at 2.6 min, it showed B's reservation ID. A control launch targeting A by ID showed A at once. A launch while both members were full ran On-Demand (`null` throughout), as documented. |
| 5 | Leak scan | 0 active or pending reservations, 0 resource groups. All three instances terminated (the last was shutting-down at the end of the run). Cost: about $0.25 (about 25 instance or reservation minutes at $0.526/h). |

## What it changes in v2

- **Holds join groups.**
  - **No cleanup of cancelled members is needed.** AWS removes a cancelled reservation from its groups (result 3). Drop the "`status` and teardown remove cancelled members with the admin's login" part. ADR 0011 / Q17 stay as decided: the Cycle only joins; it never calls `UngroupResources`.
  - **Joining is synchronous** for an active reservation (result 1). The pending/failed path stays as a guard: keep the Hold, send one Alert with the command, retry each Cycle. It isn't the normal case.
  - **IAM: `resource-groups:GroupResources` on the group ARN is enough** (result 2). It also means the Cycle could add *any* reservation ARN to a group it may join, because EC2 checks nothing. That isn't a billing risk: it changes nothing on the reservation, and the group is the user's own. The engine must still pass only its own Hold's ARN, with a test.
- **Consumers (docs).** After a group-targeted launch, `describe-instances` may show no `CapacityReservationId` for a minute or two while the instance already counts against a member reservation. Don't use it as an immediate success check; read the reservation's `AvailableInstanceCount`, which AleRTX's unused-Hold check already uses.
- **GLOSSARY.** "When the saved end passes, AleRTX leaves the Hold's groups and cancels" becomes "cancels the reservation; AWS removes it from its groups".

## Not covered
- Joining a reservation while it is still `pending` (every create here went active at once).
- Group targeting through a launch template, ASG or EC2 Fleet (the docs cover these; not measured).
- Karpenter or EKS Auto Mode (tag selectors, out of scope for live testing).
