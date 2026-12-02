# Live smoke test (maintainers)

← [README](../../README.md) · [Docs index](../README.md)

Run the smoke during an owner-confirmed live window with the SNS confirmation inbox available. Use the sandbox project role's session credentials in the environment (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN`; `smoke/run.sh` and `smoke/live.py` name a missing one before any AWS call), AWS CLI v2, Terraform 1.10 or later, uv, a writable `TMPDIR`, and `SMOKE_CREDENTIALS_EXPIRE_AT` from STS `Credentials.Expiration` at least 3 h 15 min in the future. Export `SMOKE_LEDGER_DIR` on persistent storage. Preflight requires at least 20 G/VT vCPUs in Ohio to cover the reference and the restored Probes.

```bash
EMAIL="${EMAIL:?set EMAIL to the owner's inbox}" bash smoke/run.sh
```

## Inputs

The sandbox's own values stay out of the repository. Copy `smoke/local.env.example` to `smoke/local.env` (gitignored) and fill it in, or export the same variables; a variable in the environment wins over the file, even when set to an empty string (a required one then stops the run, and an empty `SMOKE_SESSION_PREFIX` clears the file's). A missing input stops `smoke/run.sh` and `smoke/measure.py` before any AWS call, naming the variable. The tracked placeholders (AWS's documented example account `111122223333`) are what the offline tests run with.

| Variable | Value | Placeholder |
| --- | --- | --- |
| `SMOKE_ACCOUNT_ID` | The sandbox account's 12-digit ID | `111122223333` |
| `SMOKE_PROJECT_ROLE_ARN` | The project role the smoke runs as, the fixture principal that assumes the stack admin | `arn:aws:iam::111122223333:role/ExampleProjectRole` |
| `SMOKE_PERMISSIONS_BOUNDARY_ARN` | The permissions boundary every role the smoke creates must carry | `arn:aws:iam::111122223333:policy/ExampleBoundary` |
| `SMOKE_IAM_PATH` | The IAM path of those roles and policies, starting and ending with `/` | `/example/` |
| `SMOKE_PROJECT_TAG` | The `Project` tag value on everything the smoke creates | `example-alertx` |
| `SMOKE_SESSION_PREFIX` | Optional: the start of the project role's session name, if your credentials wrapper sets one | (empty) |

Three per-run names are derived from these inputs, not configured: there is no override, and none holds a sandbox value beyond the inputs.

- `<stack>` is the run's stack name, `alertx-smoke-` followed by 8 random hex digits (the run ID), chosen at the start and kept in the ledger.
- The stack admin role is `arn:aws:iam::<SMOKE_ACCOUNT_ID>:role<SMOKE_IAM_PATH>smoke-admin-<stack>`. The smoke creates it, attaches the two documented admin policies, and deletes it.
- The run's state bucket is `<stack>-tfstate-<SMOKE_ACCOUNT_ID>`. The run's deploys create it and its teardown and cleanup remove it.

The run also reads these variables:

| Variable | Value |
| --- | --- |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | Required: the project role's temporary session credentials. A profile login is not supported: `smoke/run.sh` unsets `AWS_PROFILE` and `AWS_DEFAULT_PROFILE`, so export a session's three values instead (for example from `aws configure export-credentials --format env`). |
| `EMAIL` | Required for a run (not for `--cleanup`): the inbox that confirms the SNS subscription. |
| `SMOKE_CREDENTIALS_EXPIRE_AT` | Required for a run: the session's expiry, timezone-aware ISO-8601, at least 3 h 15 min away. |
| `SMOKE_LEDGER_DIR` | Required: a directory on persistent storage for the ledgers and run folders. |
| `SMOKE_MODE` | Optional: `single-region` (default) or `multi-region`. |
| `SMOKE_EMAIL_TIMEOUT_SECONDS` | Optional: seconds to wait for the SNS email confirmation. Default 1800 (30 min); capped at 1800. |
| `SMOKE_HOLD_TIMEOUT_SECONDS` | Optional: seconds to wait for a Hold to be active and in its group. Default 900 (15 min); never past the run's deadline. |

The maintainers' sandbox deployment, `deploy/sandbox/`, takes the same values from two gitignored files:

- `deploy/sandbox/sandbox.auto.tfvars` (copy `sandbox.auto.tfvars.example`): `account`, `project_role_arn`, `permissions_boundary_arn`, `iam_path`, `project_tag`.
- `deploy/sandbox/backend.hcl` (copy `backend.hcl.example`): the state bucket, its region and the role the backend assumes. Initialise with `terraform init -backend-config=backend.hcl`.

`smoke/terraform` receives its inputs from `smoke/live.py`, which writes them to the fixture's `terraform.tfvars.json`. Its tests and `deploy/sandbox`'s run with the placeholders, and need neither file.

The launcher prints the run directory and ledger path. After an interruption, use fresh project credentials and run the printed `smoke/run.sh --cleanup <ledger>` command. The ledger records the sandbox the run started in (`SMOKE_ACCOUNT_ID`, `SMOKE_PROJECT_ROLE_ARN`, `SMOKE_PERMISSIONS_BOUNDARY_ARN`, `SMOKE_IAM_PATH`, and `SMOKE_PROJECT_TAG`, by which cleanup finds the run's FIS experiment). Before any AWS call, `--cleanup` compares today's inputs with it and refuses, naming each differing input, if they differ; then it checks that the credentials belong to that account and role. A ledger written before this was recorded is refused unless you add `--assume-same-sandbox`, which says the inputs and credentials are those of the sandbox the run started in; the ledger records them only after the credentials check passes, so a rerun with corrected inputs still works. Cleanup has no overall wall-clock limit. Individual AWS CLI calls time out after 60 seconds and CLI and Terraform commands after one hour. If the runner lock is held, wait for the earlier process or its child to finish and retry.

Confirm the first subscription from the inbox within 30 minutes: open the link in the email from AWS Notifications, then click **Confirm subscription** on the page; the page then says "Subscription confirmed!". Match the printed availability Alert subject to the received email and record delivery in `summary.md`. The second deploy creates another email subscription and immediately exercises restore and teardown. It reuses the stack name and the default state bucket that handover's teardown deleted, so it exercises the CLI's wait for S3 to release the name: up to 15 minutes ([S3: conflicting conditional operation](https://repost.aws/knowledge-center/s3-conflicting-conditional-operation)). Before it, the smoke waits until `HeadBucket` answers 404: a listing can still show a deleted bucket ([S3 consistency model](https://docs.aws.amazon.com/AmazonS3/latest/userguide/Welcome.html#ConsistencyModel)).

EC2 is eventually consistent ([EC2 eventual consistency](https://docs.aws.amazon.com/ec2/latest/devguide/eventual-consistency.html)). Every check after an action polls the specific reservation by ID: a Hold until it is active and in its group (by the Hold deadline), the handed-over reservation until AleRTX's tags are gone, and each cancellation.

`results.json` records the baseline, completed phases, Alert subject, reservation ledger, hourly price and cleanup outcome. EC2 exposes the reservation start and state. The ledger uses the first observation of a terminal state as an upper bound on the cancellation time. The running estimate uses the Pricing API or the published Ohio Linux On-Demand fallback of $0.526 per g4dn.xlarge instance-hour. [Regional price list](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/us-east-2/index.json)

The stack admin runs each `alertx` command. The project role needs `logs:FilterLogEvents` on the Cycle log group to match Probe reservation IDs to the Requests that made them. The fixture principal cancels the handed-over reservation, whose `SmokeRun` tag survives Handover. Before restore the smoke edits a copy of the export in the run folder to make all Requests notify-only. The 2 h 15 min deadline (two hours of phases, plus the 15-minute S3 wait) and the $10 estimate trigger cleanup. Preserve the run folder if a cleanup check fails. It contains the fixture's Terraform state and the stack and reservation identifiers.

Run `smoke/tests/run.sh` for offline flow tests and `terraform -chdir=smoke/terraform test` with the provider installed for the mock fixture test. The offline tests shorten the waits: they set `SMOKE_TEST_TIMINGS=1` and, with it, `SMOKE_POLL_SECONDS` (a check every 5 s live) and `SMOKE_FIS_QUIET_SECONDS` (live, FIS must list no experiment for 120 s before cleanup counts none started). Without `SMOKE_TEST_TIMINGS=1` a run ignores both, so a short value left exported can't shorten a live run. Preflight prints the timings it uses. The earlier wizard smoke results are available in the [v1 research note](../research/live-smoke-2026-11-23.md). The v2 results (single region and multi-region, as the documented admin) are in the [v2 research note](../research/v2-live-smoke-2026-11-29.md).

The smoke first invokes `alertx teardown`. An interrupted deployment can leave a stack that the CLI cannot tear down. For that case only, `destroy_stack` uses the disposable smoke stack’s dedicated state bucket, account pin and recorded lock identity. Cleanup checks reservations and the final inventory before marking the ledger verified. Production stacks follow [ADR 0014](../adr/0014-teardown-in-the-cli.md).

## Optional latency measurement

For a latency measurement, use the project session and an AZ ID in Ohio offering `g4dn.xlarge`. The Modify measurement needs eight free G vCPUs. The command writes per-call samples to `samples.json` and percentiles to `latency.md`. Supply `--fis-log` to include existing FIS samples.

```bash
uv run python smoke/measure.py --region us-east-2 --az "$AZ_ID" --creates 3 --out "$TMPDIR/measure"
```

## Multi-region smoke

Set `SMOKE_MODE=multi-region` when invoking `smoke/run.sh`. Preflight requires at least 20 G/VT vCPUs and two AZ IDs offering `g4dn.xlarge` in each of eu-west-1, us-east-1, ap-northeast-1 and us-west-2. It obtains a Linux On-Demand hourly price for each region from AWS Pricing. A missing price fails preflight. The $10 guard adds the costs of reservations at their respective regional rates.

| Step | Evidence required from a live run |
| --- | --- |
| Deploy | The stack, state bucket and SNS observer are in eu-west-1. The `east` group exists solely for admin validation of the group name in both fallback Candidate regions. |
| Notify | Before injection, the notify Request tries ap-northeast-1 first. The runner checks the Alert’s region and AZ, the successful Probe in status, and its cancelled reservation in that region. |
| Hold | FIS targets the Cycle role in one us-east-1 offering AZ. The eastern Candidate reports `no_capacity` and the us-west-2 Hold joins its group. After verifying EC2 group membership and confirming the action is still running, the runner stops FIS. A subsequent Cycle, which can have zero Probes, must leave only that fallback Hold. |
| Handover | The ap-northeast-1 Hold copies the limited reference. Teardown cancels the western Hold and hands over the Japanese Hold with its user tags. |
| Restore | The runner redeploys the same stack name in eu-west-1. With injection stopped, the restored `fallback` Request runs in notify mode and its first Candidate succeeds in us-east-1. The Cycle log identifies the reservation and the runner checks its cancellation in us-east-1. |
| Scan | The eastern and western groups have no members. Final cleanup checks both ownership tags and the reservation states. |

The FIS actions reference says the action “Injects `InsufficientInstanceCapacity` error responses on requests made by the target IAM roles” and that `availabilityZoneIdentifiers` “Supports Zone IDs”. AWS documents AZ-ID scoping. The effect on calls from a Lambda in another region is undocumented. A successful live run proves that behavior for the eu-west-1 Cycle because fallback fails closed unless both the eastern error and the western success are observed during injection. [FIS actions reference](https://docs.aws.amazon.com/fis/latest/userguide/fis-actions-reference.html#ec2-api-insufficient-instance-capacity-error)

The fixture uses `source = "none"` for the FIS stop condition. The cleanup trap stops the experiment, and `PT10M` bounds the injection if the runner is killed. If the start response was lost, `--cleanup` discovers the experiment by template ID and run tags.

The default notify Cooldown is 30 minutes per Candidate. When both regions have capacity, expect two availability emails per 30 minutes from the initial `notify` Request, one from each region. Within one Cooldown, that gives about nine emails across both deployments, counting two subscription confirmations, three Request-change emails, two Hold Alerts and the two availability Alerts. If you confirm the second subscription before restore, allow up to five more availability emails (two each from `notify` and `fallback`, one from `like`), for about fourteen total. Capacity and the number of Cycles before teardown determine how many arrive.

In `results.json`, `preflight_by_region` records quota and offering AZs. `hourly_usd_by_region` and `estimated_usd_by_region` give prices and estimated spend, and each reservation records its region. `notify_alert_regions` lists the regions whose availability Alerts the observer received while waiting for ap-northeast-1. `wrong_group` captures the CLI refusal. `fallback_timestamps` records UTC times for the injection start request, the joined Hold in status, and confirmed EC2 membership (`inject`, `joined`, `member`). `final_scan` maps each of the seven regions to `clean` or its error. Cleanup verifies only when all seven pass.
