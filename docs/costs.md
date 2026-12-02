# What AleRTX costs

← [README](../README.md) · [Docs index](README.md)

AleRTX creates real AWS charges in your account, and it has no spending limit. This page gives the prices, the worst cases and what keeps billing after teardown.

Set an [AWS Budgets](https://aws.amazon.com/aws-cost-management/aws-budgets/) alert on the account before you deploy.

Words used here:

- A **Request** is one need for capacity. It lists one or more **Candidates**: an instance type, an instance count and a region each.
- A **Probe** is one try to create a capacity reservation for a Candidate. A **find** is a Probe that creates one.
- A **Cycle** is one scheduled run of AleRTX, every 5 minutes by default (the Probe frequency).
- A **Notify Request** cancels each reservation that it finds, and emails you when a Candidate becomes available. A **hold Request** keeps its first reservation as a **Hold**, until its **Hold end**.
- The **cooldown** is the time after a find when AleRTX does not probe that Candidate again (default 30 minutes).

All terms are in [GLOSSARY.md](../GLOSSARY.md).

## How AWS bills a reservation

A capacity reservation reserves instances of one type for you in one Availability Zone. AWS bills it like this ([EC2: Capacity Reservation pricing and billing](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-pricing-billing.html)):

- at the On-Demand rate of its instance type;
- per second, with a minimum of 60 seconds;
- while it exists, even if no instance uses it.

An instance that runs inside a reservation is billed once: you pay for the instance, and nothing for the reservation.

A Savings Plan or a regional Reserved Instance lowers the price of a reservation with the same attributes. Neither one reserves capacity. A zonal Reserved Instance gives no discount on a reservation.

## When billing starts and stops

- **A Probe that finds no capacity costs nothing.** AWS creates no reservation.
- **A Notify find costs 60 seconds** of On-Demand time. AleRTX cancels the reservation immediately, and AWS bills its 60-second minimum.
- **If AleRTX cannot cancel a Notify reservation, AWS bills it until the cancel succeeds.** AleRTX tries again in later Cycles. Each Notify reservation also has an end date, one hour after the Probe. AWS ends the reservation at most about one hour after that end date. So AWS bills such a reservation for at most about two hours.
- **AWS bills a Hold from the moment AleRTX finds capacity.** AleRTX does not ask you first. Billing does not wait for the day you need it.
- **AWS stops billing a Hold when a cancel succeeds:** after its Hold end, after `alertx release <name>`, or at teardown.
- **A Hold end is a target, not an exact time.** The first Cycle after the Hold end, usually within 5 minutes by default, tries to cancel the Hold. So billing continues a little past the Hold end even when the cancel works. A Hold with a duration or a deadline also has an AWS end date. If the stack cannot cancel the Hold, AWS ends it at most about one hour after the Hold end.
- **An open-ended Hold has no end, so its cost has no upper limit.** It has no AWS end date either: if a cancel fails, AWS bills it until a later cancel succeeds.
- **`alertx release <name>` requests a cancel.** `Released` confirms that billing ended. `Release started` means that the cancel is still pending, or that the Hold already ended and only its Alert is pending. In both cases, billing has ended when `alertx status` no longer lists the reservation under Holds.
- **Removing a hold Request does not end its Hold.** AWS bills the Hold until its Hold end. Use `alertx release <name>` to end it now.
- **Instances keep running after a Hold ends.** AWS bills them as normal On-Demand instances until you stop them.

## Prices

Prices checked on 2026-12-02, from the AWS Price List API, for Linux On-Demand. Prices change: check the [AWS On-Demand pricing page](https://aws.amazon.com/ec2/pricing/on-demand/).

| Instance type | Region | Price per hour |
|---|---|---|
| g6e.xlarge (1 GPU, 4 vCPUs) | us-east-1 | $1.861 |
| g6e.xlarge (1 GPU, 4 vCPUs) | eu-central-1 | $2.327 |
| g6e.12xlarge (4 GPUs, 48 vCPUs) | us-east-1 | $10.493 |
| g4dn.xlarge (1 GPU, 4 vCPUs) | us-east-1 | $0.526 |
| g4dn.xlarge (1 GPU, 4 vCPUs) | us-east-2 | $0.526 |

## Worked examples

With the prices above, in us-east-1 unless the row names another region. A Hold can bill a little longer than its Hold end (see above), so the Hold rows are estimates. The last column adds one hour, the most that AWS can add.

| Use | What AleRTX does | Cost | With one more hour |
|---|---|---|---|
| One Notify find | 1 × g6e.xlarge, 60 seconds | about $0.03 | |
| One Candidate, Notify, one day | 1 × g6e.xlarge, 48 finds, each one cancelled immediately | about $1.49 | |
| One Candidate, Notify, one day | 1 × g4dn.xlarge, 48 finds, each one cancelled immediately | about $0.42 | |
| A Notify reservation that AleRTX cannot cancel | 1 × g6e.xlarge, about 2 hours | about $3.72 | |
| Training | 4 × g6e.xlarge held for 8 hours | about $59.55 | about $67.00 |
| Interactive development | 1 × g6e.xlarge held for 9 hours in eu-central-1 | about $20.94 | about $23.27 |
| One day of a Hold | 1 × g6e.xlarge held for 24 hours | about $44.66 | |
| Inference | 1 × g6e.xlarge held for 30 days | about $1,339.92 | |

## The worst-case formula

- **A Hold with a duration or a deadline:** instance count × price per hour × hours until its Hold end. Add up to one hour for the delay at the Hold end.
- **An open-ended Hold:** instance count × price per hour × hours until you release it. There is no upper limit.
- **A Notify Candidate, per day:** finds per day × instance count × 1 minute of On-Demand time. Finds per day are 1,440 minutes divided by the longer of the cooldown and the Probe frequency, rounded up. At the defaults, that is 48.
- **A Notify Request with several Candidates:** the cooldown is per Candidate. While one Candidate cools down, the next one can find capacity. So add the worst case of each Candidate. A Request has at most one find per Cycle (288 a day at the default 5 minutes).
- **A Notify reservation that AleRTX cannot cancel** adds up to about two hours of On-Demand time, each time. This is not in the daily figure.
- **A hold Request with several Candidates:** only one Candidate can make a Hold. To find the worst case, calculate with the Candidate that costs the most.

AleRTX emails you when a Candidate becomes available, not at every find. A Candidate that stays available can make more finds, and AWS bills each one, without a new email.

`alertx request add` prints this formula for each Candidate before it saves the Request, also with `--yes`. It gives no dollar amount, and does not add the extra hour. In the form with flags, if the stack cannot answer the quota lookup, the command prints `Assessment unavailable` instead, and can still save. The form with questions shows the error and asks again. For example, for 4 × g6e.xlarge held for 8 hours:

```text
Cost formula (On-Demand rates, without cancellation delays):
At most one Candidate can hold.
  g6e.xlarge in us-east-1: 8 hours × 4 instances × hourly On-Demand rate in total
```

## What the stack itself costs

We estimate that the stack's own resources cost about $0.30 a month at the default 5-minute frequency, without any AWS free tier (estimated 2026-11-30). If every Cycle ran for its time limit of 115 seconds, the estimate is about $3.50 a month. Both numbers use the assumptions below. More Requests, logs or CLI calls cost more.

<details>
<summary>How this estimate was made</summary>

Prices from the AWS Price List API, us-east-1, on 2026-11-30. The estimate assumes:

- 8,640 Cycles in 30 days, one every 5 minutes;
- a Cycle Lambda of 256 MB on arm64, which runs about 3 seconds per Cycle, and at most 115 seconds;
- about 10 DynamoDB writes and 10 reads per Cycle;
- one CloudWatch alarm ($0.10 a month), a few MB of logs, and a few small S3 objects;
- few CLI calls to the settings Lambda.

A shorter Probe interval runs more Cycles and costs more. The EventBridge Scheduler calls fit in its free monthly allowance.

</details>

## What keeps billing after teardown

`alertx teardown` stops AleRTX's spending, with these exceptions:

- **Reservations you keep.** Teardown asks about each reservation of the stack. AleRTX stops managing one you keep, and AWS continues to bill it until you cancel it or it reaches its end date.
- **Reservations without the stack's tag.** Teardown never changes them. This includes capacity that you moved into a reservation of your own with `aws ec2 move-capacity-reservation-instances`.
- **Instances.** AleRTX never stops or terminates an instance.
- **A state bucket you chose** with `alertx deploy --state-bucket`. Teardown keeps the bucket, and it stays yours.
- **S3 objects that teardown cannot prove are the stack's,** also in a bucket that AleRTX created. Teardown keeps them, and the bucket, and says why. For example, when the bucket has other objects, teardown says so, but does not list them. When the bucket's versioning is not enabled, teardown lists the stack's object versions with the commands that delete them ([teardown.md](teardown.md)).

At the end, teardown names each reservation that still bills, with the command that cancels it. Its steps are in [teardown.md](teardown.md).

To check what bills now, see [Am I being charged now?](operating.md#am-i-being-charged-now)
