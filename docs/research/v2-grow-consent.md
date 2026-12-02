# AleRTX round 2 synthesis: consent to grow an ODCR the user owns (the maintainers, 2026-11-23)

← [README](../../README.md) · [Docs index](../README.md)

Inputs: three independent reports on v1's `main` after the teardown-shrink fix (read-only clones, no AWS calls): Analyst A (alternative mechanisms), Analyst B (security/IAM; a different model family from A and C), Analyst C (user flows + devil's advocate). The maintainers' own checks of the AWS facts.

## Verdict: owner pre-tag for v1 (unanimous). Drop Terraform enrollment.

Round 1's "list the IDs in Terraform" was wrong for this design. Under round 1 the operator credential can only invoke the control Lambda, and the control Lambda has no EC2 writes, so neither can place a tag. Consent therefore needs a second, separate privilege in both designs: `ec2:CreateTags` on that reservation, or IAM admin plus Terraform state. Against a stolen operator credential and against a compromised Cycle Lambda, the reach is the same (all three confirmed H1). The remaining differences:
- Who can widen the set: tags let any principal with `ec2:CreateTags` on capacity reservations consent, and in most accounts that's more principals than IAM admins. But a tag alone grows nothing: it also needs a Watch, which only the operator can add.
- Who is asked: a tag is placed on the resource by someone with rights over it. Terraform enrollment lets the AleRTX deployer grow another team's reservation without them knowing (Analyst C).
- Exact ARNs aren't today's real boundary anyway: main already lets the Cycle Modify ANY reservation tagged `alertx:grown-by=AleRTX` in any region (H2, confirmed by all three analysts and the maintainers, `terraform/iam.tf` `ModifyTaggedGrownReservations`).
- Enrollment also keeps one Watch-derived piece of IAM, so the Cycle IAM never becomes static.

## Recommended v1 design

Stack identity: a random per-deploy id (`random_id`, e.g. `ax-3f9c1a`) in Terraform outputs and the Lambdas' env (Analyst B, Analyst C). A re-deploy after teardown gets a new id, so leftover consent tags are inert. (Analyst A used the stack name; rejected for that reason.)

Two tags, two meanings:
- `alertx:growable=<id>`: owner-written consent, meaning "you may start growing this". AleRTX roles can never write or delete it.
- `alertx:grown-by=<id>`: Cycle-written marker, meaning "an Addition is live, you may finish it". It can only be placed where consent is present.
So revoking consent stops new grows but never strands the shrink-back (H4).

Cycle IAM (static), replacing the four grow statements in `iam.tf`:
- Allow Modify where `aws:ResourceTag/alertx:growable = <id>` (in envelope regions) OR `aws:ResourceTag/alertx:grown-by = <id>`. (Analyst B's variant, Modify only via the marker, is equivalent in blast radius because a compromised Cycle can mark any consented reservation; the consent path avoids depending on how fast a fresh tag reaches IAM, H5 UNVERIFIED.)
- Allow CreateTags of `alertx:grown-by=<id>` only (ForAllValues TagKeys), only where `growable=<id>` is present.
- Allow DeleteTags of `alertx:grown-by` only where its value is `<id>`, with the `Null aws:TagKeys=false` guard (a keyless DeleteTags deletes every tag).
- Deny CreateTags/DeleteTags on `alertx:growable*` for the Cycle, control and operator roles (also closes self-consent through tag-on-create, H3).
- Deny Cancel on any reservation carrying `alertx:growable` or `alertx:grown-by`; Cancel/Modify of AleRTX's own Holds also require `alertx:stack=<id>`.
- IAM still can't cap the size of a grow (Modify has no count key). The envelope caps it in code, and the account vCPU quota caps it in AWS.

User flow:
1. Grant: `alertx grant cr-… --region R --profile <owner>` runs `ec2 create-tags` locally with an explicitly named owner profile, never the operator credential. It shows the reservation's owner, type, AZ, count, matching and end first, then asks y/N. `--print` only prints the command (for the console or the owner's own IaC).
2. Add: `alertx watch add --grow cr-…` goes through the control Lambda, which refuses without `growable=<id>` (printing the grant command), refuses another stack's marker, refuses AleRTX-created reservations, and refuses reservations inside a commitment period (EC2 can't decrease their count, so the shrink-back would be impossible; VERIFIED).
3. See: `alertx status` / `alertx grants`: consented, idle; Addition live; consent revoked with Addition still live; marker missing; stale consent with another id.
4. Revoke: delete the tag (console or `alertx revoke`). New outcome `consent_missing`: no new grow, one Alert, the Watch idles until consent returns (replaces today's `REJECTED` raise every Cycle).
5. Teardown: discover both `grown-by=<id>` and `growable=<id>`; Additions keep today's three choices; consent tags removed by default.

Code impact: small. Consent check before a first grow in `_existing_probe`, stack-valued marker in `mark_grown`/`unmark_grown`, the reading returns tags instead of a bool, the new outcome, CLI `grant/revoke/grants`, teardown discovery. ADR 0007's machinery (original count, absolute targets, grow/shrink unverified, owner-edit handling) stays: none of it depends on how consent was granted.

## Pre-existing hardening gaps found in main (independent of the CLI move)
1. Anyone who can tag `alertx:grown-by=AleRTX` on any reservation gives the Cycle Modify on it, in any region (all three).
2. Anyone who can tag `ManagedBy=AleRTX` on a user's reservation makes it cancellable by the Cycle (`CancelOnlyAleRTXReservations` checks only that tag) (Analyst C, Analyst B).
3. `UnmarkGrownReservations` can delete the marker on any reservation (Analyst A).
4. `TagReservationsOnCreate` accepts any tag keys during create (Analyst B, Analyst C).
5. Every stack in an account shares the same literal tag values, so stack B can resize stack A's Addition (all three).
The engine only acts on reservation IDs it recorded, so each needs a compromised or buggy Cycle plus another tagger. Hardening, not an active bug. The stack id and the Denies above close all five.

## Known residual risk (accepted for v1)
Another team's IaC managing that reservation's tags can strip both tags on its next apply. The shrink is then denied, and the Addition stays reserved and billed until a human acts (today's `SHRINK_DENIED` Alert with the exact command). It fails over-reserved, never under. Only an IAM grant that doesn't depend on mutable tags fixes it fully (enrollment, or Move/Split below). With AWS Organizations an SCP can restrict who may write `alertx:growable`; single-account users can't get that.

## More elegant options (ranked)
1. v1: owner pre-tag, as above.
2. v2 candidate, spike in the live smoke test: grow by Create + Move. AleRTX creates its own reservation (IAM caps type, count, region), then `MoveCapacityReservationInstances` moves it into the user's reservation (EC2 auto-cancels the emptied source). Shrink = `CreateCapacityReservationBySplitting` the Addition out + Cancel. Move and Split both carry `ec2:InstanceCount` and `ec2:Source/DestinationCapacityReservationId` condition keys (VERIFIED), so grows become IAM-cappable and the Cycle needs no Modify right on user reservations (which today also lets it change end date and matching). The relative, client-token operations remove much of ADR 0007's uncertain-Modify logic. Caveats: Move needs identical type/platform/AZ/tenancy/placement group/end time; Split takes available capacity first, then randomly chosen running instances; two-reservation IAM evaluation and Emulator support are untested; consent tag still needed on the user's reservation.
3. Notify grow Watches never touch the user's reservation: probe with an own short-lived reservation in that AZ instead (Analyst A). Deletes the Notify shrink-back path (a v1 spec story).
4. Just-in-time merge: AleRTX holds its own reservation and the Alert gives the one-line Move command for the owner. Zero rights on user reservations; a human in the loop.
5. Sibling only (two reservations; targeted launches must use a capacity reservation group): deletes ~430 engine lines and all of ADR 0007, but fails the v1 spec story "my capacity stays in one reservation".
6. Terraform enrollment: last.

## Decisions for the owner (the maintainers' recommendation)
G1. Consent revoked while an Addition is live: keep the Hold to its own end (Analyst A, Analyst B; consistent with "removing a Watch doesn't release its Hold", ADR 0004) or shrink back at once (Analyst C)? [Keep to its end; the Alert names `alertx release` for an early stop.]
G2. Notify grow Watches probe with their own short-lived reservation and never touch yours? [Yes.]
G3. Limits in the tag value (`alertx:growable-max`, `-until`) in v1? They're enforced in code only. [Later; the envelope already caps counts.]
G4. Spend a slot in the live smoke test on the Create + Move / Split spike for v2? [Yes.]
G5. The v1 story "my capacity stays in one reservation": literally one reservation ID, or "my launches use it"? The second allows the sibling-only design and deletes ADR 0007. [Keep it literal.]
G6. Fix the five pre-existing gaps now as their own ticket, before the live smoke test? [Yes; small IAM change plus the stack id.]

## AWS facts (VERIFIED unless marked)
- ModifyCapacityReservation keys: aws:ResourceTag, ec2:Attribute(/name), ec2:CapacityReservationFleet, ec2:FutureCapacitySpecification, ec2:Region (no count). Move and Split keys include aws:ResourceTag, ec2:InstanceCount, ec2:Source/DestinationCapacityReservationId, ec2:EndDate(Type), ec2:InstanceType, ec2:PlacementGroup, ec2:Tenancy. CreateTags on capacity-reservation: aws:RequestTag, aws:ResourceTag, aws:TagKeys, ec2:CreateAction, ec2:Region. (service-authorization/latest/reference/list_amazonec2.html, re-read by the maintainers)
- Move prerequisites and auto-cancel of an emptied source; Split semantics (available first, then random running instances; max = size − 1; IAM evaluated on both reservations). (AWSEC2/latest/UserGuide/capacity-reservations-move.html, capacity-reservations-split.html)
- In the commitment period: "You can't decrease the instance count or set an end date that is within the commitment duration." (AWSEC2/latest/APIReference/API_ModifyCapacityReservation.html, re-read by the maintainers)
- Open vs targeted matching; capacity reservation groups for targeted launches; billing identical whether one or two reservations.
- EC2 is eventually consistent; how fast a new tag reaches IAM evaluation is UNVERIFIED.
- UNVERIFIED: whether `ec2:Attribute/*` is filled on Modify (it would let a Deny stop end-date/matching changes); whether a RAM consumer can tag a shared reservation; Emulator support for Move/Split.
