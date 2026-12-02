# Live smoke test results, v2 (2026-11-29)

← [README](../../README.md) · [Docs index](../README.md)

These are the results of the v2 live smoke, run in the maintainers' sandbox account.

**Sources:**
- each run's `results.json` and ledger;
- the run logs, and the CLI transcript (`cli.log`) in each run folder;
- the maintainers' independent checks after each run;
- the reviews of the fixes between runs, which record the two IAM tests.

Each run was started from main with `smoke/run.sh`, through the maintainers' credentials wrapper. The fixture principal was the maintainers' project role. Every `alertx` command ran as a separate **admin role whose only grants are the two documented managed policies** from [`docs/admin-permissions.md`](../admin-permissions.md). That role had the `iam_role_path` (an IAM path) and permissions-boundary adaptations applied, so the runs test the documented admin permissions as well as the product.

The runner read Alerts from an SQS queue subscribed to the alerts topic. The owner's inbox was also subscribed and confirmed in runs 1, 3 and 4. The owner confirmed receipt in run 1.

The instance type was `g4dn.xlarge` in every region.

**Labels:** AWS resource identifiers from the sandbox account are replaced with stable labels: reservations R1 to R20 (one row each in the table at the end), FIS experiment E1, and stack names `alertx-smoke-<id1>` to `alertx-smoke-<id4>` (runs 1 to 4; each stack name had a random suffix).

**Costs are estimates:** instance count × On-Demand price per hour (AWS Price List API) × the observed lifetime, with a minimum of 60 s. A lifetime runs from the reservation's create time until the runner first observed it cancelled. The price per hour was $0.526 in us-east-1, us-east-2 and us-west-2, $0.587 in eu-west-1, and $0.710 in ap-northeast-1. All times are UTC.

## Summary

| Run | Stack | Main | Region(s) | Result | Estimated cost |
|---|---|---|---|---|---:|
| 1 | `alertx-smoke-<id1>` | the v2 smoke commit | us-east-2 | stopped at notify (one product defect, one smoke-script defect); cleaned up | $0.25 |
| 2 | `alertx-smoke-<id2>` | after the run 1 fixes | us-east-2 | stopped at the email confirmation wait; the trap's teardown hit one product defect; cleaned up | $0.31 |
| 3 | `alertx-smoke-<id3>` | after the run 2 fix | us-east-2 | **pass, all 12 phases** | $0.25 |
| 4 | `alertx-smoke-<id4>` | the multi-region smoke commit | home eu-west-1; Candidates in us-east-1, us-west-2, ap-northeast-1 | **pass, all 15 phases** | $0.56 |

Total, estimated: **$1.36**.

Each run cleaned up through its own trap or fallback. Afterwards the maintainers checked independently with the project role:
- no reservation was left in a state that bills;
- no stack or fixture resource was left.

Run 4 was checked in 7 regions.

## Acceptance

- **Every step passes; cost recorded.** Runs 3 and 4 passed every phase. Each reservation and its estimated cost is in the table at the end.
- **An Alert email is received.** In run 1 the owner received two emails: the settings Lambda's "Requests changed" notice and the availability Alert for the notify Request. This closes item 12 of the [v1 leftovers triage](v1-leftovers-triage.md), the user's own email delivery test.
- **Leak scan: no AleRTX reservation, group member, bucket or stack left.** AWS keeps cancelled reservations listed for a while. Apart from those, the only tagged record left (in run 4's 7-region check) is run 4's FIS experiment E1, which is stopped and kept in FIS's experiment history.
- **Results written up as a research note:** this note.

## Run 3: the single-region flow (us-east-2), pass

**Phases:** preflight, fixture, deploy, notify, partial, like, release, export, handover, restore, teardown, leak scan. During deploy, the owner confirmed the email subscription.

- **Notify:**
  - the reservation created by the Probe, R5, was first observed cancelled 2 s after creation;
  - the Alert subject was `AleRTX: notify/g4dn.xlarge@us-east-2 available: 1 x g4dn.xlarge in use2-az1`.
- **Partial:**
  - Hold R6 was 2 × `g4dn.xlarge` in use2-az1, with Hold tags and the fixture's Capacity Reservation group;
  - `alertx release --reservation R6 --yes` cancelled it;
  - **it was first observed at full count (2 of 2),** so this run didn't demonstrate a partial allocation followed by growth. The emulator tests cover that (`tests/test_partial.py`).
- **`--like`:**
  - Hold R7 took the reference reservation's AZ ID (use2-az2) and its user tags;
  - the Request's own tag `Winner=like` won over the copied `Winner=reference`.
- **Handover:** the kept Hold's AleRTX tags (`ManagedBy`, `alertx:stack`, `alertx:client-token`) were removed and its user tags stayed. It became the user's reservation. The fixture then cancelled it.
- **Restore:** with every Request switched to notify-only, the restored stack made 3 reservations through Probes, all cancelled within 8 s. No Hold.

## Run 4: multi-region (home eu-west-1), pass

**Phases:** preflight (4 regions), fixture (4 regions), deploy, home stack, wrong group, notify, inject, fallback, stop injection, like, export, handover, restore, teardown, leak scan. During deploy, the owner confirmed the email subscription.

- **Home stack:** both Lambda functions, the tables, the topic, the schedule and the state bucket were verified in eu-west-1.
- **A group in the wrong region is refused at add** (account ID replaced with AWS's example, stack name with its label):
  > `Request 'wrong-group' groups: 'arn:aws:resource-groups:us-west-2:111122223333:group/alertx-smoke-<id4>' is in us-west-2, not in every Candidate's region`
- **Notify across regions:**
  - the Candidates were ap-northeast-1, then us-east-1;
  - the Alert subject was `AleRTX: notify/g4dn.xlarge@ap-northeast-1 available: 1 x g4dn.xlarge in apne1-az2`;
  - the reservation created by the Probe, R12, was created at 18:30:28 and first observed cancelled at 18:30:51;
  - the us-east-1 Candidate also found capacity in a later Cycle (R13, 18:31:22, before the injection started).
- **Fallback across regions, under an injected failure:**
  - **The injection:** FIS action `aws:ec2:api-insufficient-instance-capacity-error`, targeting the Cycle role and scoped to one us-east-1 AZ ID. Experiment E1 ran from 18:31:25 to 18:33:23, and the runner stopped it.
  - **The outcome:**
    - the fallback Request's us-east-1 Candidate got `no_capacity`;
    - its us-west-2 Candidate Held (R14, created 18:32:29);
    - the runner saw the Hold joined to the us-west-2 group, named by name, at 18:33:05, and EC2 showed the membership at 18:33:07.
  - **After a Cycle following the stop,** that Hold was still the only active fallback Hold.
  - **What this shows about FIS:** the [FIS actions reference](https://docs.aws.amazon.com/fis/latest/userguide/fis-actions-reference.html) scopes the action to EC2 API calls made with the target role, and to the given AZ IDs. They don't say whether calls from a Lambda in another region are affected. Here the role's calls from eu-west-1 to us-east-1 got `no_capacity` while the injection was active, and us-east-1 reservations succeeded just before it (18:31:22) and after it (the restore, 18:45). So the injection did reach calls made from another region.
- **`--like` across regions:**
  - the reference reservation was R11 in ap-northeast-1;
  - Hold R15 was in ap-northeast-1, with the reference's attributes;
  - the Handover kept it, and the fixture then cancelled it.
- **Restore (notify-only, multi-region):** 5 reservations created by Probes in 3 regions, each first observed cancelled about 7–23 s after creation. No Hold.
- **Leak scan:** clean in eu-west-1, us-east-1, ap-northeast-1, us-west-2, eu-central-1, ap-south-1 and us-east-2.

## Defects

Each fix landed with a test that fails without it.

### Found by the live runs

1. **The admin policy was missing `scheduler:DeleteSchedule` on `schedule/<name>/*`.** This was a product docs defect, found in run 1 and fixed before run 2.
   - `DeleteScheduleGroup` authorises `DeleteSchedule` against the schedules in the group, but the policy named only the one schedule. So `alertx teardown`, run as the documented admin, failed in `terraform destroy`.
   - An earlier review's independent diff of provider calls had found nothing missing. Only the live destroy as the documented admin showed the gap. The fix is pinned by a policy test (`tests/test_admin_permissions.py`).
2. **The smoke script's Probe check could never match on AWS.** This was a smoke-script defect, not a product one, found in run 1 and fixed before run 2.
   - The CloudWatch Logs filter `{ $.cycle.probes = * }` points a selector at an array. Per the AWS docs, a selector on an array matches nothing.
   - The reservation the Probe created was cancelled 8 s after creation, so the runner's `Probe not cancelled` was a false failure.
   - The fake now applies the AWS selector rules. In the same fix, the Scheduler (`UpdateSchedule`) and SQS fakes became stricter, and one-shot reads became polls.
3. **With `iam_role_path`, teardown couldn't see that the stack's roles were gone.** This was a product docs defect, found in run 2 and fixed before run 3.
   - Once a role is deleted, IAM evaluates `GetRole` and `GetRolePolicy` against the **path-less** role ARN. A policy scoped to `role/<path><name>` gets AccessDenied instead of NoSuchEntity. Teardown rightly treats "unreadable" as "may still exist", so it kept the bucket and stopped.
   - The maintainers confirmed this with two IAM-only tests:
     - **With session policies:** while the role existed, only the pathed ARN was allowed. Once it was deleted, the pathed ARN gave AccessDenied and the path-less ARN gave NoSuchEntity.
     - **With a role under the sandbox's permissions boundary,** granted both forms: once the target was deleted, both reads gave NoSuchEntity. So the boundary wasn't the cause.
   - The path recipe now adds `ReadStackRolesByName`: six reads on the path-less ARNs, and no writes.
   - Teardown's "unreadable" reason now keeps a short, redacted form of AWS's message, for example the policy type that denied the call.
4. **The SNS email confirmation needs a second click.** This was docs, owner feedback in run 1, fixed before run 2. The link opens a page, and the subscription stays `PendingConfirmation` until **Confirm subscription** is clicked there. The README, deploy's message and the configuration guide now say so.

### Found in review between runs

- **A redeploy with the same name right after teardown can fail on S3** (product). A review of the run-1 fixes found it before run 2.
  - S3 can answer `OperationAborted` while it releases a deleted bucket's name.
  - `alertx deploy` now retries for up to 15 minutes, says why, and offers `--state-bucket` as a way round. The retries are tested offline.
  - Runs 3 and 4 redeployed under the default bucket name **without** hitting a conflict.

### Found while preparing the runs (before AWS was touched)

- **The documented admin policy was 7,381 characters** (rendered for a smoke stack), over IAM's 6,144-character limit for one customer-managed policy.
  - It is now **two managed policies**: 4,316 and 4,061 characters at the longest stack name with the sandbox's IAM path.
  - The smoke attaches them the documented way.

## Not covered live

- **A partial Hold that is allocated below its count and then grows:** run 3's partial Hold, the only one, was first observed at 2 of 2. It is covered by the emulator tests.
- **Interruptible reservations:** the account had no ODCRs to allocate them from. Covered offline.
- **Quota filing on `yes`:** the quota was never short, so nothing was filed. Covered offline.
- **The S3 `OperationAborted` retry:** no conflict occurred live. It is covered offline.
- **Workloads launching into a Hold** (Karpenter, EKS Auto Mode, Auto Scaling groups): out of scope here. See the [consumer guide](../consumers.md).

## Every reservation

The end time is when the runner first observed the reservation cancelled. All 20 ended `cancelled`.

| Run | Reservation | Role | Region | Count | Created | First seen cancelled | Estimated USD |
|---|---|---|---|---:|---|---|---:|
| 1 | R1 | fixture reference | us-east-2 | 1 | 08:33:03 | 09:00:27 | 0.240328 |
| 1 | R2 | created by the notify Probe | us-east-2 | 1 | 08:41:07 | 08:41:15 | 0.008767 |
| 2 | R3 | fixture reference | us-east-2 | 1 | 12:42:25 | 13:17:54 | 0.311188 |
| 3 | R4 | fixture reference | us-east-2 | 1 | 16:58:10 | 17:15:01 | 0.147810 |
| 3 | R5 | created by the notify Probe | us-east-2 | 1 | 17:03:29 | 17:03:31 | 0.008767 |
| 3 | R6 | Hold, partial Candidate | us-east-2 | 2 | 17:04:28 | 17:05:45 | 0.022614 |
| 3 | R7 | `--like` Hold (Handover) | us-east-2 | 1 | 17:05:28 | 17:09:17 | 0.033475 |
| 3 | R8 | created by a Probe after restore | us-east-2 | 1 | 17:11:09 | 17:11:16 | 0.008767 |
| 3 | R9 | created by a Probe after restore | us-east-2 | 1 | 17:11:09 | 17:11:16 | 0.008767 |
| 3 | R10 | created by a Probe after restore | us-east-2 | 2 | 17:11:09 | 17:11:16 | 0.017533 |
| 4 | R11 | fixture reference | ap-northeast-1 | 1 | 18:22:30 | 18:51:13 | 0.339971 |
| 4 | R12 | created by the notify Probe | ap-northeast-1 | 1 | 18:30:28 | 18:30:51 | 0.011833 |
| 4 | R13 | created by the notify Probe | us-east-1 | 1 | 18:31:22 | 18:31:31 | 0.008767 |
| 4 | R14 | fallback Hold | us-west-2 | 1 | 18:32:29 | 18:40:29 | 0.070212 |
| 4 | R15 | `--like` Hold (Handover) | ap-northeast-1 | 1 | 18:36:27 | 18:42:51 | 0.075923 |
| 4 | R16 | created by a Probe after restore | us-east-1 | 1 | 18:45:14 | 18:45:21 | 0.008767 |
| 4 | R17 | created by a Probe after restore | us-east-1 | 1 | 18:45:24 | 18:45:40 | 0.008767 |
| 4 | R18 | created by a Probe after restore | ap-northeast-1 | 1 | 18:45:18 | 18:45:40 | 0.011833 |
| 4 | R19 | created by a Probe after restore | ap-northeast-1 | 1 | 18:45:18 | 18:45:40 | 0.011833 |
| 4 | R20 | created by a Probe after restore | us-west-2 | 1 | 18:45:27 | 18:45:40 | 0.008767 |
