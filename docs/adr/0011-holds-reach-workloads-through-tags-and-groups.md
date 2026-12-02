---
status: accepted
---

# Holds reach workloads through tags and Capacity Reservation groups, not by growing the user's reservation

← [README](../../README.md) · [Docs index](../README.md)

Supersedes ADR 0007.

v1 could grow a reservation the user already owned so that "my capacity stays in one reservation" (a v1 spec story). That path wrote to a reservation AleRTX did not own and carried the riskiest logic in the engine: owner edits racing a count change EC2 cannot make conditional, uncertain modifies, refused shrinks, consent tags and teardown restores. Research R3 (`docs/research/v2-r3-tags-and-groups.md`) found that AWS services consume reservations in three ways only: open matching, one reservation ID, or a Capacity Reservation group ARN. Only Karpenter and EKS Auto Mode also select by tag. AWS docs for Auto Scaling, EC2 Fleet and ParallelCluster recommend a group when several reservations feed one workload.

In v2, AleRTX only creates, grows (its own partial Holds, ADR 0006) and cancels its own reservations. A Candidate may name a reference reservation the user owns; AleRTX reads its type, platform, AZ, tenancy, placement group and the user's tags and copies them, and never modifies it. Matching stays at Request level. A Request may set Hold tags (for tag selectors) and name Capacity Reservation groups; AleRTX adds each Hold to them once it is active. The Cycle may only join groups, never remove anything from them, because IAM can scope `UngroupResources` to a group but not to the reservations removed. Nothing needs removing: AWS takes a cancelled reservation out of its groups at once (measured live, `docs/research/v2-spike-cr-groups.md`), so at Hold end AleRTX just cancels, and no role has `UngroupResources`. Notify Probes carry no Hold tags and join no groups.

## Consequences

- Workloads that target one reservation ID must switch once to a group (or a tag selector). For anyone who needs literally one reservation, the Hold Alert prints `aws ec2 move-capacity-reservation-instances` for them to run; AleRTX never runs Move or Split.
- Removed: `alertx grant` / `revoke`, the `alertx:growable` and `alertx:grown-by` tags, Additions and the `grow_unverified`, `addition_assumed_gone`, `shrink_unverified` and `shrink_denied` Alerts. The v1 spec's stories on growing an existing reservation (the offer, its questions, the Notify shrink-back and the Hold end that shrinks only AleRTX's addition) change on purpose (parity exception accepted by the owner).
- SageMaker training jobs and HyperPod do not consume EC2 reservations, so AleRTX cannot serve them either way; the CLI refuses `ml.` types and asks for an EC2 instance type.
- Measured live: a join is synchronous and needs no EC2 permission, and a cancelled reservation leaves its groups at once. Still to confirm: Karpenter picking up a tagged Hold.
- A Request names groups (by name, per Candidate region, or by ARN); the admin's own login checks them at add and edit, since the settings role has no Resource Groups rights. A join that fails keeps the Hold, sends one Alert with the command and is retried each Cycle.
