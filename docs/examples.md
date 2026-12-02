# Examples

← [README](../README.md) · [Docs index](README.md)

Each example is one `alertx request add` command, and says when billing starts and stops. Prices are in [costs.md](costs.md).

How to read them:

- A **Request** is one need for capacity. A **Notify Request** cancels each reservation it finds, and emails you when a Candidate becomes available. A **hold Request** keeps its first reservation as a **Hold**, until its **Hold end**.
- A **Candidate** is `type:count:region`, then optionally `:azid,azid` and `:partial` or `:full`. The count is the number of instances, not GPUs.
- A **find** is a Probe (one try to reserve) that creates a reservation. After a find, the **cooldown** (default 30 minutes) pauses that Candidate.
- AleRTX does not pick the instance type: use the type your workload needs.
- With `--yes`, the command asks no questions. It still prints the quota check, the worst-case cost formula, the Request and any second-Hold warning, then saves. If the stack cannot answer the quota lookup, it prints `Assessment unavailable` instead of the formula. In a terminal, without `--yes`, `alertx request add` asks the same things as questions.
- Every flag is in [configuration.md](configuration.md#adding-a-request), and each field of the Requests document in [its reference](configuration.md#the-requests-document).
- A hold Request finishes at its first Hold, so AleRTX never makes a second Hold by itself. To hold again, remove the Request with `alertx request rm <name>` and add it again. Only a new hold Request can create a second Hold.
- A Hold end is not an exact stop time. The first Cycle after the Hold end, usually within 5 minutes by default, cancels the Hold. So billing continues a little past the Hold end, even when the cancel works. If that cancel fails, AWS ends the Hold at most about one hour after its Hold end ([why](costs.md#when-billing-starts-and-stops)). So the Hold costs below are estimates.
- `alertx release <name>` requests a cancel. `Released` confirms that billing ended. `Release started` means that the cancel is still pending, or that only the Alert is pending. Then billing has ended when `alertx status` no longer lists the reservation under Holds. An open-ended Hold has no AWS end date, so AWS bills it until a cancel succeeds.
- The Notify costs below assume that AleRTX cancels each find immediately. If a cancel fails, AWS can bill that reservation for about two hours ([costs](costs.md#worked-examples)).

I want to:

- [get an email when a GPU is free](#get-an-email-when-a-gpu-is-free)
- [keep a GPU for inference until I release it](#keep-a-gpu-for-inference-until-i-release-it)
- [hold GPUs for a training run of 8 hours](#hold-gpus-for-a-training-run-of-8-hours)
- [start my stopped development instance in the morning](#start-my-stopped-development-instance-in-the-morning)
- [only get an email for my development instance](#only-get-an-email-for-my-development-instance)
- [have GPUs on a launch or event day](#have-gpus-on-a-launch-or-event-day)
- [have extra GPUs during a maintenance window](#have-extra-gpus-during-a-maintenance-window)
- [end a Hold at a fixed time](#end-a-hold-at-a-fixed-time)
- [look only in the zones of my VPC](#look-only-in-the-zones-of-my-vpc)
- [try several types or regions in order](#try-several-types-or-regions-in-order)
- [start with fewer GPUs and grow later](#start-with-fewer-gpus-and-grow-later)
- [search only during office hours](#search-only-during-office-hours)
- [have GPUs for CI runners](#have-gpus-for-ci-runners)
- [stay in EU regions only](#stay-in-eu-regions-only)
- [keep standby capacity for disaster recovery](#keep-standby-capacity-for-disaster-recovery)
- [add capacity next to a reservation that EC2 will not enlarge](#add-capacity-next-to-a-reservation-that-ec2-will-not-enlarge)
- [hold a Windows GPU host](#hold-a-windows-gpu-host)
- [let workloads find a Hold by tag or group](#let-workloads-find-a-hold-by-tag-or-group)

## Get an email when a GPU is free

Get an email when 1 × g6e.xlarge is free in any us-east-1 zone. This is a Notify Request: AleRTX cancels the reservation immediately.

```sh
alertx request add --name g6e-notify --mode notify --candidate g6e.xlarge:1:us-east-1 --yes
```

**Billing:** AWS bills each find for at least 60 seconds of On-Demand time, about $0.03. After a find, the Candidate waits for its cooldown, then searches again. If the capacity stays free, AleRTX finds it again after each cooldown, with no new email. At the defaults, that is up to 48 finds, about $1.49 a day. This Request does not end: remove it with `alertx request rm g6e-notify`.

## Keep a GPU for inference until I release it

Keep 1 × g6e.xlarge for an inference service, with a second region as a fallback. Your model must run on every Candidate you list. g6e.xlarge is offered in us-east-1, us-east-2, us-west-2 and eu-central-1 (checked 2026-11-30).

```sh
alertx request add --name inference --mode hold --ends open \
  --candidate g6e.xlarge:1:us-east-1 --candidate g6e.xlarge:1:us-east-2 \
  --tag gpu-pool=inference --yes
```

The tag lets Karpenter select the Hold. Karpenter needs its `ReservedCapacity` feature gate on, and a NodePool that allows both `reserved` and `on-demand`. Then it first uses the reservations that its `capacityReservationSelectorTerms` select, and On-Demand after them ([consumers.md](consumers.md#karpenter)).

**Billing:** starts when AleRTX finds capacity. It stops after `alertx release inference`: `Released` confirms that billing ended. In us-east-1, 30 days cost about $1,339.92. If the Hold is in us-east-2, use the rate of that region.

A Savings Plan or a regional Reserved Instance lowers the price of a reservation, but does not reserve capacity.

## Hold GPUs for a training run of 8 hours

Hold 4 × g6e.xlarge for 8 hours. With `--partial`, the team can start with fewer instances now. AleRTX tries 4, then 2, then 1 in each zone, and later grows the Hold toward 4.

```sh
alertx request add --name training --mode hold --ends 8h --partial \
  --candidate g6e.xlarge:4:us-east-1 --yes
```

**Billing:** starts when AleRTX finds capacity, and stops about 8 hours later. At the full count, it costs about $59.55. The 8 hours count from the first find, even a partial one. Growth later does not move the end, so instances added later are held for less than 8 hours.

## Start my stopped development instance in the morning

You stop your g6e.xlarge instance every evening. Some mornings, AWS cannot start it: the start fails with `InsufficientInstanceCapacity`. Its disk is in one zone, so only capacity in that zone helps.

This example searches for capacity in the zone of your instance, from 08:00 to 10:00 Paris time on working days. When AleRTX finds capacity, it holds it for 9 hours. The schedule uses your time zone (Europe/Paris). The region is where the GPU runs. AWS does not offer g6e.xlarge in Paris (eu-west-3) or Ireland (eu-west-1), so the instance is in Frankfurt (eu-central-1).

The Request finishes at its first Hold. With `MON-FRI`, AleRTX holds only on the first working morning with capacity. For another day, wait until `alertx status` no longer lists the Hold. Then run `alertx request rm dev` and add the Request again. Adding it again before the old Hold ends can make a second billed Hold.

**One-time setup.** Create a Capacity Reservation group for this instance only, with the AWS CLI. The console creates the wrong group type ([consumers.md](consumers.md#capacity-reservation-groups)).

```sh
aws resource-groups create-group --region eu-central-1 --name dev-gpu \
  --configuration '{"Type":"AWS::EC2::CapacityReservationPool"}' \
    '{"Type":"AWS::ResourceGroups::Generic","Parameters":[{"Name":"allowed-resource-types","Values":["AWS::EC2::CapacityReservation"]}]}'
```

Then set the group's ARN as the target of the stopped instance:

```sh
aws ec2 modify-instance-capacity-reservation-attributes --region eu-central-1 \
  --instance-id i-0123456789abcdef0 \
  --capacity-reservation-specification 'CapacityReservationTarget={CapacityReservationResourceGroupArn=arn:aws:resource-groups:eu-central-1:111122223333:group/dev-gpu}'
```

Never set one reservation ID as the target of a stopped instance. When that reservation ends, the next start fails with `ReservationCapacityExceeded`. With a group, an instance starts as a normal On-Demand instance when the group has no Hold.

Find the AZ ID of the instance's zone. The first command gives the zone name, the second its AZ ID:

```sh
aws ec2 describe-instances --region eu-central-1 --instance-ids i-0123456789abcdef0 \
  --query 'Reservations[].Instances[].Placement.AvailabilityZone'
aws ec2 describe-availability-zones --region eu-central-1 --query 'AvailabilityZones[].[ZoneName,ZoneId]'
```

**Each day you need the instance.** Add the Request, with the AZ ID in place of `<AZ ID>`. eu-central-1 offers g6e.xlarge in `euc1-az1`, `euc1-az2` and `euc1-az3`.

```sh
alertx request add --name dev --mode hold --ends 9h --matching targeted --group dev-gpu \
  --schedule 'MON-FRI 08:00-10:00 Europe/Paris' --candidate g6e.xlarge:1:eu-central-1:<AZ ID> --yes
```

When the hold Alert arrives, check that `alertx status` shows `group dev-gpu: joined`. Start the instance only then. Before the join, it starts On-Demand, and AWS also bills the unused Hold. If status shows `not joined yet` with a command, run that command. If it shows `not joined yet` with no command, wait for the next Cycle. In both cases, check again for `joined`. Then start the instance:

```sh
aws ec2 start-instances --region eu-central-1 --instance-ids i-0123456789abcdef0
```

With targeted matching, only a launch that targets the Hold's ID or the group `dev-gpu` can use the Hold. Launches that do not target it cannot use it. So use this group for this instance only. Other AWS customers cannot use a reservation of yours, unless you share it.

**Billing:** starts when AleRTX finds capacity, between 08:00 and 10:00. It stops about 9 hours later. A day costs about $20.94 in eu-central-1. If you stop work early, run `alertx release dev`, and stop the instance: AWS bills the instance until you stop it.

## Only get an email for my development instance

The same morning search, as a Notify Request. AleRTX cancels the reservation immediately, so anyone can take the capacity before you start the instance. This Request does not end: it searches every working morning.

```sh
alertx request add --name dev-notify --mode notify --schedule 'MON-FRI 08:00-10:00 Europe/Paris' \
  --candidate g6e.xlarge:1:eu-central-1:<AZ ID> --yes
```

**Billing:** AWS bills each find for at least 60 seconds of On-Demand time. At the default 30-minute cooldown, a morning has at most 4 finds, about $0.16, if AleRTX cancels each one immediately.

## Have GPUs on a launch or event day

Hold 4 × g6e.xlarge until the end of a launch day, a class or a hackathon. A Request has no start time, so AleRTX cannot guarantee capacity at a future time, such as Monday 09:00 to 17:00. A search schedule only limits when it searches. Add the Request a few days before the event.

```sh
alertx request add --name launch --mode hold --ends 2026-12-10T23:00:00+01:00 \
  --candidate g6e.xlarge:4:us-east-1 --yes
```

To copy a reservation that production already uses, add `--like cr-…`. AleRTX copies its instance type, AZ, platform, tenancy, placement group and user tags. It only reads your reservation ([configuration.md](configuration.md#copy-a-reference-reservation)).

**Billing:** starts when AleRTX finds capacity, which can be days before the event. Each early day costs about $44.66 per instance, so about $179 a day for 4 in us-east-1. It usually stops a few minutes after the deadline, or at most about one hour later if the cancel fails ([why](costs.md#when-billing-starts-and-stops)). If AleRTX finds nothing before the deadline, the Request stops with one "deadline passed" Alert.

## Have extra GPUs during a maintenance window

Hold extra capacity in the zones of your cluster while a node update runs. In this example, the update runs on Saturday from 02:00 to 06:00. Use the AZ IDs of the cluster's subnets. The EKS node group launches its instances through the Capacity Reservation group `eks-gpu` ([setup](consumers.md#capacity-reservation-groups)).

```sh
alertx request add --name node-update --mode hold --matching targeted --group eks-gpu \
  --schedule 'SAT 02:00-06:00 Europe/Paris' --ends 2026-12-05T06:00:00+01:00 \
  --candidate g6e.xlarge:2:eu-central-1:euc1-az1,euc1-az2 --yes
```

Add the Request in the week before the window. If you add it earlier, AleRTX can create the Hold in the window of an earlier week. AWS then bills that Hold until the deadline.

The AZ IDs are alternatives, in order: the Hold is in the first zone with capacity, and in one zone only. For capacity in each zone, add one Request per zone.

**Billing:** starts when AleRTX finds capacity inside the window. It usually stops a few minutes after the deadline, or at most about one hour later if the cancel fails ([why](costs.md#when-billing-starts-and-stops)). For a find at 02:00, 2 × g6e.xlarge cost about $18.62 in eu-central-1.

## End a Hold at a fixed time

Give a deadline instead of a duration. The deadline has `Z` or an offset.

```sh
alertx request add --name until-friday --mode hold --ends 2027-01-29T18:00:00Z \
  --candidate g6e.xlarge:1:us-east-1 --yes
```

**Billing:** starts when AleRTX finds capacity. It usually stops a few minutes after the deadline, or at most about one hour later if the cancel fails ([why](costs.md#when-billing-starts-and-stops)). AWS bills a Hold found today until the deadline, so add the Request close to the time you need it.

## Look only in the zones of my VPC

List the AZ IDs where your subnets are, in the order to try them. Without AZ IDs, AleRTX tries every zone that offers the type.

```sh
alertx request add --name my-vpc --mode notify --candidate g6e.xlarge:1:us-east-1:use1-az1,use1-az4 --yes
```

Use AZ IDs, not AZ names: `us-east-1a` can be a different zone in another account. [How to find AZ IDs](configuration.md#choosing-az-ids).

**Billing:** AWS bills each find for at least 60 seconds of On-Demand time.

## Try several types or regions in order

AleRTX tries the Candidates in order, and holds the first capacity it finds. The Candidates share the Request's mode, Hold end, matching and search schedule.

```sh
alertx request add --name one-gpu --mode hold --ends 8h \
  --candidate g6e.xlarge:1:us-east-1 --candidate g6e.xlarge:1:us-west-2 \
  --candidate g4dn.xlarge:1:us-east-1 --yes
```

**Billing:** starts when AleRTX finds capacity for one Candidate, and stops about 8 hours later. The price is the price of that Candidate.

## Start with fewer GPUs and grow later

Accept fewer than 4 instances. AleRTX tries 4, then 2, then 1 in each zone. In later Cycles, it grows the Hold toward 4, and each growth sends a "hold grown" Alert.

```sh
alertx request add --name grow-to-4 --mode hold --ends open --partial \
  --candidate g6e.xlarge:4:us-west-2 --yes
```

**Billing:** starts when AleRTX finds capacity, for the instances it holds. It rises as the Hold grows, and stops after `alertx release grow-to-4`: `Released` confirms that billing ended.

## Search only during office hours

A search schedule limits when a Request starts new Probes, here on working days from 08:00 to 18:00 Paris time. A schedule never ends a Hold.

```sh
alertx request add --name office-hours --mode notify \
  --schedule 'MON-FRI 08:00-18:00 Europe/Paris' --candidate g6e.xlarge:1:eu-central-1 --yes
```

**Billing:** AWS bills each find for at least 60 seconds of On-Demand time.

## Have GPUs for CI runners

**Runners that are always ready.** Keep 2 GPU runners ready all the time. The Auto Scaling group of the runners targets the Capacity Reservation group `ci-gpu`. With targeted matching, only a launch that targets the group or the Hold's ID can use the capacity. So use this group for the runners only.

An Auto Scaling group is in one region, and a Hold in another region does not help it. This example has a fallback region. So it needs a runner Auto Scaling group in each region, and a `ci-gpu` group in each region, as the target of that region's runners. AleRTX finds the group by its name in the region of the Candidate. With runners in one region only, list only the Candidate of that region.

```sh
alertx request add --name ci-pool --mode hold --ends open --matching targeted --group ci-gpu \
  --candidate g6e.xlarge:2:us-east-1 --candidate g6e.xlarge:2:us-east-2 --yes
```

**Billing:** starts when AleRTX finds capacity, and stops after `alertx release ci-pool`: `Released` confirms that billing ended. AWS bills this Hold all day, every day.

**A daily job.** Hold 1 GPU for 3 hours, found between 08:00 and 09:00 UTC.

```sh
alertx request add --name ci-daily --mode hold --ends 3h \
  --schedule 'MON-SUN 08:00-09:00 UTC' --candidate g6e.xlarge:1:us-east-1 --yes
```

A hold Request ends at its first Hold, so a daily job needs a new Request each day. AleRTX does not do this for you. Run these two commands from your own daily scheduled job, before the window:

```sh
alertx request rm ci-daily --yes
alertx request add --name ci-daily --mode hold --ends 3h \
  --schedule 'MON-SUN 08:00-09:00 UTC' --candidate g6e.xlarge:1:us-east-1 --yes
```

An earlier Request with the same name can still have a Hold. Then `request add` prints a warning and asks you to confirm the new search. With `--yes`, it confirms for you, so the new search can create a second Hold.

**Billing:** starts when AleRTX finds capacity in the window, and stops about 3 hours later.

## Stay in EU regions only

List only EU regions, in your order. Check that each type is offered in each region first. For example, g6e.xlarge is not offered in eu-west-1 or eu-west-3 (checked 2026-11-30).

```sh
alertx request add --name eu-only --mode notify \
  --candidate g6e.xlarge:1:eu-central-1 --candidate g4dn.xlarge:1:eu-central-1 \
  --candidate g4dn.xlarge:1:eu-west-1 --candidate g4dn.xlarge:1:eu-west-3 --yes
```

To check where a type is offered:

```sh
aws ec2 describe-instance-type-offerings --region eu-west-1 \
  --filters Name=instance-type,Values=g4dn.xlarge --query 'InstanceTypeOfferings[].Location'
```

**Billing:** AWS bills each find for at least 60 seconds of On-Demand time.

## Keep standby capacity for disaster recovery

Keep 2 × g6e.xlarge in a second region, so a failover has GPUs. The failover launches through the group `dr-gpu`. With targeted matching, only a launch that targets the group or the Hold's ID can use the capacity.

```sh
alertx request add --name dr-standby --mode hold --ends open --matching targeted --group dr-gpu \
  --candidate g6e.xlarge:2:us-west-2 --yes
```

**Billing:** starts when AleRTX finds capacity, and stops after `alertx release dr-standby`: `Released` confirms that billing ended. AWS bills standby capacity all the time, at the On-Demand rate. A Savings Plan or a regional Reserved Instance lowers that price.

## Add capacity next to a reservation that EC2 will not enlarge

You have a reservation, and EC2 cannot add instances to it because the zone has no free capacity. Hold more next to it, with the same attributes. AleRTX only reads your reservation, and never changes it.

```sh
alertx request add --name more-like-mine --mode hold --ends open --partial \
  --candidate g6e.12xlarge:4:us-east-1 --like cr-… --yes
```

The Hold gets the user tags of your reservation, but not its end. To move the capacity into your reservation, both must be active and have the same end: both open-ended, as here, or the same end time. The hold Alert gives the command (`aws ec2 move-capacity-reservation-instances`), and AleRTX never runs it ([consumers.md](consumers.md#switching-a-launch-from-one-reservation-id-to-a-group)).

**Billing:** starts when AleRTX finds capacity. Billing for capacity that stays in the Hold stops after `alertx release more-like-mine`: `Released` confirms that it ended. Capacity that you moved is in your reservation: AWS bills it there until you cancel or reduce your reservation.

## Hold a Windows GPU host

Hold 1 × g6e.xlarge with the Windows platform, for a working day of 9 hours. The platform of the Hold must match the instance. In `--platform 1=Windows`, `1` is the number of the Candidate.

```sh
alertx request add --name windows-host --mode hold --ends 9h --platform 1=Windows \
  --candidate g6e.xlarge:1:us-east-1 --yes
```

**Billing:** starts when AleRTX finds capacity, and stops about 9 hours later. The price is the Windows On-Demand rate.

## Let workloads find a Hold by tag or group

Hold tags (the `--tag` values) are for Karpenter and EKS Auto Mode. A Capacity Reservation group is for Auto Scaling, EC2 Fleet, EKS managed node groups, ECS, Batch, ParallelCluster, PCS and EMR. Create the group first ([how](consumers.md#capacity-reservation-groups)).

```sh
alertx request add --name tagged --mode hold --ends 8h --matching targeted \
  --tag gpu-pool=training --group gpu-training --candidate g6e.12xlarge:1:us-east-1 --yes
```

**Billing:** starts when AleRTX finds capacity, and stops about 8 hours later.

Each service's setting is in [consumers.md](consumers.md).
