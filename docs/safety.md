# Safety: what AleRTX can touch

← [README](../README.md) · [Docs index](README.md)

AleRTX runs in your account and spends your money, so its rights are narrow. This page lists what the stack creates, what its Lambda may do, and how it avoids double work. The policy itself is in [`terraform/iam.tf`](../terraform/iam.tf).

## What the stack creates

The three IAM roles are account-wide. The other resources are in your home region. Most names include the stack `name` (default `alertx`), as the examples show:

- An EventBridge Scheduler schedule group and schedule (`alertx-cycle`).
- A Lambda function (`alertx-cycle`) and its CloudWatch log group (`/aws/lambda/alertx-cycle`, 30 days by default).
- The settings Lambda (`alertx-settings`), its `live` alias and its log group (`/aws/lambda/alertx-settings`). It is the only writer of the Requests document. See [Who can change the Requests](#who-can-change-the-requests).
- A DynamoDB on-demand table for Request state, with one sparse index (`outstanding`).
- A DynamoDB on-demand table for the Requests document (`<name>-config`), with point-in-time recovery.
- An SNS topic and the email subscription for `alert_email`.
- A CloudWatch alarm (`alertx-cycle-errors`) that emails the same topic when a Cycle fails.
- Three IAM roles: one for the Cycle Lambda, one for the settings Lambda, and one that lets the Scheduler invoke only the Cycle Lambda.

Every taggable resource, and every reservation AleRTX creates, carries `ManagedBy=AleRTX` plus your `extra_tags`. (AWS does not support tags on the SNS subscription or the Scheduler schedule.) Reservations also carry `alertx:stack=<name>`. `alertx deploy`, Terraform and the Cycle reject `extra_tags` keys named `ManagedBy` or starting with `aws:` or `alertx:`, in any case. A second stack in the same account needs a different `name`.

Your `extra_tags` go on every reservation, including Notify Probes. So never select workloads on them ([Hold tags](configuration.md#hold-tags)).

The gate on tag keys is the Request validator and the settings Lambda. Among the [Hold tags](configuration.md#hold-tags) of a Request, they refuse every key that starts with `aws:` or `alertx:`, and `ManagedBy`, in any case. `alertx deploy`, Terraform and the Cycle refuse the same keys in `extra_tags`. IAM is defence in depth, and it blocks less. On Create and its CreateTags, IAM does this:

- The two Allows pin the values `ManagedBy=AleRTX` and `alertx:stack=<name>`, and require `alertx:probe` to be absent (a `Null` condition). IAM compares the key named in `aws:RequestTag/<key>` without case. So `managedby=AleRTX` meets the `ManagedBy` pin, and an `alertx:probe` key in any case fails the `Null` condition.
- Two Denies refuse a Create whose tag keys lack the exact spelling `ManagedBy`, or `alertx:stack`. They do not refuse a case variant beside the exact key.
- A third Deny is a prefix and length filter on the keys as spelled. The reason: the key patterns of IAM match case, and they cannot exclude two keys. It denies `aws:` in every case. For `alertx:`, it denies only lower-case `alertx:` keys whose suffix is not 5 or 12 characters long. These are the lengths of `stack` and `client-token`.

What still passes IAM, and only the validators refuse:

- a lower-case `alertx:` key with a 5- or 12-character suffix, such as `alertx:owner`, other than `alertx:stack`, `alertx:client-token` and `alertx:probe`;
- `alertx:` in another case, such as `ALERTX:team`, of any length, except `alertx:probe` in any case;
- a case variant of an ownership key beside its exact spelling, such as `managedby` beside `ManagedBy`, subject to the value pins. EC2 keeps the two apart, so the reservation carries both.

`alertx deploy` stores Terraform state in its S3 backend. If you deploy with Terraform directly and give no backend configuration, the state stays in `deploy/default/terraform.tfstate` on the machine that you deployed from. Keep that file: teardown and later edits need it. For team use, [store it in S3](configuration.md#team-use-remote-state).

## It never

- runs, stops or terminates an instance;
- deletes anything in DynamoDB;
- changes a reservation that it did not create. IAM lets it modify or cancel only reservations tagged `alertx:stack=<name>`. This limit is the same for the Cycle and `alertx release`;
- creates, changes or deletes a Capacity Reservation group, or removes anything from one: no role has `UngroupResources`;
- caps spending. Use [AWS Budgets](https://aws.amazon.com/aws-cost-management/aws-budgets/) for that.

## What the Lambda may do

| Right | Limit |
|---|---|
| `ec2:CreateCapacityReservation` | Only when the API call carries the tag `alertx:stack=<name>`. Any region, but tag-limited. |
| `ec2:CreateTags` on create | Only as part of `CreateCapacityReservation`. |
| `ec2:CancelCapacityReservation` | Only reservations that carry the tag `alertx:stack=<name>`. IAM tests the tag, not who created the reservation. Any region, but tag-limited. |
| `ec2:ModifyCapacityReservation` | Only reservations that carry the tag `alertx:stack=<name>`. Any region, but tag-limited. IAM grants the whole action; the engine only ever sends a higher instance count for its own partial Hold. |
| EC2 reads | `DescribeCapacityReservations`, `DescribeInstanceTypeOfferings`, `DescribeInstanceTypes`, `DescribeInstances`, `DescribeAvailabilityZones`. These support no resource-level limits. |
| Service Quotas reads | `GetServiceQuota` on EC2 quotas in every region, plus `ListServiceQuotas` and `ListAWSDefaultServiceQuotas`. |
| Resource Groups | `GetGroup`, `GetGroupConfiguration`, `ListGroupResources` and `GroupResources` on this account's groups, in every region. The engine only ever adds a Hold it created to a group its Request names. Nothing else on a group: no `UngroupResources`. |
| `sns:Publish` | Its own topic only. |
| DynamoDB | `GetItem`, `PutItem`, `UpdateItem` on its own state table, and `Query` on its index. Nothing is ever deleted. `GetItem` only on the config table: a Cycle can never rewrite its own Requests. |
| CloudWatch Logs | Write to its own log group. |

It has no right to run, stop or terminate instances, and none outside this list.

IAM would let it cancel any reservation tagged `alertx:stack=<name>`. But the engine cancels only reservations that it recorded itself. Do not put that tag on your own reservations, because the tag also allows Modify.

Why "any region": a saved Create or an unreleased reservation keeps the region where it was probed. If you then move or remove the Request, the next Cycle must still finish that work there. The tag conditions limit these rights to reservations that carry AleRTX's tags.

The Cycle role stays the same when Requests change. When you add a partial hold Request, it can use the existing Modify grant.

## Who can change the Requests

Only the settings Lambda writes the Requests document. `alertx request add` invokes its `live` alias directly, with your own AWS login. No part of AleRTX listens on a network: there is no function URL, no API Gateway and no VPC. The CLI first checks that you are logged in to the account of the stack. It refuses another account.

Before it writes, the settings Lambda checks every Request with the validator of the Cycle. It also refuses a time zone that its runtime cannot resolve. Its runtime is the runtime of the Cycle. It refuses a name that is already in the document. It never writes over a document that it cannot read. It never writes a document that the Cycle could not read.

Each write is conditional on the version that it read. The config table keeps each write in its history. Each write also emails the alert topic: **AleRTX \<name\>: Requests changed (v\<n\>)**. The email gives the op, the name of the Request, the versions and the Request counts. If you get one that you did not cause, someone else can invoke the settings Lambda. Then review who has `lambda:InvokeFunction` on it.

If AleRTX can confirm that a write committed, it emails that write at least once. The Lambda sends the email, or a resend of the same `op_id` sends it. Neither sends it if an `emailed#<op_id>#v<n>` item in the config table says that the email of that commit went out. In that key, `n` is the version that the write committed. That item expires after 30 days (DynamoDB TTL on `expires_at`).

When the reply of a write is lost, the Lambda reads the history item `config#v<n>` that the same transaction wrote. That item keeps the receipt of the write, even after a manual write clears the receipt of the current item.

A resend can email a change again in these cases:
- SNS took the email but its reply was lost;
- the Lambda stopped between the send and its record;
- the record expired;
- the resend commits again, after a manual write cleared the receipts.

If the Lambda cannot read the record, even on a second try, it sends nothing. This way, it does not risk a second email. An email may not have gone out, or the Lambda did not send it. In both cases, `alertx request add` warns you and gives the `--op-id` that sends it.

Sometimes the Lambda cannot tell whether a write committed. This happens when the reply of the write was lost and the Lambda could not read the history. It also happens when the write may still commit later. Then `alertx request add` says that the outcome is unknown, and exits 1. It gives the `--op-id` to run the same command with. That resend settles the outcome.

The append-only `config#v<n>` history is the authoritative record of what was written.

| Right of the settings Lambda | Limit |
|---|---|
| DynamoDB | `GetItem`, `PutItem` and `ConditionCheckItem` on the config table: the document, its history and the `emailed#` items. On the state table, `GetItem`, `BatchGetItem` and a `Query` of the `outstanding` index, to report Holds and pending work. Also `PutItem` and `UpdateItem` on Candidate items only (`dynamodb:LeadingKeys` `request#*`): a release's Lease and the Hold's end, as a Cycle writes them. Nothing is ever deleted. |
| `ec2:CancelCapacityReservation` | `alertx release` only, and only reservations that carry the tag `alertx:stack=<name>`: the same condition as the Cycle's Cancel. See [Releasing a Hold](#releasing-a-hold). |
| EC2 and Service Quotas reads | `DescribeCapacityReservations`, `DescribeInstances`, `DescribeInstanceTypes`, `DescribeAvailabilityZones`, `GetServiceQuota`, `ListServiceQuotas` and `ListAWSDefaultServiceQuotas`, for `alertx status` (a Hold's use, the free vCPU quota) and a released Hold's Alert. |
| `sns:Publish` | The stack's alert topic only: the "Requests changed" email, and the Hold ended Alert of a release. |
| CloudWatch Logs | Write to its own log group. |

The settings Lambda cannot create, modify or tag a reservation. It cannot invoke a Lambda.

### Releasing a Hold

`alertx release <name>` cancels a Hold now, so that it stops billing. The settings Lambda takes the Lease of the Request, as a Cycle does. It runs the same Hold end steps as the Cycle. It cancels the reservation, checks that AWS reports it cancelled, and sends the Hold ended Alert.

A Cycle that starts during the release skips the Request. So the Cancel is sent once, and the Alert is sent once under the Lease. Like every Alert, it is sent at least once. If its Publish succeeds but the reply is lost, the next Cycle sends it again.

AWS may not report the Hold cancelled within the invocation, or the invocation may run out of time first. In both cases, the Hold stays marked released, and the release ends its Lease. The next Cycle then sends the Cancel again if needed. It emails you after it reads the Hold as cancelled.

The CLI first shows the Hold: its Request, reservation ID, type × count, AZ, start, Hold end and whether instances use it. Then it warns that instances in the Hold keep running as On-Demand instances, and AWS bills them at On-Demand rates. It asks you to type exactly `yes`. `--yes` skips the question, for scripts. Use it with care, because the reservation is then cancelled immediately.

Several Holds can match one name. An example is the Hold of a removed Request and the Hold of the same Request added again. Then the CLI lists them and asks for `--reservation cr-…`. It releases only the Hold that you confirmed. If another Hold appears while it asks, it releases nothing.

The trade-off: someone with your operator login can now cancel the Holds of this stack. That person still cannot cancel a reservation of another stack, or a reservation without the tag of this stack. IAM refuses it. That person also cannot cancel a reservation that carries the tag but is not a Hold of this stack. An example is the reservation of a Probe. The settings Lambda cancels only a Hold that its state records. Every release emails the Hold ended Alert.

### An operator policy

Managing Requests, `alertx status` and `alertx release` need the right to invoke the alias. With that right, a login can cancel the Holds of this stack. The CLI also reads your identity (`sts:GetCallerIdentity` needs no permission). It reads the stack record in the state bucket by its key, and never lists the bucket. It takes the region of the bucket from the record of the stack on your machine, if `alertx deploy` ran there. Otherwise it asks S3 (`s3:GetBucketLocation`). `alertx status` also reads the subscriptions of the alert topic (`sns:ListSubscriptionsByTopic`), to warn when the configured alert email is not confirmed. Without that right, it says `Alert email: unknown`. It finds that address in the saved settings (`<name>/terraform.tfvars.json`), which every deploy writes. This policy does not allow that read. Status then uses the address in the stack record, but only if the last deploy wrote it there. A deploy with an older CLI does not, so status says `unknown` until the next `alertx deploy` with this version. To always read the address, also allow `s3:GetObject` on `arn:aws:s3:::alertx-tfstate-123456789012/alertx/terraform.tfvars.json`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ManageRequests",
      "Effect": "Allow",
      "Action": "lambda:InvokeFunction",
      "Resource": "arn:aws:lambda:us-east-1:123456789012:function:alertx-settings:live"
    },
    {
      "Sid": "FindTheStack",
      "Effect": "Allow",
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::alertx-tfstate-123456789012/alertx/stack.json"
    },
    {
      "Sid": "ReadTheAlertEmail",
      "Effect": "Allow",
      "Action": "sns:ListSubscriptionsByTopic",
      "Resource": "arn:aws:sns:us-east-1:123456789012:alertx-alerts"
    },
    {
      "Sid": "FindTheBucketsRegion",
      "Effect": "Allow",
      "Action": "s3:GetBucketLocation",
      "Resource": "arn:aws:s3:::alertx-tfstate-123456789012"
    }
  ]
}
```

To check the [Capacity Reservation groups](configuration.md#groups) of a Request, `request add` and `request edit` need `resource-groups:GetGroup` and `resource-groups:GetGroupConfiguration` on those groups. Without them, the flag form warns and saves the Request with those groups unchecked, unless another check refuses it. The guided form refuses the Request. The alias ARN is the stack output `settings_alias_arn`. Without `s3:ListBucket`, S3 answers `AccessDenied` for a missing record. So the CLI says that the record is missing or unreadable.

`alertx deploy` needs much more, as a separate set of rights. It needs the rights to create every resource above, including IAM roles. It also needs the rights to read and write the Terraform state in the state bucket. Keep those for the deploy role of the cloud administrator: [admin-permissions.md](admin-permissions.md) lists them as two customer-managed policies, to attach together. `alertx teardown` runs with that login too, never through the settings Lambda. Its rights are in [docs/teardown.md](teardown.md#permissions).

## Your own reservations

AleRTX never changes a reservation that it did not create. It creates its own Hold. Workloads use the Hold through open matching, tags or a Capacity Reservation group. It only reads your ODCRs. It reads them to count the vCPUs that they reserve against your quota. It also reads a reference reservation that you name with `--like`, to copy it ([configuration.md](configuration.md#copy-a-reference-reservation)).

## One Cycle at a time

- The Lambda has reserved concurrency 1 (`reserved_concurrency`), so one Cycle runs at a time.
- Neither the Scheduler nor Lambda retries a failed Cycle.
- Each Cycle also takes a short **Lease** on every Request and Candidate it works on. A second, overlapping Cycle skips them. So the Lease keeps Cycles apart even without reserved concurrency.
- A Lease lasts the smaller of 2 minutes and the Probe frequency minus 10 seconds. The Lambda timeout is 5 seconds shorter than the Lease. So the timeout is 45, 105 and 115 seconds at frequencies of 1, 2 and 3 or more minutes.
- The work of a Cycle on one Request takes at most 37 seconds. That is 27 seconds of work, 6 to drain the longest call, 3 for a diagnostic write and 1 to return.
- Every AWS call runs on a bounded worker, and the Lambda waits for all of them before it returns. So no call can resume in a later Cycle.

**Low Lambda concurrency quota.** In a new account, Lambda may have no concurrency left to reserve, because it keeps 100 unreserved. Then even a reserved concurrency of 1 makes the apply fail. Deploy the Lambda without reserved concurrency: `alertx deploy --reserved-concurrency null`, or `reserved_concurrency = null` in your own Terraform root. The Lease still stops overlapping Cycles from probing the same Request.

## Spending guards

- **AleRTX checks the quota before each Probe.** If the quota is short, AleRTX sends one "fix your quota" Alert, not a failing Probe each Cycle.
- **There is no spending cap.** A Hold bills until it ends, and an open-ended Hold never ends by itself. Set an [AWS Budgets](https://aws.amazon.com/aws-cost-management/aws-budgets/) alert.
- **A Notify reservation has an end date** one hour after the Probe, as a fallback. AWS ends it within about another hour. So an interrupted Cycle cannot leave it billing for long.
- **AleRTX tracks every Hold until it sees the Hold released**, even after you remove its Request. Removing a hold Request does not release its Hold. AleRTX tries to end the Hold at the first Cycle after its end time. While the Hold is unused, you get reminders.
- **A saved Create blocks a new one.** When the reply of a Create is lost, AleRTX replays the Create or looks it up. It never sends it as a new Create. See [Recovery](how-it-works.md#recovery-of-interrupted-work).
- **A failed Cycle emails you** through the `alertx-cycle-errors` alarm, on the `Errors` metric of the Lambda. While Cycles keep failing, the alarm stays raised and sends one email. A Request that fails alone is *transient*. The Cycle still succeeds, so it raises no alarm. The failure shows in the `cycle` log line and in the `last_error` of the Request.
- **Teardown stops AleRTX's spending**, except for the reservations you choose to leave alive. These keep billing.

## Teardown threat model

`alertx teardown` ([docs/teardown.md](teardown.md#teardown)) is the command most likely to lose a Request or leave a reservation billing. It is built to be safe against:

- **A crash or interruption at any point**, followed by a re-run from any machine. No record says what is done. Each run learns everything again from AWS, and each action reads first.
- **AleRTX's own concurrent components**: the Cycle, the settings Lambda (`release`, `request add`), `alertx deploy`, and another `alertx teardown`. The fence, the locks and the checks just before the apply keep them apart. Teardown finds the tables, Lambdas and deployment of a stack only under the teardown lock.
- **AWS eventual consistency and transient errors.** An absence counts only after two reads, a Probe frequency apart. That frequency is the one at which the schedule runs now. An end counts only after two reads in a row. A table that reads `DELETING` still exists. An error stops the run, and the stop message names every reservation that may bill.
- **Honest operator mistakes**, among them:
  - a deleted or moved export file;
  - a run from another laptop;
  - declining, or Ctrl-C, at any prompt;
  - a partial or failed first deploy;
  - a half-finished destroy;
  - a redeploy between runs;
  - a deleted state bucket.

  None of them can lose a Request without the typed `destroy without export`. None of them can leave a reservation billing without its cancel command. And none of them can restart a half-destroyed stack.

Three boundaries of these guarantees:

- **The export.** Teardown verifies the export file as the **last read before `terraform apply`**. Every AWS read comes before it, and nothing comes between it and the apply. After that, during or after the apply, the file is the responsibility of the operator. This is exactly as after teardown finishes.
- **Drift after the last read.** A change made directly in AWS after the last read of a fact can go unseen. This is true even while teardown is still checking other facts. The fence and drain keep the Cycle and the settings Lambda out. The locks keep other cooperating deployments and teardowns out.

  Someone can tag a reservation for the stack after teardown scanned its region. Then a successful destroy can leave that reservation billing, without naming it. The teardown of a later deployment with the same name finds it by its tag. If someone removes the fence, the destroy still deletes both functions. It can also delete a replacement table. Or it can delete a later Requests version, while the export keeps the version that it read.
- **A superseded worker.** A teardown can lose its lock while it is still running, for example after a mistaken `--force-unlock` by an operator. Such a teardown can have **one AWS call already in flight**. A successor **settles** any such pending mutation before it reports an outcome that the call could contradict. Each run records its Cancel or DeleteTags in the journal as pending before it sends the call. A pending Cancel means that its reservation can only be deleted. If the successor cannot settle the call, it keeps the journal, names the reservation and stops.
  - **Cleanup's in-flight call** is a delete, by version ID, of versions that this run listed under its lock. The version IDs bind the delete to those objects only where a version ID names one object. So `alertx deploy` requires versioning Enabled on a bucket that you choose. If a bucket is not versioned at cleanup, teardown deletes nothing of the stack in it, only the lock and the journal. It deletes each of these two only on the ETag that this run wrote. Teardown names the rest, with its commands.

    A stack record without a `deployment_id` does not identify the deployment. So teardown keeps its bucket and names it.
  - **The final `DeleteBucket`** runs after teardown no longer holds the lock, so no lock binds it. Teardown binds it to the bucket that it owned, by the creation date of the bucket. Teardown reads that date under the lock, and again just before `DeleteBucket`. A bucket made again with the same name has a later date, so teardown keeps it. Teardown also keeps a bucket whose date it cannot read.

    The remaining risk is the gap between that second read and `DeleteBucket`: a single call. If someone deletes the bucket and makes it again, empty, within that gap, teardown would delete it.

AleRTX supports the `aws` partition only. `alertx deploy` refuses a home region in another partition. Teardown binds every resource that it destroys to an `aws` ARN.

**Out of scope: deliberate tampering with AleRTX's own records**, by someone who already holds admin rights. These records are the journal in S3, the stack record, the config and state items, and the Terraform state. Such a person can cancel or keep reservations directly. Teardown reads these records as **untrusted defaults**: no content of them can cause an unsafe action. Teardown validates their shape strictly, but it does not defend against forgery. Examples of this excluded class:

- editing by hand the owner keys of a saved decision, which changes what the export leaves out;
- pointing the journal's export entry at another file, with that file's digest;
- restoring an older current Requests document while newer history is in place. Teardown does stop on that, because the check is cheap. But it guarantees nothing against an editor of the table;
- editing the saved Probe frequency in the journal. The wait between lookups follows the schedule as it runs now. Without a schedule, the wait is never shorter than the default.

## Strict accounts

Some accounts allow IAM roles only under a path or with a permissions boundary. For those accounts, pass `--iam-role-path` and `--permissions-boundary-arn` to `alertx deploy`. Or set `iam_role_path` and `permissions_boundary_arn` in your own Terraform root ([configuration.md](configuration.md#using-the-module-directly)). The policy of the admin for both: [admin-permissions.md](admin-permissions.md#adapting-it).

Why it works this way: [ADR 0011](adr/0011-holds-reach-workloads-through-tags-and-groups.md), [ADR 0013](adr/0013-release-cancels-through-the-settings-lambda.md), [ADR 0014](adr/0014-teardown-in-the-cli.md).

Next: [The admin's AWS permissions](admin-permissions.md)
