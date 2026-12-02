# Teardown

← [README](../README.md) · [Docs index](README.md)

`alertx teardown` removes a stack that `alertx deploy` made. It needs Terraform 1.10+ and checks it first. It runs with your own AWS login.

Deploy the stack with `alertx deploy` or follow the [manual Terraform setup](configuration.md#manual-setup). Add Requests to the [Requests document](configuration.md#the-requests-document) with [`alertx request add`](configuration.md#adding-a-request).

## Teardown

```sh
alertx teardown            # the account's only stack, or --stack <name>
```

It works from any machine with your login: it finds the stack's record in its state bucket. A stack in a bucket you chose (`alertx deploy --state-bucket`) is found from a machine with no record of it by `--bucket <bucket>`. It never goes through the settings Lambda, because it ends by destroying it. One teardown of a stack runs at a time, and `alertx deploy` refuses to run while one is in progress.

Every run works everything out again from AWS and Terraform, and each action reads AWS first: a run after any interruption picks up where things stand. Each run:

1. **Shows the account, your identity (ARN) and the region,** and asks you to confirm.
2. **Takes the stack's teardown lock**, `<name>/teardown.lock`, and checks no deploy is applying. The lock is an object teardown writes in the state bucket, and removes when the run ends, a run that stops or is declined too (one that dies leaves it: see [Locks](#if-it-stops)). In a versioned bucket, each run leaves versions of it, which the teardown that finishes deletes with the rest of `<name>/`. Only then does it read the stack's record, and find its tables, Lambdas and deployment: nothing it found before the lock counts.
3. **Pauses the stack.**
   - The first run saves the settings it finds: the schedule's state and both Lambdas' reserved concurrency.
   - It disables the schedule and sets both Lambdas, the Cycle and the settings Lambda, to reserved concurrency 0. That also stops `alertx request add`, `release` and the other commands until the teardown is over.
   - It reads the fence back from AWS. Then it waits, timed from that read: the longest Lambda timeout plus a margin, for a Cycle already running, and every live Lease, with a countdown. Every run waits again, a few minutes each time.
4. **Lists every reservation the stack made.**
   - It reads the stack's state: every Hold, Pending release and interrupted Probe of every Request, current or removed. An interrupted Probe's reservation is the one its client token tags, whatever its other tags say, of the type, count and AZ it asked for, and of its Candidate's platform, tenancy and placement group: the Cycle's own rule. Two such reservations stop the teardown. One not found yet is looked for again a Probe frequency later, as the schedule runs now (without a schedule, the frequency first saved, but never less than 5 minutes).
   - It adds every reservation an earlier run decided on, wherever it is now.
   - It scans every enabled region for the `alertx:stack=<name>` tag, in every state that hasn't ended. A region the state names (a Hold's, a Probe's or any Candidate's) that isn't enabled stops it. So does a region the scan can't read: the stop names what it found so far, and the regions it didn't scan.
   - A reservation found several ways is listed once, by its ID. Each line shows its Request (name and Request id), type × count, AZ, platform, tenancy, placement group, state, Hold end and how many instances use it. A Hold whose release already started is marked "being released".
5. **Asks about each reservation that carries the stack's tag**, unless an earlier run decided it already (its decision is the default) or a flag does:
   - **delete**: it cancels the reservation.
   - **leave alive**: it hands the reservation over to you. It removes AleRTX's own tags (every `alertx:*` tag, and `ManagedBy` when its value is `AleRTX`) and keeps your tags (the Request's Hold tags, the Candidate's copied tags and any you added) and its group memberships, the [Capacity Reservation groups](configuration.md#groups) the Cycle joined too. It goes on billing until you cancel it.
   - Teardown never changes a group: it sends no `UngroupResources`, and needs no Resource Groups permission. A cancelled reservation leaves its groups at once: AWS removes it.

   Each reservation's decision is, in this order: `--keep cr-…` (repeatable), else an earlier run's decision, else `--delete-all`, else your answer. What AWS and the state show now comes before all of them:
   - a reservation being released, or a Pending release, can only be deleted, even if an earlier run was to leave it alive;
   - a reservation an earlier run was to leave alive that now carries another stack's tag stops the teardown;
   - a reservation without the stack's tag is left untouched, and named with the command that cancels it.
6. **Shows the plan:**
   - each reservation with its decision ("an earlier run's decision", if it is one), and those it leaves untouched;
   - the Requests it exports, and those under `skipped:`;
   - the Requests it leaves out of the export because their reservation stays alive. For each, by why it stays alive. Handed over: "Its reservation cr-… is now yours. Re-add the Request with `alertx request add` after you cancel cr-… yourself (`aws ec2 cancel-capacity-reservation …`)." Another stack's: "Its reservation cr-… belongs to stack other: untouched; its Request was left out because that reservation stays alive." Without the stack's tag: it was left untouched, and why; cancel it only if it is yours. Restored before then, it would hold a second reservation;
   - each resource `terraform destroy` deletes, with its name in AWS. The plan is made now. It is refused unless it only deletes this stack's own resources: of its module, named as this stack names them;

     The plan uses the settings the last deploy saved. If their `extra_tags` break the current rules (a stack deployed before a rule may have saved some), as `alertx deploy` checks them or as `terraform plan` refuses them, the destroy is planned with `extra_tags = {}`, and teardown says so: "The saved extra_tags break the current rules; the destroy is planned without them (tags don't affect what is destroyed)." Each resource is still checked by its name and ARN;
   - what happens to the state bucket.

   Type exactly `apply`, on every run that has a reservation to act on or a resource to destroy. Anything else, the end of input, or Ctrl-C restores the schedule and concurrency the first run found, but only on a stack where no destroy can have started: every resource of the module still exists, each looked up by its identity (its roles and policies, tables, topic and email subscription, log groups, Lambdas, invoke config and `live` alias, alarm, schedule group and schedule), and no run approved a plan, not even an empty one. One it can't read counts as missing: the stack stays paused, and the message names it. The email subscription may be absent: the module makes it only with an alert email. It restores only this stack's Lambdas, as it finds them now: "Nothing changed; the stack runs again" ("restored as it was", if the stack was disabled already). Otherwise the stack stays paused. Either way, it says what it read back ("Read back: the schedule ENABLED; alertx-cycle reserved concurrency 1; …"), and names each reservation that may bill, with the command that cancels it. If setting the stack back or reading it back fails, it says the restoration is unverified, and still names them.
7. **Acts, reading first, and verifies.**
   - Before each cancel and each tag removal, it records the call in its record as pending, and clears it once the call is verified. Then it checks that the lock is still its own, and last reads the reservation again: one that no longer carries `alertx:stack=<name>` stops it ("cr-… no longer carries alertx:stack=<name>: not cancelled"), as does one to hand over that reads ended now ("cr-… reads cancelled now: not handed over"). A run that finds another run's call pending settles it first (see "If it stops").
   - To delete: a reservation that reads ended twice is left as it is. Otherwise it is cancelled, and counts as cancelled once AWS reports it ended on two reads in a row. One that expired meanwhile is reported as expired.
   - To hand over: before its first write it saves your tags and groups, and the reservation's owner, type and AZ. A reservation that carries `alertx:stack=<name>` loses AleRTX's tags; one that no longer carries it, once the first run saved that record, is only checked. Either way it counts as handed over only once AWS describes it live, without AleRTX's tags, as saved. One that ended, or is gone, is reported so, not handed over. One that carries another stack's tag stops the teardown.
8. **Lists every reservation again**, with the fence read back first. Each live one must be as this run left it: a cancelled one not live, a handed-over one as saved, an untouched one still without the stack's tag. A handed-over one that reads ended now stops it too, and is reported as ended, not as yours. Anything else, a new reservation too, stops the teardown, and the next run asks about it.
9. **Exports the Requests**, as the config table holds them now (`alertx-requests-<stack>-<date>.yaml` in the current directory, or `--export-to`), as `alertx export` writes them, and prints the file's path. Restore them later onto a new stack with `alertx restore <file>`.
   - It never replaces a file. Each run writes its own export: if the default name is taken, the next free `-2`, `-3` and so on. A `--export-to` that exists is refused.
   - It reads the file back, byte for byte, and keeps its SHA-256 in its record.
10. **Runs `terraform destroy`.** The destroy is planned again, and may delete no more than the plan showed. Each resource it deletes must be this stack's by its full identity: its name, and its ARN's account and region, the `email` subscription to the stack's own topic (shown with its address, whatever it is: a deploy that failed may have saved none, or another), the Cycle's unqualified invoke config. Just before it applies, under the deploy lock, in this order:
    - the fence must read back;
    - every reservation is listed and checked again, as in step 8, and the Requests it leaves out of the export must be the same (this can wait a Probe frequency);
    - the lock must still be this run's;
    - each table must still be the one the run planned with;
    - the Requests document must still be the version exported (its current item and its history, read again);
    - last, after every AWS read, the export must read back as written: this run's, or with the config table gone, the earlier run's (unless you typed `destroy without export`). Then it applies at once. What happens to the file from then on is yours, as after teardown finishes.

    It applies with the same staged configuration, account guard and deploy lock as `alertx deploy`.
11. **Removes the state, once AWS shows the stack gone:** `terraform state list`, run after the apply under the lock, is empty, and no resource of the module exists, each looked up by its identity; one it can't read counts as still there. A table or schedule group that reads `DELETING` still exists: teardown waits for DynamoDB to finish a table (120 seconds, its reads' own time counted), or stops. It lists this stack's `<name>/` objects, every version, while it holds the lock, and deletes exactly those, by version ID: never one a deploy or another teardown wrote since. Before each batch it checks the lock is still its own (a run that lost it stops, deleting nothing more), and reads the bucket's versioning again. First it deletes all but the lock, the journal and the stack's record, then the lock, then the journal, and last the record, so a run cut short at any step is finished by `alertx teardown` from any machine. Then, if the stack record read under the lock says `alertx deploy` made the bucket, and nothing else is left in it, it deletes the bucket. A bucket you chose with `--state-bucket`, or one holding anything else, stays.
    - Without a stack record in the bucket, only this machine's record names the bucket. That proves nothing of what is in it now: a bucket of that name may have been made again since. So teardown deletes only its lock and its journal (`teardown.json`), keeps the rest and the bucket, and says so, with the commands to inspect the bucket, to delete each version it kept, and to delete the bucket, each to run only after you verify it's yours. A run cut short between the stack record and the bucket ends the same way.
    - **A bucket without versioning enabled** (suspended, or a stack deployed before `alertx deploy` required it for a bucket you chose): its version IDs are all `null`, so one can't tell this deployment's objects from a later deploy's. Teardown deletes none of `<name>/` and keeps the bucket. It removes only its lock and its journal, each only if it is still the object this run wrote, and names every other version with its `aws s3api list-object-versions … --query "[Versions,DeleteMarkers][] | [?VersionId=='…']"` command, to inspect it (object or delete marker: S3 answers a versioned HEAD of a marker with 405), and its `aws s3api delete-object … --version-id …` command (and the bucket's `delete-bucket`, if AleRTX made it). Versioning that reads otherwise at a later batch keeps the rest the same way, even if it reads Enabled again by the next: what earlier batches deleted stays deleted, the lock and the journal go (the journal only if it is still the one this run wrote; otherwise the run stops), and every other version, the record's and the rest of the journal's too, is named with its command. The bucket stays, even with nothing left to name.
    - **A version named only by `null`** (written while versioning was suspended) names whatever is written there next, and S3 checks a delete's condition only on a key's current version. So teardown never deletes one by its version: it stays and is named with its commands, and so do the record and the bucket. Run those only after you verify the object is yours. The lock and the journal still go by their conditional deletes, on the ETags this run wrote.
    - **A stack record from before deployment IDs** has no `deployment_id`. Two absent IDs prove nothing, so teardown deletes the stack's objects but keeps the bucket, and names it with its `delete-bucket` command.
    - **The bucket it deletes is the one it listed.** Under the lock, teardown reads the bucket's creation date (`ListBuckets`). Just before `DeleteBucket`, after the lock is let go of, it reads it again. If it differs (a bucket deleted and made again under the name) or can't be read (an error, no answer at all, or an answer without the date), the bucket stays and is named with its `delete-bucket` command.

    Last, it removes this machine's record of the stack.

    To deploy the same name again right away: S3 takes a while to release a deleted bucket's name, and `alertx deploy` retries creating it for up to 15 minutes ([S3: conflicting conditional operation](https://repost.aws/knowledge-center/s3-conflicting-conditional-operation)). `--state-bucket <an existing versioned bucket>` skips the wait.

The summary names every reservation still billing: those handed over, and those it left untouched. Each comes with the command that cancels it. A handed-over Hold whose join to one of its Request's groups was pending or failed is named with the command that joins it (`aws resource-groups group-resources --group=<group> …`): the paused stack no longer tries.

`--yes` skips the confirmation and the `apply` prompt, as Terraform's `-auto-approve` does. With `--delete-all --yes`, no question is asked: use it with care. It still keeps some reservations alive, and they go on billing:
- those named by `--keep`;
- those an earlier run decided to leave alive;
- those without the stack's tag, which are left untouched.

`--export-lost` still asks you to type `destroy without export`. The summary names each reservation still billing.

A stack whose first `alertx deploy` was declined or failed can be torn down too. Teardown skips what doesn't exist, still scans for the tag, and destroys whatever Terraform's state holds.

### If it stops

**Run `alertx teardown` again to finish.**

- **Its record.** `<name>/teardown.json` in the state bucket, with a copy on this machine used only once the bucket is gone. It keeps the settings found before the first pause (restored if you decline a first plan), the lock's owner, each decision (only the next run's default), each handover's saved tags and groups, the cancel or tag removal it is about to send (pending until verified), and the last export. It never says what is done: each run checks AWS. It names the deployment it tears down (the stack record's `deployment_id`, or the tables of a stack deployed before that). A record of another deployment is dropped whole: "its settings, decisions, baselines and export are dropped", and this run saves the settings it finds. A record teardown can't read stops it: if you mean to keep the stack, set its schedule state and each Lambda's reserved concurrency back by hand, as the record's `originals` say, before you remove it.
- **Doubt.** Anything in doubt stops it before `terraform destroy`, among them:
  - a cancel AWS doesn't confirm, or tags that stay;
  - a region the tag scan can't read, or a Requests document it can't read;
  - an export that fails, reads back other bytes, or is gone before the destroy;
  - a current Requests document other than its history's latest version, older or newer;
  - a table that still reads `DELETING`;
  - a reservation an earlier run was to leave alive that another stack's tag names now;
  - a fence that doesn't read back;
  - a reservation not as the run left it, a new one, or a destroy plan that grew;
  - any error.

  The stack then stays paused. The message says what to fix, and how each reservation it knows of stands, with the command that cancels any that may still bill. If `terraform destroy` itself fails, run teardown again: it plans the destroy of what is left, shows it, and applies it.
- **A destroy that removed the config table.** Its Requests can't be exported again: a re-run checks the export the earlier run wrote is still there as written, when it plans and again just before it applies. If it is gone, teardown stops with "The export … is gone and the config table was destroyed". Restore the file, or re-run with `--export-lost` and type `destroy without export` to finish without it.
- **A destroy that removed the state table only.** The reservations it named are no longer found through it. The export still leaves out every Request the last export left out ("as the last export left it out"), never fewer.
- **A state bucket that is gone.** Without it there is no lock and no Terraform state, so teardown changes nothing in AWS. If anything of the stack is left (any resource of the module, or one it can't read, or a live reservation of its), it stops, names each reservation with its cancel command, and says how to go on. If nothing is left, it removes only this machine's record of the stack.
- **A call another run may still have in flight.** A teardown whose lock you forced (`--force-unlock`) while it was still running can have one cancel or tag removal on its way to AWS. The next run finds it pending in the record, and describes the reservation twice before deciding anything. A pending cancel means the reservation can only be deleted. If the reservation still reads live, the cancel may yet land: the run stops with "An earlier teardown was cancelling cr-… (region), and it still reads active", keeps the record, names the reservation and doesn't hand it over. Once no other teardown is running, cancel it with the command given, then run teardown again. A pending tag removal only removes AleRTX's own tags, which each later step reads before it acts: the two reads settle it.
- **Locks.** A teardown that stops lets go of its lock. If one died (a crash, a closed terminal), the next says "A teardown is running (…)" and gives the lock's nonce. A lock whose answer was lost on the network, or whose put met a lock (an SDK retry meeting its own write), is read back: if it holds this run's nonce, the run goes on; if it can't be read back, teardown names that nonce. Before each cancel, tag removal, fence or restore write, teardown checks the lock is still its own: one whose lock was taken over stops at once. Check that it isn't running, then re-run with `--force-unlock <nonce>`: it takes the lock over only if it is still that one, so of two recoveries one wins. If a deploy or teardown stopped while it held the deploy lock, teardown says `Deploy in progress` or "A deploy of stack … is applying", and names `s3://<bucket>/<name>/deploy.lock`. Check that no `alertx deploy` or teardown is running, then delete that object and run teardown again.

### Permissions

Teardown needs your administrator login: the rights `terraform destroy` needs to delete every resource of the stack ([docs/safety.md](safety.md#what-the-stack-creates)), and:

| Service | Actions |
|---|---|
| STS | `GetCallerIdentity` (needs no permission) |
| S3, the state bucket | `GetBucketLocation`, `GetBucketVersioning`, `ListBucket`, `ListBucketVersions`, `GetObject`, `PutObject`, `DeleteObject`, `DeleteObjectVersion`, and `DeleteBucket` and `s3:ListAllMyBuckets` (its creation date) if AleRTX made it |
| EventBridge Scheduler | `GetSchedule`, `UpdateSchedule` on `<name>-cycle`, and `iam:PassRole` on the scheduler role, which UpdateSchedule passes again |
| Lambda | `GetFunctionConfiguration`, `GetFunctionConcurrency`, `PutFunctionConcurrency`, `DeleteFunctionConcurrency` on `<name>-cycle` and `<name>-settings` |
| DynamoDB | `DescribeTable` on both tables, `Scan` on both (the config table's, for its history), `GetItem` on the config table |
| Reading the rest of the module | `iam:GetRole`, `iam:GetRolePolicy`, `sns:GetTopicAttributes`, `sns:ListSubscriptionsByTopic`, `logs:DescribeLogGroups`, `lambda:GetFunctionEventInvokeConfig`, `lambda:GetAlias`, `cloudwatch:DescribeAlarms`, `scheduler:GetScheduleGroup`: whether each of its resources exists. With `iam_role_path`, the IAM reads also need the roles' path-less ARNs: [ReadStackRolesByName](admin-permissions.md#adapting-it) |
| EC2 | `DescribeRegions`, `DescribeCapacityReservations`, `CancelCapacityReservation`, `DeleteTags` and `GetGroupsForCapacityReservation` (a handover's group memberships), in every region |

### A stack deployed with your own Terraform

`alertx teardown` finds a stack by the record `alertx deploy` writes. A stack you applied from your own Terraform root has none. Tear it down by hand, in this order. Anything you can't verify is a reason to stop before `terraform destroy`.

1. **Pause it.** Disable the schedule, then set both Lambdas to reserved concurrency 0, and read each back:
   - `aws scheduler update-schedule --group-name <name> --name <name>-cycle --state DISABLED`, with its other settings as `aws scheduler get-schedule` shows them (UpdateSchedule replaces them all);
   - `aws lambda put-function-concurrency --function-name <name>-cycle --reserved-concurrent-executions 0`, and the same for `<name>-settings`;
   - check with `aws scheduler get-schedule` and `aws lambda get-function-concurrency` on each.
2. **Wait.** Wait the longest of the two Lambdas' timeouts, for a Cycle already running. Then wait until no item of the state table has a `lease_until` in the future (`aws dynamodb scan --consistent-read`).
3. **List the reservations.** From the state table, take every item whose `pk` starts with `request#`:
   - every `hold.reservation_id` and `pending_release.reservation_id`;
   - for each `probe_intent`, the reservation tagged `alertx:client-token=<its client_token>` in its Request's region, of its type, count and AZ. Look twice, a Probe frequency apart, before you count it as absent. Two of them: stop and investigate.

   Add every reservation tagged `alertx:stack=<name>` in every enabled region, in any state that hasn't ended.
4. **Decide each one.** Describe it first: act only on one that carries `alertx:stack=<name>` now. Leave one without that tag, or with another stack's, untouched, and note that it may still bill.
   - To delete it: `aws ec2 cancel-capacity-reservation`, then describe it until it reads `cancelled` twice in a row.
   - To keep it: note its tags and `aws ec2 get-groups-for-capacity-reservation` first. Then remove only AleRTX's tags with `aws ec2 delete-tags` (every `alertx:*` key, and `ManagedBy` only when its value is `AleRTX`). Describe it, and check your tags and its groups are as noted.
5. **Export the Requests.** Read the config table's `config` item (a consistent `get-item`), and keep its `doc` somewhere safe. The Requests whose reservation you kept are restored only after you cancel it.
6. **List again.** Repeat step 3. If a reservation appeared that you haven't decided, go back to step 4.
7. **Destroy.** Run `terraform plan -destroy` in your root. Check that it only deletes the stack's resources, then apply it.
