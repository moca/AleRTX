# Live smoke test results (2026-11-23)

← [README](../../README.md) · [Docs index](../README.md)

A sandbox account, region us-east-2, run by the maintainers with the project role. Runs are numbered 1 to 3 in the order they started; their run IDs are not recorded here. Alerts were observed through an SQS queue subscribed to the alerts topic (no email).

## Smoke run (`smoke/run.sh`)

Clean pass on run 2, with an earlier run 1 that passed every check up to `terraform destroy`:

- Wizard pre-deploy Probe: reservation created with a 1 h `limited` EndDate, cancelled, verified cancelled.
- FIS `aws:ec2:api-insufficient-instance-capacity-error` on the Lambda role: 3 scheduled Cycles with `no_capacity` for `smoke-g4dn`, no Alert in SQS, state item `last_outcome = no_capacity`.
- After stopping the experiment: the next Cycle succeeded and SQS received
  `AleRTX: smoke-g4dn available: 1 x g4dn.xlarge in use2-az1`, with
  `AZ ID: use2-az1 (us-east-2a in your account)` and the launch line. The Probe's reservation was verified cancelled.
- `smoke-tz` (search schedule in `Europe/Paris`, slot closed): logged `{"search_schedule": {"watch": "smoke-tz", "open": false}}`, never probed, and no `search_schedule_unresolved` line. The python3.13 Lambda runtime has zone data, so no `tzdata` bundling is needed.
- Teardown through the wizard, then destroy of the stack (13 resources) and of the smoke fixture (5).

The first run's destroy failed only on `cloudwatch:DeleteAlarms`: an explicit deny in the sandbox's permissions boundary, not an AleRTX fault. The maintainers lifted it and the rerun passed end to end.

## Grow and teardown restore (`smoke/grow.sh`)

Clean pass on run 3. A 1 × g4dn.xlarge owner reservation was grown to 2 by a hold grow Watch, with the `alertx:grown-by` tag. Teardown's "leave as it was" wrote `shrink_from`/`shrink_target` to the real DynamoDB table: the `#work = :seen` condition is accepted. It then restored the reservation to 1 (verified), removed the tag, and destroyed the stack. The owner reservation was then cancelled.

Also found live and fixed in a follow-up change: teardown's tag scan listed already-cancelled reservations. It now lists only states that can still bill.

## Latency (`smoke/measure.py`, 8 Creates, all cancelled and verified)

| Operation | n | p50 s | p95 s | max s |
|---|---:|---:|---:|---:|
| CancelCapacityReservation (success) | 8 | 0.152 | 0.199 | 0.213 |
| CreateCapacityReservation (FIS InsufficientInstanceCapacity) | 9 | 0.135 | 0.145 | 0.149 |
| CreateCapacityReservation (success) | 8 | 0.181 | 0.189 | 0.189 |
| Describe by ID (success) | 18 | 0.036 | 0.039 | 0.039 |
| Describe by tag (success) | 8 | 0.053 | 0.070 | 0.077 |
| DescribeAvailabilityZones (success) | 8 | 0.030 | 0.053 | 0.062 |
| Modify to 1 (success) | 1 | 0.232 | 0.232 | 0.232 |
| Modify to 2 (success) | 1 | 0.232 | 0.232 | 0.232 |
| Tag visibility lag (success) | 8 | 0.054 | 0.071 | 0.078 |

**Cycle budget.** At p95, about 112 successful Creates (145 failing ones) fit a 27 s Watch budget, even with the 6 s admission check at each start. The worst-case Candidate List (3 candidates × 3 AZ IDs × partial halving = 27 Creates) is fully probed in one Cycle. The budget is not changed.

**Tag visibility.** A reservation was visible to a tag-filtered Describe within 0.08 s of its Create returning. The one-hour lookup window for a lost Create (ADR 0004) has a margin of several orders of magnitude.

## Cleanup verified afterwards

There are no active or pending ODCRs in us-east-2, and the `alertx/sandbox` and `alertx/smoke` Terraform states have no managed resources. No `alertx*` alarm, Lambda, DynamoDB table, SNS topic, schedule group, FIS template or `alertx-smoke-*` queue is left.
