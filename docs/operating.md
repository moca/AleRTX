# Operating AleRTX

← [README](../README.md) · [Docs index](README.md)

This page covers the everyday work after `alertx deploy`. It shows how to add Requests, read the status, the Cycle log and the Alerts, release a Hold, and fix common problems.

Words used here:

- A **Request** is one need for capacity, such as "training". It lists one or more **Candidates**, in priority order. A **Notify Request** cancels each reservation it finds, and emails you when a Candidate becomes available. A **hold Request** keeps the first one as a Hold.
- A **Candidate** is an instance type, an instance count and a region. The count is the number of instances, not GPUs.
- A **Probe** is one try to create a capacity reservation for a Candidate.
- A **Cycle** is one scheduled run of AleRTX, every 1 to 60 minutes (default 5). It reads every Request, and probes each Request that can search now. The **Cycle Lambda** is the function that runs it.
- An **Alert** is an email that AleRTX sends when something changes.
- A **Hold** is a reservation that AleRTX keeps for you, until its **Hold end**: a duration, a deadline, or `open` (no end).
- A Candidate is **quota-blocked** when your vCPU quota is too low for its Probe.
- The **cooldown** is the wait after a find, when AleRTX does not probe that Candidate (default 30 minutes).

All terms are in [GLOSSARY.md](../GLOSSARY.md).

## Adding a Request

### With questions

Run `alertx request add` in a terminal and answer the questions. It asks, in this order:

1. The Request: `Request name` and `Mode` (`notify` or `hold`).
2. For a hold Request: `Hold end` (`open`, a duration such as `8h`, or a deadline) and `Instance matching` (`open` or `targeted`). Then `Add tags to each Hold?` (the Hold tags) and the Capacity Reservation groups (how workloads find the Hold).
3. The `Search schedule`.
4. Each Candidate: `Instance type`, `Instance count`, `Region`, `Do you need a specific AZ?`, and, for more than one instance, whether to accept partial capacity. Then `Add another Candidate?`.

Before the questions of a new Candidate, if you own a reservation in the stack's region that AleRTX can copy, the command asks `Copy a reservation you own? (blank for none)`. If you choose none and the Candidate is in another region, it asks again after the region, for your reservations of that type there.

After the region, it reads the type's vCPUs and your free quota through the stack. If the Candidate needs more quota, it shows the increase. When every Candidate is in, it prints the Request's totals and its worst-case daily cost. The totals are vCPUs, and GPUs where AWS reports them.

Then, when the Request passes its checks, it offers to file the quota increase with your login. It files it only if you type `yes` at `File this quota increase? Type yes to file`. AWS can take hours to days to approve an increase ([quota.md](quota.md)).

Last, it prints a one-line summary and asks `Save this Request? Type yes to save`.

### On one line

Every answer is also a flag. With `--yes`, it asks nothing and uses the defaults for what you leave out:

```sh
alertx request add --name g4dn-notify --mode notify --candidate g4dn.xlarge:1:us-east-1 --yes
```

Example output, from an account with no G-family quota:

```text
Family usage: 0 running On-Demand vCPUs outside reservations, 0 reserved vCPUs.
Quota RunningOnDemandGAndVTInstances in us-east-1: 0 vCPUs, 0 free, 4 needed.
Short by 4 vCPUs. Increase RunningOnDemandGAndVTInstances from 0 to 4 vCPUs.
Candidate 1: 4 vCPUs
Request totals (one Candidate): 4 vCPUs
Cost formula (On-Demand rates, without cancellation delays):
  g4dn.xlarge in us-east-1: up to 48 successful Probes/day (1440 minutes / 30-minute cooldown) × 1 instance × 1 minute of On-Demand
g4dn-notify  notify  1. g4dn.xlarge × 1 us-east-1, any AZ
Added Request g4dn-notify (Requests version 1). It's searched from the next Cycle, within its schedule.
```

AleRTX saves the Request, but its Probes stay quota-blocked until AWS raises the quota. The one-line form never files a quota increase. The form with questions offers to, or you can use the [quota commands](quota.md).

A Candidate is `type:count:region`, then optionally `:azid,azid` and `:partial` or `:full`. Repeat `--candidate` for more Candidates, in priority order. Every flag is in [configuration.md](configuration.md#adding-a-request), and examples are in [examples.md](examples.md).

The next Cycle reads the new Request, within one Cycle interval (5 minutes by default). It probes the Request only when it can search: inside its search schedule, outside its cooldown, and with enough quota. You do not need to run `terraform apply`.

### Changing and removing Requests

```sh
alertx request edit <name>   # change a Request
alertx request ls            # list the Requests (read-only)
alertx request rm <name>     # remove a Request
```

To end a Hold and remove its Request, see [Stop a Request](#stop-a-request).

## `alertx status`

`alertx status` shows the stack on one screen. It is read-only. It shows each Request with the last Probe of each Candidate, the active Holds, the pending work and the free vCPU quota. Pending work is what AleRTX must still finish, such as an Alert not yet sent.

This example has two Requests: a hold Request `training` that has its Hold, and a Notify Request that AleRTX has not probed yet. The alert email is not confirmed yet. The IDs and numbers are examples.

```text
Stack alertx: account 123456789012, us-east-1, Probe every 5 min, last Probe 2026-11-28T19:26:00+00:00
Alert email: not confirmed. AWS does not deliver Alerts to this address until you click Confirm subscription in the email from AWS Notifications. To send it again: alertx deploy

Requests:
  g6e-notify (notify, Request id 2): searching
    1. g6e-notify/g6e.xlarge@us-east-1: not probed yet
  training (hold, Request id 1): finished, Hold cr-0123456789abcdef0 active: scheduled to end 2026-11-29T03:26:00+00:00; AWS bills until it ends the reservation
    1. training/g4dn.xlarge@us-east-1: available at 2026-11-28T19:26:00+00:00

Holds:
  cr-0123456789abcdef0  training (Request id 1): g4dn.xlarge × 1, us-east-1, use1-az1, in use: no instances (0 of 1), started 2026-11-28T19:26:49.997496+00:00, ends 2026-11-29T03:26:00+00:00

No pending work.

Free On-Demand vCPU quota:
  us-east-1 Running On-Demand G and VT instances (RunningOnDemandGAndVTInstances): 60 of 64 free
```

A hold Request is finished when it gets its Hold: AleRTX does not search for it again. Its line says whether the Hold may still bill:

- `finished, Hold cr-… active: scheduled to end <end>; AWS bills until it ends the reservation`: the Hold has a Hold end, in UTC. Billing stops when AWS ends the reservation, up to about an hour after the Hold end.
- `finished, Hold cr-… active: open-ended; AWS bills until it ends the reservation. To end it: alertx release <name>`: the Hold has no end, so AWS bills it until AWS ends the reservation. The release command asks AWS to end it; billing stops when AWS has ended it, not when the command runs. With two or more Holds under the name, the command is `alertx release --reservation <id>`. When the account has more than one stack, it also has `--stack <stack>`.
- `active (<n> of <N> instances, may grow)`: a partial Hold that the next Cycles may grow to `<N>`, and AWS then bills each instance that it adds. `<N>` is the smaller of the count the Hold was made for and the count configured now. The phrase appears only while the current Candidate still allows partial capacity and its type, region and AZ ID match the Hold.
- `may still bill (AWS state not read). To end it: alertx release <name>`: the CLI could not read the reservation from EC2. Run `alertx status` again.
- `release started: may still bill until AWS ends it`: `alertx release` sent the cancel, and the next Cycle checks it.
- `finished, Hold ended`: the Hold is no longer billed.

`A hold Probe is not settled yet: AWS may already bill a reservation for <name>` appears below the Holds. A Create was sent, but AleRTX has not seen its result yet. The reservation can exist in AWS before it is under Holds. Run `alertx status` again after the next Cycle.

The `Alert email` line is about the configured alert email only, and appears only when there is something to say. Other subscriptions on the topic do not count. `not confirmed` means that AWS does not deliver Alerts to this address until you confirm. The link in the email is valid for 2 days. After 48 hours, AWS deletes an unconfirmed subscription, so the address shows as not subscribed. `alertx deploy` offers to send it again, or to subscribe it again. `Alert email: <address> is not subscribed to the alert topic` means that no Alert reaches it: run `alertx deploy` to subscribe it again. `Alert email: unknown (<reason>)` means that the CLI could not read the subscriptions, for example without `sns:ListSubscriptionsByTopic`. It also means that the CLI could not tell which address is configured. Then the saved settings (`<name>/terraform.tfvars.json`) are missing, not a JSON object, or not readable. A login that cannot read them, such as the operator policy in [safety.md](safety.md#an-operator-policy), gets `Alert email: unknown (this login cannot read the saved settings)`. The rest of the status is shown in all cases. `Other subscriptions on the topic: <n>` counts the other endpoints, such as an old address that is still pending. With no alert email configured, status says nothing of it.

## `alertx request ls`

`alertx request ls` gives one line per Request, with what it does now. It is read-only. An example:

```text
training  hold  holds 8h  open matching  1. g4dn.xlarge × 1 us-east-1, any AZ  now: holding cr-0123456789abcdef0 until 2026-11-29T03:26:00+00:00
g6e-notify  notify  1. g6e.xlarge × 1 us-east-1, any AZ  now: searching
```

## JSON output

- `alertx status --json` prints the status as data.
- `alertx request ls --json` prints the Requests as the stack stores them. It does not show what each Request does now.

## The Cycle log

Each Cycle writes one `cycle` line to the log of the Cycle Lambda, in the home region. The outcome `no_capacity` is normal: AWS had no capacity at that moment. To read the last 15 minutes of the stack `alertx` (replace `alertx` in the log group with your stack name):

```sh
aws logs tail /aws/lambda/alertx-cycle --region us-east-1 --since 15m
```

What a `cycle` line contains is in [how-it-works.md](how-it-works.md#timing-and-logs).

## Alerts

Each Alert says what happened and what to do:

- **available** (Notify): capacity was there, and AleRTX checked that the reservation ended. If the cancel was slow, this Alert comes later. Launch soon, into a subnet in the AZ ID that the Alert gives, because capacity can go quickly. A "gone" Alert follows when a later Probe finds none. AleRTX does not email again while the Candidate stays available, but AWS bills each find.
- **hold**: AleRTX holds the capacity. The Alert gives the reservation ID, and the Request is finished. With targeted matching, launch into the Hold by its ID or through its group.
- **hold grown**: a partial Hold grew toward its full count.
- **unused hold**: no instance has used the Hold for 60 minutes. The reminder repeats every 6 hours. `alertx deploy` sets both times.
- **hold ended**: the Hold ended at its Hold end, by AWS, or by your `alertx release`. To search again, remove the Request with `alertx request rm` and add it again.
- **group join failed**: a Hold could not join one of its Request's groups. AleRTX keeps the Hold, gives the `aws resource-groups group-resources` command, and tries again each Cycle.
- **quota-blocked**: your quota is too low for the Probe. For the usual quota families, the Alert gives the quota increase command. For others, it gives the EC2 limit message. Find the quota that the message names in Service Quotas, in that region, and raise it. [quota.md](quota.md) shows the steps for the G and VT quota.
- **deadline passed**: a hold Request's deadline passed before it found capacity. The Request stops.

Three other Alerts report a problem. Each one says what to do:

- **tag limit**: a reservation would have more than EC2's limit of 50 tags. Remove some Hold tags with `alertx request edit <name> --untag <key>`, or some extra tags with `alertx deploy`.
- **time zone not known**: the Cycle Lambda does not know the time zone of the search schedule. The Request does not search. Fix the time zone with `alertx request edit <name> --schedule …`.
- **not found after an interrupted Create**: a reservation create call (CreateCapacityReservation) stopped before AleRTX saw its result, and AleRTX cannot find it in AWS. If the reservation exists, it has the tag `alertx:client-token` with the value in the Alert, and AWS bills it. This read-only command looks for it, in the region of the Alert:

  ```sh
  aws ec2 describe-capacity-reservations --region <region> \
    --filters Name=tag:alertx:client-token,Values=<token> \
    --query 'CapacityReservations[].[CapacityReservationId,State,TotalInstanceCount,EndDate]'
  ```

  A row can be a reservation that already ended. An `active` reservation bills. A `pending` one can still become active, so check it again. Any other `State` has ended.

An Alert about one zone gives the AZ ID and, if AleRTX can read it, the zone's name in your account. Alerts also give their Request, on a `Request:` line after the AZ ID.

Every change to the Requests through the CLI also sends a "Requests changed" email. AleRTX sends it after it saves the change. If the email fails, the CLI prints a warning with a command that sends it again. The change can be saved even when the email is missing.

## Releasing a Hold

AWS bills a Hold until its reservation ends. For a timed Hold, that can be up to an hour after its Hold end. `alertx release <name>` requests a cancel now. Check what it prints, as described below the example.

**Before you run it:** releasing asks AWS to cancel the reservation now. Instances that run in it keep running as On-Demand instances, at On-Demand rates.

```text
$ alertx release training
Request:      training (Request id 1)
Reservation:  cr-0123456789abcdef0
Capacity:     g4dn.xlarge × 1, us-east-1, use1-az1
Started:      2026-11-28T19:26:49.997496+00:00
Hold end:     2026-11-29T03:26:00+00:00
In use:       no instances (0 of 1)

Cancelling cr-0123456789abcdef0 ends the reservation now. Instances running in it keep running as On-Demand and are billed at On-Demand rates.
Are you really sure you want to release? Only 'yes' will be accepted: yes
Released cr-0123456789abcdef0: Hold ended (AWS reports it cancelled). The Hold ended email is on its way.
```

- Any answer other than exactly `yes` cancels nothing.
- `--yes` skips the question, for scripts. AleRTX then asks AWS to cancel the reservation without waiting for you.
- `Released cr-…: Hold ended (AWS reports it cancelled)` means that AWS confirmed the cancel, so billing ended. `Release started; the next Cycle verifies it and emails you` means that the cancel is still pending, or that the Hold already ended and only its Alert is pending. Then run `alertx status`. Billing has ended when the reservation ID is no longer under Holds. `a hold_ended Alert to send` under Pending work is only the email. An open-ended Hold has no AWS end date, so AWS bills it until a cancel succeeds.
- One Request name can have more than one Hold. For example, you remove a Request that still has a Hold, and then you add a Request with the same name. In this case, the command lists the Holds and asks you to give `--reservation cr-…`.

To remove the Request or start a new search, see [Stop a Request](#stop-a-request).

## Stop a Request

For a Notify Request or a hold Request that has yet to find capacity, run `alertx request rm <name>`.

After removing a searching hold Request, check `alertx status` after the next Cycle and release any Hold that appears.

A hold Request finishes searching when it gets its first Hold. Ending the Hold never restarts that search. Removing the Request leaves its Hold running.

1. If the Hold has not ended, run `alertx release <name>`. Instances using it keep running at On-Demand rates. For a timed Hold, you can also wait for it to end by itself.
2. Run `alertx status` until the reservation ID is no longer under Holds. This confirms that billing for the Hold has ended. If release prints `Release started`, the cancel or the Hold ended Alert may still be pending.
3. Run `alertx request rm <name>`.

If several Holds have the same Request name, run `alertx release --reservation cr-…` with each reservation ID you want to release. Check each ID with `alertx status`.

**Restarting a search.** Release any active Holds under the name and check that they have ended. Then remove the Request and add it again. Adding it while an old Hold has not ended can create a second billed Hold.

**Stopping everything.** Run `alertx teardown` to remove the stack. Choose to cancel the reservations to end their billing. See [Teardown](teardown.md).

## Troubleshooting

**No emails.** First confirm the email subscription. Open the link in the email from AWS Notifications, then click **Confirm subscription** on the page. Opening the link alone is not enough. Then run `alertx status`, and read the [Cycle log](#the-cycle-log). A `config_missing` or `config_unavailable` log line means that the Cycle found no Requests document it can use ([details](configuration.md#when-the-document-cant-be-read)).

**Every Probe fails.** Check your quota: `alertx status` shows the free vCPUs per region. See [quota.md](quota.md) for the commands.

**A Cycle failed.** The alarm `<stack>-cycle-errors` (for example `alertx-cycle-errors`) emails you when it goes into the ALARM state. While Cycles keep failing, it stays in ALARM and sends no more emails. Read the [Cycle log](#the-cycle-log) for each failure. If only one Request fails, AleRTX writes it to the log and tries it again in the next Cycle.

**Teardown stopped halfway.** Run `alertx teardown` again. Each run checks the state again in AWS. See [teardown.md](teardown.md).

## Am I being charged now?

AWS bills a reservation only while it exists. `alertx status` lists the active Holds.

To list the active or pending reservations of a stack, use this command in each region that you use. Replace `alertx` in `Values=alertx` with your stack name:

```sh
aws ec2 describe-capacity-reservations --region us-east-1 \
  --filters Name=tag:alertx:stack,Values=alertx Name=state,Values=active,pending \
  --query 'CapacityReservations[].[CapacityReservationId,InstanceType,TotalInstanceCount,EndDate]'
```

AWS can still bill you when the result is empty. The command shows only active or pending reservations with the stack's tag, in one region. These can also bill:

- the stack itself, about $0.30 a month;
- instances, which keep running after a Hold ends or after a release;
- reservations that you kept at teardown, because they no longer have the stack's tag;
- capacity that you moved into a reservation of your own;
- a state bucket that you chose;
- S3 data that teardown kept, also in a bucket that AleRTX created ([costs.md](costs.md#what-keeps-billing-after-teardown)).

Prices and worst cases are in [costs.md](costs.md).
