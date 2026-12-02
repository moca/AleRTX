# AleRTX

**Get an email when AWS has the GPU capacity you need, or let AleRTX reserve it.**

[![Offline checks](https://github.com/moca/AleRTX/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/moca/AleRTX/actions/workflows/checks.yml?query=branch%3Amain) · [Release notes](https://github.com/moca/AleRTX/releases)

AWS has no API that says "4 GPUs are free now". You must reserve them to know. A capacity reservation reserves one instance type in one Availability Zone. Every few minutes, AleRTX tries to create one (a Probe), from a stack (AleRTX's AWS resources) in your account ([how it works](docs/how-it-works.md)).

- **Notify** (default): when a Probe finds capacity (a find), AleRTX cancels the reservation and emails you. AWS bills at least [60 seconds](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-pricing-billing.html) per find. If capacity stays free, AleRTX finds it again every 30 minutes (default), with no new email. At 60 seconds each, that is $1.49 a day for g6e.xlarge in us-east-1 ([costs](docs/costs.md#worked-examples)).
- **Hold:** AleRTX keeps the reservation (a Hold) until the end you choose. AWS bills it at the On-Demand rate, even when unused.

> [!IMPORTANT]
> **AleRTX creates real AWS charges and has no spending limit.** A Probe with no find costs nothing. A hold Request creates a billed Hold at a find, without asking you.
>
> AleRTX never launches instances, and changes only its own reservations. `alertx release <name>` requests a cancel. After teardown, instances, kept reservations, moved capacity and S3 data can still bill ([list](docs/costs.md#what-keeps-billing-after-teardown)). Create an [AWS Budgets](https://aws.amazon.com/aws-cost-management/aws-budgets/) alert.
>
> Prices and worst cases: [docs/costs.md](docs/costs.md). Safeguards: [docs/safety.md](docs/safety.md).

## Get started

You need [uv](https://docs.astral.sh/uv/getting-started/installation/), [Terraform](https://developer.hashicorp.com/terraform/install) 1.10 or later, and an AWS login that can create IAM roles ([permissions](docs/admin-permissions.md)).

```sh
uv tool install 'git+https://github.com/moca/AleRTX@v2.1.1'
```

1. **Deploy the stack.** The stack is the set of AWS resources that AleRTX uses in your account. It has two Lambdas. A schedule runs the Cycle Lambda. The CLI calls the settings Lambda. The stack also has two tables, an alert topic, an alarm and IAM roles. `alertx deploy` creates it with Terraform.

   ```sh
   alertx deploy
   ```

   The command asks for a stack name and a home region, where the stack runs. It shows your AWS identity and asks you to confirm it. Then it asks for the stack settings and shows the Terraform plan. Until you approve the plan, it changes only its [state bucket](docs/deploy.md#the-state-bucket). That bucket holds the Terraform state and a stack record.

   You will see `run: alertx request add` at the end.

2. **Confirm the email.** Open the link in the email from AWS Notifications, then click **Confirm subscription**. Opening the link alone is not enough.

   You will see "Subscription confirmed!".

3. **Add your first Request.** A Request is one need for capacity. It lists one or more Candidates. A Candidate is one way to meet the need: an instance type, a count and a region (`type:count:region`). This first Request is a Notify Request for 1 × g6e.xlarge in us-east-1.

   ```sh
   alertx request add --name first --mode notify --candidate g6e.xlarge:1:us-east-1 --yes
   ```

   If your vCPU quota is too low, the Request waits ([quota](docs/quota.md)).

   You will see `Added Request first`. When AleRTX finds capacity, you get an Alert email:

   <details>
   <summary>A real Alert email</summary>

   ```text
   Subject: AleRTX: smoke-g4dn/g4dn.xlarge@us-east-2 available: 1 x g4dn.xlarge in use2-az1

   Capacity for Candidate 'smoke-g4dn/g4dn.xlarge@us-east-2' is available right now.

   Instance type: g4dn.xlarge
   Count: 1
   Region: us-east-2
   AZ ID: use2-az1 (us-east-2a in your account)

   Launch into a subnet in AZ ID use2-az1 (us-east-2a in your account).
   AleRTX released the Probe's capacity reservation at once; launch soon, capacity can go quickly.
   On-Demand prices: https://aws.amazon.com/ec2/pricing/on-demand/
   ```

   This email is from an earlier version, without the `Request:` line.

   </details>

4. **Check that it runs.** AleRTX works in Cycles. A Cycle is one scheduled run, every 5 minutes by default. Each Cycle checks the schedule, cooldown and quota, then probes the Candidates that can search.

   ```sh
   alertx status
   ```

   You will see your Request as `searching`, `quota-blocked`, or `cooldown until …`. A Notify find starts a cooldown: a wait for that Candidate (default 30 minutes). To stop this test, run `alertx request rm first`.

## Use cases

AleRTX does not pick the instance type. Use the type that your workload needs. g6e.xlarge costs $1.861 an hour in us-east-1 and $2.327 in eu-central-1 (On-Demand, 2026-12-02, [AWS](https://aws.amazon.com/ec2/pricing/on-demand/)).

**A second Hold.** A removed Request can keep its Hold. A new hold Request with the same name can then create a second, billed Hold.

**Scripts and `--yes`.** Each `alertx request add` command below ends with `--yes`, so it asks no questions. It still prints the cost formula and any second-Hold warning, then saves the Request. If the command cannot look up a Candidate, it prints `Assessment unavailable` in place of the formula. If only the quota check fails, it prints `Quota not checked`, and then the formula. Without `--yes`, in a terminal, the command asks the same things as questions.

**When billing stops.** A Hold end is the time when a Hold should end: a duration, a deadline, or never (open-ended). A duration counts from the start of the Cycle that first sends the successful Create. After the Hold end, the next Cycle tries to cancel the Hold, and billing stops when the cancel succeeds. With the default schedule, that is usually within 5 minutes. If the cancel fails, AWS ends a Hold with a duration or a deadline within about one hour after the Hold end. An open-ended Hold has no AWS end date, so AWS bills it until a cancel succeeds ([why](docs/costs.md#when-billing-starts-and-stops)).

### Inference: keep a GPU until you release it

Keep 1 × g6e.xlarge for an inference service, with a second region as a fallback.

```sh
alertx request add --name inference --mode hold --ends open \
  --candidate g6e.xlarge:1:us-east-1 --candidate g6e.xlarge:1:us-east-2 \
  --tag gpu-pool=inference --yes
```

AleRTX tries each `--candidate` in order. Here, us-east-2 is the fallback, so your service must work in either region. The tag lets Karpenter select the Hold ([how](#eks-with-karpenter-or-eks-auto-mode-select-the-hold-by-tag)).

- **Billing starts** when AleRTX finds capacity.
- **Billing stops** when `alertx release inference` prints `Released`. If it prints `Release started`, the cancel can still be pending, and AWS can still bill the Hold. Then run `alertx status` until the reservation ID is no longer under Holds. This Hold is open-ended, so AWS has no end date for it. AWS bills it until a cancel succeeds ([why](docs/costs.md#when-billing-starts-and-stops)).
- **Cost:** about $1,340 for 30 days in us-east-1. If the Hold is in us-east-2, use the rate of that region.
- **Check:** `alertx status` lists the Hold under Holds. After a release, it no longer lists it.

### Training: hold GPUs for 8 hours

Hold 4 × g6e.xlarge for a training run of 8 hours.

```sh
alertx request add --name training --mode hold --ends 8h --partial \
  --candidate g6e.xlarge:4:us-east-1 --yes
```

With `--partial`, your team can start with fewer instances. In each zone in turn, AleRTX tries 4, then 2, then 1, until one succeeds. It skips a count that your free quota does not allow. In later Cycles, AleRTX tries to grow the Hold toward 4, if quota and capacity allow it.

- **Billing starts** at the first find, even a partial one.
- **Billing stops** when a Cycle cancels the Hold after the 8 hours. If the cancel fails, AWS ends the Hold within about one hour after the end ([why](docs/costs.md#when-billing-starts-and-stops)). Growth does not move the end. So capacity added later is held for less than 8 hours.
- **Cost:** about $59.55 for 4 instances in us-east-1.
- **Check:** `alertx status` lists the Hold under Holds.

<details>
<summary>Interactive output</summary>

```text
Cost formula (On-Demand rates, without cancellation delays):
At most one Candidate can hold.
  g6e.xlarge in us-east-1: 8 hours × 4 instances × hourly On-Demand rate in total
training  hold  holds 8h  open matching  1. g6e.xlarge × 4 us-east-1, any AZ, partial
Save this Request? Type yes to save [no]: yes
```

</details>

### Interactive development: start your stopped instance in the morning

Hold capacity on a weekday morning, so that your stopped instance can start.

You stop your g6e.xlarge every evening. Some mornings, AWS cannot start it (`InsufficientInstanceCapacity`). Its disk is in one zone, and only capacity in that zone helps.

**One Hold per Request.** A hold Request stops searching after its first Hold. So AleRTX never makes a second Hold by itself. With `MON-FRI`, the Request searches each weekday morning until it makes its first Hold. For another day, wait until `alertx status` no longer lists the Hold. Then run `alertx request rm dev` and add the Request again.

**The second-Hold warning is expected here.** Adding or restoring `dev` less than 123 seconds after removal asks for confirmation because a Cycle that already read `dev` may still make a Hold. If the removed `dev` still has a Hold, adding it again prints: `Request 'dev' removed earlier still holds cr-… until …; this new Request searches separately and may make a second Hold.` With `--yes`, it then saves the Request. The next weekday search window opens at 08:00. Wait for the old Hold to end before adding `dev` again.

**One-time setup.** A [Capacity Reservation group](#what-a-capacity-reservation-group-is) is a named list of reservations. Create one with the AWS CLI. Do not use the console: it creates the wrong group type.

```sh
aws resource-groups create-group --region eu-central-1 --name dev-gpu \
  --configuration '{"Type":"AWS::EC2::CapacityReservationPool"}' \
    '{"Type":"AWS::ResourceGroups::Generic","Parameters":[{"Name":"allowed-resource-types","Values":["AWS::EC2::CapacityReservation"]}]}'
```

Make the group the instance's target. Never target a single reservation ID. When that reservation ends, the next start fails.

```sh
aws ec2 modify-instance-capacity-reservation-attributes --region eu-central-1 \
  --instance-id i-0123456789abcdef0 \
  --capacity-reservation-specification 'CapacityReservationTarget={CapacityReservationResourceGroupArn=arn:aws:resource-groups:eu-central-1:111122223333:group/dev-gpu}'
```

Find the AZ ID of the instance's zone. The first command gives the zone name. The second gives the AZ ID of each zone.

```sh
aws ec2 describe-instances --region eu-central-1 --instance-ids i-0123456789abcdef0 \
  --query 'Reservations[].Instances[].Placement.AvailabilityZone'
aws ec2 describe-availability-zones --region eu-central-1 --query 'AvailabilityZones[].[ZoneName,ZoneId]'
```

**Each day that you need the instance.** Add the Request, with the instance's AZ ID in place of `<AZ ID>`:

```sh
alertx request add --name dev --mode hold --ends 9h --matching targeted --group dev-gpu \
  --schedule 'MON-FRI 08:00-10:00 Europe/Paris' --candidate g6e.xlarge:1:eu-central-1:<AZ ID> --yes
```

- **Billing starts** at the find, between 08:00 and 10:00.
- **Billing stops** when a Cycle cancels the Hold after the 9 hours. If the cancel fails, AWS ends the Hold within about one hour after the end ([why](docs/costs.md#when-billing-starts-and-stops)). To end the Hold earlier, run `alertx release dev`.
- **Cost:** about $20.94 for the 9-hour Hold in eu-central-1. After the Hold ends, the instance keeps running, and AWS bills it at On-Demand rates. Stop the instance when your work ends, also when the Hold ends on schedule.
- **Check:** when the Alert email about the new Hold arrives, check that `alertx status` shows `group dev-gpu: joined`. If you start the instance before the join, it runs On-Demand, and AWS also bills the unused Hold. If `not joined yet` shows a command, run it. If it shows no command, wait for the next Cycle, and check again.

When the group shows `joined`, start the instance:

```sh
aws ec2 start-instances --region eu-central-1 --instance-ids i-0123456789abcdef0
```

### Launch or event day

Hold 4 × g6e.xlarge until the end of a launch day, a class or a hackathon.

A Request has no start time. So AleRTX cannot guarantee capacity at a future time. A search schedule only limits when AleRTX searches. A few days before the event, add a hold Request with a Hold end after the event:

```sh
alertx request add --name launch --mode hold --ends 2026-12-10T23:00:00+01:00 \
  --candidate g6e.xlarge:4:us-east-1 --yes
```

- **Billing starts** at the find, which can be days before the event.
- **Billing stops** when a Cycle cancels the Hold after the deadline. If the cancel fails, AWS ends the Hold within about one hour after the end ([why](docs/costs.md#when-billing-starts-and-stops)).
- **Cost:** about $179 for each early day, for 4 instances in us-east-1.
- **Check:** `alertx status` lists the Hold under Holds. If AleRTX finds nothing before the deadline, the Request stops with one "deadline passed" Alert.

### Maintenance window

Hold extra capacity for a node update on Saturday, from 02:00 to 06:00. The EKS node group launches its instances through the Capacity Reservation group `eks-gpu` ([setup](docs/consumers.md#capacity-reservation-groups)).

This does not guarantee capacity either. The schedule only limits when AleRTX searches.

```sh
alertx request add --name node-update --mode hold --matching targeted --group eks-gpu \
  --schedule 'SAT 02:00-06:00 Europe/Paris' --ends 2026-12-05T06:00:00+01:00 \
  --candidate g6e.xlarge:2:eu-central-1:euc1-az1,euc1-az2 --yes
```

The two AZ IDs are alternatives, in order. The Hold is in the first zone with capacity, and in one zone only. For capacity in both zones, add one Request per zone.

Add the Request in the week before the update. If you add it earlier, AleRTX can create the Hold on an earlier Saturday. AWS then bills that Hold until the deadline.

- **Billing starts** at the find, inside the window.
- **Billing stops** when a Cycle cancels the Hold after the deadline. If the cancel fails, AWS ends the Hold within about one hour after the end ([why](docs/costs.md#when-billing-starts-and-stops)).
- **Cost:** for a Hold found at 02:00 on the update Saturday, about $18.62 for 2 instances in eu-central-1. A find on an earlier Saturday also bills until the deadline: about $782 more for each week.
- **Check:** when the Alert email about the new Hold arrives, check that `alertx status` shows `group eks-gpu: joined`.

[More examples →](docs/examples.md)

## Use the capacity in your workloads

A Hold helps only if your workload's instances use it. They find it in one of three ways:

| Your workload | How it finds the Hold | Request flag |
|---|---|---|
| Launches with the default preference `open` and no target (EC2, Auto Scaling, EMR, ParallelCluster, Batch) | Open matching | `--matching open` (default) |
| Karpenter 1.3+ and EKS Auto Mode | A tag selector | `--tag key=value` |
| Launches that target a group (Auto Scaling, EKS managed node groups, ECS, Batch, ParallelCluster, PCS, EMR, a stopped instance) | A Capacity Reservation group | `--group NAME` |
| An `instant` EC2 Fleet with `use-capacity-reservations-first` | Open matching, or a group | `--matching open` or `--group NAME` |

- **Open matching:** a launch uses the Hold if it has the same instance type, platform, AZ and tenancy. If the Hold is in a placement group, the launch must be in it too. The launch must have the preference `open`, and no target. Other workloads in that zone can use the Hold too.
- **Targeted** (`--matching targeted`): only a launch that targets the Hold's ID or its group uses the Hold ([all conditions](docs/consumers.md#open-matching), [AWS](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-concepts.html)).
- **`--like cr-…`** copies these from your reservation to the Hold: the type, AZ, platform, tenancy, placement group and user tags. AleRTX only reads your reservation.

### What a Capacity Reservation group is

A [Capacity Reservation group](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-groups.html) is a named list of reservations. A launch that targets the group's ARN uses any reservation in it that matches and has room. When none has room, the launch runs On-Demand, unless its preference is `capacity-reservations-only`. When a Hold of a Request with `--group` is active, AleRTX adds it to the group. So you do not change your launch settings when a Hold starts or ends.

AleRTX never creates or deletes a group. `alertx status` shows if a Hold joined its group. Create the group once in each region, with the AWS CLI. The console makes groups that launches cannot target.

```sh
aws resource-groups create-group --region us-east-1 --name gpu-training \
  --configuration '{"Type":"AWS::EC2::CapacityReservationPool"}' \
    '{"Type":"AWS::ResourceGroups::Generic","Parameters":[{"Name":"allowed-resource-types","Values":["AWS::EC2::CapacityReservation"]}]}'
# a new Request; give the AZ IDs where your workload has subnets
alertx request add --name training-asg --mode hold --ends 8h --group gpu-training \
  --candidate g6e.xlarge:4:us-east-1:use1-az1,use1-az2 --yes
```

If the template targets a reservation ID now, do not replace the ID yet. First check that the group has a matching reservation ([switch in this order](docs/consumers.md#switching-a-launch-from-one-reservation-id-to-a-group)). Then put the group's ARN in the launch template:

```json
"CapacityReservationSpecification": {
  "CapacityReservationTarget": {
    "CapacityReservationResourceGroupArn": "arn:aws:resource-groups:us-east-1:111122223333:group/gpu-training"
  }
}
```

An Auto Scaling group uses this setting only if two things are true ([check yours](docs/consumers.md#auto-scaling-groups)):

- its own preference is `default`;
- it has no distribution segments (in its mixed instances policy).

### EKS with Karpenter or EKS Auto Mode: select the Hold by tag

Karpenter and EKS Auto Mode select reservations by tag, not by group. Use `--tag` to give the Request tags for its Holds. AleRTX puts them on each Hold, and never on Notify reservations.

```sh
# a new Request; give the AZ IDs where your cluster has subnets
alertx request add --name training-eks --mode hold --ends 8h --tag gpu-pool=training \
  --candidate g6e.xlarge:4:us-east-1:use1-az1,use1-az2 --yes
```

```yaml
# Add to your EC2NodeClass (Karpenter) or NodeClass (EKS Auto Mode)
spec:
  capacityReservationSelectorTerms:
    - tags:
        gpu-pool: training
---
# Add to the NodePool whose nodeClassRef names that class
spec:
  template:
    spec:
      requirements:
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["reserved", "on-demand"]
```

These are only the fields to add: [full manifests](docs/consumers.md#karpenter).

- **Karpenter 1.3 to 1.5:** enable the `ReservedCapacity` feature gate. From 1.6, it is enabled by default.
- **New Holds:** Karpenter checks for matching reservations every minute. So it uses a new Hold, and you change nothing.
- **EKS Auto Mode:** when any NodeClass has selector terms, each NodeClass uses only the reservations that its own terms select.
- **Select on Hold tags only.** Never select on the stack's `extra_tags`, because Notify reservations have those tags too.

When a Hold ends, running instances continue at On-Demand rates. Tests in a real AWS account checked that a Hold gets its tags and joins its group. They did not run Karpenter, EKS Auto Mode or an Auto Scaling group against a Hold ([all workloads](docs/consumers.md)).

## Stop a Request

For a Notify Request or a hold Request still searching, run `alertx request rm <name>`.
After removing a searching hold Request, check `alertx status` after the next Cycle and release any Hold that appears.

For a hold Request with a Hold, follow these steps in order. Removing the Request leaves its Hold running.

1. Run `alertx release <name>`. Instances using the Hold keep running at On-Demand rates.
2. Run `alertx status` until the reservation is no longer under Holds. Billing for the Hold has then ended.
3. Run `alertx request rm <name>`.

Do not add a Request with the same name while an old Hold has not ended. AWS can bill you for two Holds.

For timed Holds and other cases, see [Stop a Request](docs/operating.md#stop-a-request).

## Everyday commands

**Remove the stack.** `alertx teardown` asks whether to cancel or keep each undecided reservation with the stack's tag. It cannot keep a reservation that is already being released. AWS bills each reservation that you keep. The summary at the end names each found reservation that can still bill, with the command that cancels it. After the teardown, remove the CLI with `uv tool uninstall alertx`.

```sh
alertx status                 # the stack on one screen (read-only)
alertx request ls             # the Requests and what each does now (read-only)
alertx request edit <name>    # change a Request
alertx request rm <name>      # remove a Request (its Hold stays: release it)
alertx release <name>         # request a cancel of a Hold
alertx teardown               # remove the stack
```

More: [docs/operating.md](docs/operating.md).

## Is it safe in my account?

- **It never launches instances.** It cannot run, stop or terminate them.
- **It changes only its own reservations.** These are the reservations with the tag `alertx:stack=<name>`.
- **Other logins can create billed Holds.** Any login that can invoke the stack's settings Lambda can add a hold Request ([who can](docs/safety.md#an-operator-policy)).
- **Every Request change sends an email.** If the email fails, the CLI says so, and the change stays saved.
- **If Cycles fail, you get an email.** The alarm `<stack>-cycle-errors` emails you once, when it enters ALARM.
- **It has no network endpoint.** The CLI uses your login, and works only in the stack's account.

Details: [docs/safety.md](docs/safety.md).

## AleRTX and other AWS capacity options

AWS has several ways to get GPU capacity. AleRTX is one tool among them: it automates the retries for an On-Demand Capacity Reservation. Often, an AWS option fits better. AWS advises you to "[start with the least restrictive option and move toward reserved capacity when availability or timing becomes critical](https://aws.amazon.com/blogs/machine-learning/secure-short-term-gpu-capacity-for-ml-workloads-with-ec2-capacity-blocks-for-ml-and-sagemaker-training-plans)". In AleRTX, Notify is the default. You choose Hold when you want to keep, and pay for, the capacity.

### Capacity Reservation Fleets

A [Capacity Reservation Fleet](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/cr-fleets.html) is one request that reserves capacity across several instance types, up to a total target that you set. If AWS does not have enough capacity when you create the Fleet, the Fleet continues to try until it reaches the target. Then it tries to maintain that capacity: if one of its reservations is cancelled, the Fleet tries to create a new one. The Fleet itself costs nothing extra. AWS bills each reservation that the Fleet creates.

So a Fleet tries to keep capacity. AleRTX finds capacity and then stops: a hold Request ends at its first Hold.

| You need | Capacity Reservation Fleet | AleRTX |
|---|---|---|
| Steady capacity, with lost reservations replaced | Yes: it tries to replace them | No |
| A large target across several instance types, counted in units such as vCPUs | Yes: weights and priorities | No: at most one Candidate holds |
| Nothing to deploy, managed by AWS | Yes: part of Amazon EC2 | No: a stack in your account, not an AWS service |
| An email first, without paying to keep the capacity | No: it keeps what it reserves | Yes: Notify |
| One search across several AZs or regions | No: a Fleet cannot span AZs or regions | Yes: Candidates in priority order |
| Capacity that only launches that target it can use | No: open matching only | Yes: `--matching targeted` |
| A search only in set hours | No: there is no time-window setting | Yes: `--schedule` |

Both can do some things:

- **Tags for Karpenter.** AWS puts a Fleet's tags on its reservations, so Karpenter can select them by tag, as it does a Hold.
- **An end time.** A Fleet has an optional end date. A Hold has `--ends`. AWS ends both within about one hour after that time.

Use a Fleet for steady capacity at scale, in one zone. Use AleRTX for:

- one reservation in a short or uncertain window;
- an email before you pay to keep capacity;
- one hold Request across zones and regions that stops at its first Hold.

<a id="when-not-to-use-it"></a>
### Other options, and when not to use AleRTX

- **P-family or Trainium on fixed dates:** use [EC2 Capacity Blocks for ML](https://aws.amazon.com/ec2/capacityblocks/).
- **At least 14 days and 32 vCPUs, planned 5 to 120 days ahead:** request a [future-dated Capacity Reservation](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-create.html). Check the families and minimum lengths there. AWS can decline the request. For a shorter fixed window, use [Launch or event day](#launch-or-event-day).
- **SageMaker training jobs or HyperPod:** use [SageMaker training plans](https://docs.aws.amazon.com/sagemaker/latest/dg/reserve-capacity-with-training-plans.html). They do not use EC2 reservations, so a Hold cannot serve them ([why](docs/consumers.md#sagemaker-isnt-served)).
- **Work that can stop and restart:** use [Spot Instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-best-practices.html). They cost less.
- **A large or production event:** talk to your AWS account team.
- **Your workload scales to zero:** AWS bills a Hold even when unused.
- **Your quota is 0:** ask for a quota increase first. Affected Candidates probe only after the increase takes effect ([quota](docs/quota.md)).
- **Mac types, or types sold only as Capacity Blocks:** Capacity Reservations do not support them.

## FAQ

**No emails.** Confirm the subscription (step 2). Then read the [Cycle log](docs/operating.md#the-cycle-log).

**Every Probe fails.** `alertx status` shows your free vCPU quota per region ([quota](docs/quota.md)).

**Am I being charged now?** `alertx status` lists the active Holds. [One AWS command](docs/operating.md#am-i-being-charged-now) lists the active or pending reservations with the stack's tag, in one region. Other things can also bill:

- instances, and the stack's own resources;
- reservations that you kept at teardown, and capacity that you moved into a reservation of your own;
- S3 data that teardown kept, even in a bucket that AleRTX created.

**Teardown stopped halfway.** Run `alertx teardown` again ([teardown](docs/teardown.md)).

## Docs

I want to:

- see all pages: [docs index](docs/README.md);
- deploy or change settings: [deploy](docs/deploy.md);
- find a command: [examples](docs/examples.md);
- connect workloads to a Hold: [consumers](docs/consumers.md);
- read status, Alerts and logs: [operating](docs/operating.md);
- set permissions: [admin permissions](docs/admin-permissions.md);
- raise my quota: [quota](docs/quota.md);
- see every setting: [configuration](docs/configuration.md);
- remove it: [teardown](docs/teardown.md);
- find a term: [GLOSSARY.md](GLOSSARY.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

MIT. See [LICENSE](LICENSE).
