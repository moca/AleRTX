# AWS Emulator as the fake AWS world for AleRTX tests: findings

← [README](../../README.md) · [Docs index](../README.md)

Date: 2026-11-21. AWS CLI 2.40.4, Terraform 1.17.2, boto3 1.43.x and Python 3.13 via uv for pytest.
Every result below comes from a real call against a local emulator. Real AWS was called only to download the emulator package and the agent skill.
A number in brackets, such as (01), names a raw output file of the original run (see [Files](#files)). Those files are not published.

## TL;DR

- **Installed:** AWS Emulator **1.0.553** (release date 2026.11.21, commit `d587c760969922fd6a246a688f63e1590b489f75`, the same as GitHub release `v1.0.553`, marked Latest).
- **ODCR lifecycle works:** create, describe, modify (grow and shrink), cancel and expiry all behave correctly. Validation errors look like AWS's.
- **InsufficientInstanceCapacity cannot be produced by the emulator for CreateCapacityReservation or ModifyCapacityReservation.** There is no capacity model, no scenario or config file, and no admin route. The emulated FIS service lists `aws:ec2:api-insufficient-instance-capacity-error`, but the emulator source says it is deliberately a no-op, and a live test confirms calls still succeed. FIS *can* inject `InternalError` (500), `RequestLimitExceeded` (503) and `Unavailable` (503) into named EC2 operations for a chosen IAM role. That was verified.
- **Quotas are not enforced.** A 1000 x p5.48xlarge ODCR (192,000 vCPU) was accepted. Service Quotas has **no `L-DB2E81BA`**: G/VT is served as a made-up code `RunningOnDemandGAndVTInstances` with value 0. Values *can* be set with `request-service-quota-increase`, which auto-approves within about 3 s.
- **DescribeInstanceTypes is wrong for GPU types:** `GpuInfo` is null for g4dn.xlarge, g6e.xlarge and p5.48xlarge. Only 4 of 1437 types carry GpuInfo. Some memory values are also wrong.
- **DynamoDB (condition expressions), SNS (email subscribe and publish), Scheduler -> Lambda and Terraform apply/plan/destroy all work.**
- **Lambda invoke really runs the code**, but in an embedded **RustPython 0.6.0** interpreter that reports "3.13.0", with a stub boto3 that has **no `ec2` and no `service-quotas` client**. So the real AleRTX probe handler cannot run end-to-end inside the emulator's Lambda. Drive the handler in-process from pytest instead.
- **Startup takes about 0.23–0.37 s** to healthy. A per-test emulator on `-p 0` gives full isolation. 9 tests: 3.7 s serial, 1.9 s with `pytest -n 4`.

## Install (what was done)

The docs' Linux path is `sudo dnf install …rpm`, which installs into `/opt` and `/usr/bin`. Instead, the signed RPM was verified and unpacked into a user directory:

```
curl -fsSLO https://downloads.aws.com/aws-emulator/packages/aws-emulator/LTS/latest/aws-emulator-x86_64.rpm   # 203 MB
curl -fsSLO …/aws-emulator-x86_64.rpm.sig ; curl -fsSLo aws-publishing.asc https://downloads.aws.com/keys/gpg/current.asc
GNUPGHOME=$TMPDIR/gnupg gpg --import aws-publishing.asc
gpg --fingerprint  -> 98BC F336 A3BE 53B7 34E9  67C5 2E5B F49B D940 F624   (matches the docs)
gpg --verify …sig …rpm -> Good signature from AWS's "SSM Publishing" key
rpm2cpio aws-emulator-x86_64.rpm | cpio -idm      # single 1.1 GB static binary
$ ./opt/aws-emulator/bin/aws-emulator -v
Version: 1.0.553
Release date: 2026.11.21
Commit: d587c760969922fd6a246a688f63e1590b489f75
```

- `HOME` is overridden to a dedicated directory when the emulator starts. Its per-run creds, config and CA (`~/.aws/emulator/<port>/`) therefore stay there, and the real `~/.aws` is never touched.
- Telemetry was always off (`-t off` and `EMULATOR_TELEMETRY=off`).
- The emulator's agent skill contains only docs. Its key statements: "There is no reset operation: restart the process for a clean state", and "Function code the emulator runs for you runs on the user's machine without isolation".
- Source clone for reading (shallow, 1.7 GB, 438 service crates, `issues/things-that-do-not-work` = 5022 files, `things-that-now-work` = 18391).
- Helpers written for this note:
  - `emu.py`: an `Emulator` class with start/stop and env. It parses the `emulator server information` startup line, waits for `/__admin/health`, and strips every `AWS_*` variable from the child's environment.
  - `env-9297.sh` (not published): the experiment sourced it in a subshell. It set `AWS_ENDPOINT_URL`, the creds/config/CA files and the region, and unset `AWS_PROFILE`, the access keys and similar.
- Pointing tools at it: `AWS_ENDPOINT_URL=https://127.0.0.1:<port>`, `AWS_SHARED_CREDENTIALS_FILE`, `AWS_CONFIG_FILE`, `AWS_CA_BUNDLE`, `AWS_EC2_METADATA_DISABLED=true`, `AWS_DISABLE_HOST_PREFIX_INJECTION=true`, `AWS_REGION=us-east-1`, and `unset AWS_PROFILE AWS_ACCESS_KEY_ID …`. Verified with `aws sts get-caller-identity` -> `"Account": "000000000000", "Arn": "arn:aws:iam::000000000000:user/emulator"`. `AWS_PROFILE` must be unset for emulator calls, otherwise the real profile is used.

## Results table

| # | Operation (CLI/boto3) | Result | Evidence / notes |
|---|---|---|---|
| 1 | ec2 create-capacity-reservation g4dn.xlarge Linux/UNIX `--availability-zone-id use1-az1`, tags, `--end-date-type limited --end-date …` | **works** | returns `cr-000000000000000a1`, State `active`, AZ `us-east-1a`/`use1-az1`, tags echoed, EndDateType limited (01) |
| 1 | same with `--availability-zone us-east-1a`, `unlimited`, `targeted` | **works** | AZ ID filled in as `use1-az1` (01) |
| 1 | validation: no AZ / limited without EndDate / past EndDate / bad type / bad AZ ID / count 100000 / `--dry-run` | **works (AWS-like errors)** | `MissingParameter`, `MissingParameter`, `InvalidParameterValue …must be in the future`, `InvalidParameterValue 'nope.xlarge'`, `InvalidParameterValue …no such Availability Zone`, `InvalidParameterValue …between 1 and 1000`, `DryRunOperation` (01, 02) |
| 1 | describe-capacity-reservations (TotalInstanceCount, AvailableInstanceCount, State), filters `state`, `tag:Project`, `instance-type` | **works** | (01, 02). The filter `availability-zone-id` -> `InvalidParameterValue: The filter 'availability-zone-id' is invalid`. I believe AWS doesn't document that filter either (not checked against real AWS). |
| 1 | modify-capacity-reservation grow 1->3, shrink 3->1, change end date | **works** | describe shows Total/Avail 3, then 1. `0` -> `InvalidParameterValue`, `5000` -> `InvalidParameterValue`, unknown id -> `InvalidCapacityReservationId.NotFound`, on cancelled/expired -> `IncorrectState` (02, 13) |
| 1 | cancel-capacity-reservation | **works** | `Return: true`, then State `cancelled`. A second cancel -> `IncorrectState` (02). The open issue `20261023T102725Z-ec2-cancelcapacityreservation-stub.md` is stale. |
| 1 | limited EndDate reached | **works** | created with End = now+70 s; 85 s later State `expired`; modify -> `IncorrectState … 'expired'` (13) |
| 2 | InsufficientInstanceCapacity on Create/ModifyCapacityReservation | **not possible** | see the section below |
| 2 | vCPU quota error on Create (e.g. `InstanceLimitExceeded`-style) | **not possible** (never enforced) | 1000 x p5.48xlarge accepted, `State: active` (04). 100 x m5.xlarge (400 vCPU) with the Standard quota at 5 accepted (pytest `test_quota_not_enforced`) |
| 3 | describe-instance-types VCpuInfo | **works** | g4dn.xlarge 4 vCPU/2 cores; g6e.xlarge 4; p5.48xlarge 192 (04) |
| 3 | describe-instance-types GpuInfo | **wrong** | `GpuInfo: null` for g4dn.xlarge, g6e.xlarge, p5.48xlarge. Only `gr6.4xlarge, gr6.8xlarge, p6-b200.48xlarge, p6-b300.48xlarge` (4 of 1437 types) have GpuInfo (05). Memory is also wrong in places: g6e.xlarge 16384 MiB (AWS publishes 32 GiB); p5.48xlarge 2359296 MiB (AWS publishes 2048 GiB). Values like these are invented, so the wizard's GPU/GPU-memory totals can't be tested against them. |
| 3 | describe-instance-type-offerings `--location-type availability-zone-id` | **works / synthetic data** | g4dn/g6e/p5 offered in `use1-az1`, `use1-az2` only. Also works for `availability-zone` and `region`. It's inconsistent with Create, which accepted g4dn.xlarge in `use1-az3` (not listed as offered) (02, 04). |
| 3 | describe-availability-zones | **works / synthetic** | us-east-1: 3 AZs (`us-east-1a/use1-az1` … `c/az3`); real us-east-1 has 6. The name->ID mapping is fixed (a=az1). Real accounts map these differently, so the AZ ID handling matters (04). |
| 3 | describe-regions | **works** | 17 default, 34 with `--all-regions` (04). Resources are **not** kept separate by Region (doc limitation), so you need one emulator per Region. |
| 4 | service-quotas get-service-quota ec2 L-DB2E81BA | **wrong** | `NoSuchResourceException: The request failed because the specified quota and service do not exist.` (05) |
| 4 | list-service-quotas ec2 | **works / wrong codes** | 137 quotas. Only 3 use real `L-` codes. G/VT is `RunningOnDemandGAndVTInstances` (value 0.0, UsageMetric Class `G/OnDemand`). Similarly `RunningOnDemandPInstances` etc. The Standard quota is `L-1216C47A`, value 5.0 (05) |
| 4 | set quota values | **works (indirectly)** | `request-service-quota-increase --quota-code RunningOnDemandGAndVTInstances --desired-value 64` -> `PENDING`, `APPROVED` 3 s later, then `get-service-quota` returns 64.0. Same for L-1216C47A. No direct "set" API or seed file. On L-DB2E81BA the request fails with `NoSuchResourceException` (06) |
| 5 | dynamodb create-table PAY_PER_REQUEST / put (attribute_not_exists) / get / update with `ver = :v` / ADD | **works** | `CREATING` -> `ACTIVE`; a duplicate put -> `ConditionalCheckFailedException`; a stale-version update -> `ConditionalCheckFailedException` (07) |
| 5 | sns create-topic / subscribe email / publish | **works** | subscription `PendingConfirmation`; publish returns a MessageId; Subject over 100 chars -> `InvalidParameter`. No email is sent and there's no API to read messages back (07) |
| 5 | scheduler create-schedule -> lambda (rate and at()) | **works and fires** | `rate(1 minute)` invoked the function twice in 75 s; the `at()` schedule fired and was deleted (ActionAfterCompletion=DELETE). Items written by the handler prove it ran (07) |
| 5 | lambda create-function python3.13 arm64 + invoke | **works, but a limited runtime** | Invoke runs the handler: `HELLO-FROM-HANDLER` in LogResult and CloudWatch Logs, and the DynamoDB put succeeded. But `sys.version` = `3.13.0 … [RustPython 0.6.0 with rustc 1.99.1]`, `boto3.__file__ = /var/runtime/boto3/__init__.py` (stub, no `__version__`), and `boto3.client("ec2")` -> `UnknownServiceError: Unknown service: 'ec2'. Valid service names are: sqs, sns, sts, iam, events, … dynamodb, logs, …` (no ec2, no service-quotas) (07) |
| 6 | Terraform hashicorp/aws v6.73.0: dynamodb table + sns topic + email subscription + data sources | **works** | `Apply complete! Resources: 3 added` in 11.8 s; a follow-up `plan -detailed-exitcode` gives `No changes`; default_tags reach DynamoDB; destroy is clean. `data.aws_ec2_instance_type.g4dn.gpus = toset([])` (the GpuInfo gap again) (09) |
| 7 | startup / isolation / pytest | **works** | see below (10, 11) |

## 2. Fault injection: can the emulator return InsufficientInstanceCapacity?

**No.** The docs, the agent skill, the source and the issues were searched, then it was tested live.

1. **Docs:** cli-reference.md says: "The emulator doesn't provide routes to reset state or to control state transitions." The only control route is `GET /__admin/health`. `aws-emulator -h` lists only `-b -p -t -a --idle-timeout -v -h`. The env vars in the router source are `EMULATOR_TELEMETRY`, `EMULATOR_BIND_ADDRESS`, `EMULATOR_DATA_PORT`, `EMULATOR_STACK_SIZE/BYTES` and `EMULATOR_CONFIG`. The documented `config.toml` key is `[telemetry]` only. There is no scenario file, capacity model or fault setting.
2. **Source, `services/service-com-amazonaws-ec2-amazonec2/src/ops/create_capacity_reservation.rs` (775 lines):** contains no `InsufficientInstanceCapacity` and no quota or vCPU check. Its only "capacity" refusal is the emulator's own storage ceiling: `MAX_STORED_CAPACITY_RESERVATIONS = 4096`, answered as `RequestLimitExceeded` "This emulator holds 4096 Capacity Reservations…". `modify_capacity_reservation.rs` has no ICE or quota code either. In EC2, `InsufficientInstanceCapacity` appears only in `state/fleet_placements.rs` (CreateFleet pools that place fewer instances than planned) and in autoscaling.
3. **Emulated FIS** (`services/service-com-amazonaws-fis-faultinjectionsimulator/src/state/api_fault_injection.rs`) says outright: "An action whose injected failure this emulator cannot STATE is not published as a fault here … the EC2 API-error family (`aws:ec2:api-insufficient-instance-capacity-error`, `aws:ec2:asg-insufficient-instance-capacity-error`) … such an action affects no call here". Only `aws:fis:inject-api-internal-error` (500 `InternalError`), `inject-api-throttle-error` (503 `RequestLimitExceeded`) and `inject-api-unavailable-error` (503 `Unavailable`) are honoured. EC2 checks them ahead of every operation (`ec2/src/service/injected_faults.rs`).
4. **Issues:** no open or fixed issue asks for ICE or capacity injection for ODCRs. The ICE mentions are a spread-placement-group RunInstances gap (`20261119T122355Z-ec2-refusal-fidelity-7-net-new-causes-createlaunchtemplate.md`, cause 4) and Batch/ELB/CFN items.
5. **Live test** (`03-fis.txt`, `fis_test.py`, on a fresh emulator): created IAM role `alertx-probe`, an FIS template targeting it, started the experiment, then called with assumed-role creds:
   ```
   == ICE action (aws:ec2:api-insufficient-instance-capacity-error, percentage 100, availabilityZoneIdentifiers use1-az1): status=running
     [probe role] CreateCapacityReservation: SUCCESS cr-000000000000000a3
     [probe role] ModifyCapacityReservation: SUCCESS True
   == internal-error action (service ec2, operations CreateCapacityReservation,ModifyCapacityReservation): status=running
     [probe role] CreateCapacityReservation: ERROR 500 InternalError: An internal error has occurred
     [probe role] ModifyCapacityReservation: ERROR 500 InternalError: An internal error has occurred
     [emulator user] CreateCapacityReservation: SUCCESS          <- only the targeted role is affected
   == throttle action: [probe role] CreateCapacityReservation: ERROR 503 RequestLimitExceeded: Request limit exceeded.
   == after the experiment ended: [probe role] CreateCapacityReservation: SUCCESS
   ```
   Caveats: the experiment clock is compressed. Reading the experiment once it has "completed" withdraws the fault, and `StopExperiment` then fails with `ValidationException … final state`. boto3 retries 500/503 by default, so tests must set `retries={"max_attempts":1}` to see the error straight away.
6. **Quota errors:** none are injectable or enforced (see table rows 2/4).

**What works for AleRTX** (verified in `pytest_demo/test_emulator.py::test_no_capacity_needs_client_side_hook`, passing): a botocore `before-call.ec2` hook raises `ClientError({"Error":{"Code":"InsufficientInstanceCapacity",…}})` for chosen operation names, and every other call still goes to the emulator. That is a small hand-written fault layer *on top of* the emulator, not something the emulator provides. It never reaches the wire, so it can't be used with the Bash wizard (the AWS CLI), with Terraform, or inside the emulator's Lambda.

## 7. Startup, isolation, pytest

- **Startup:** `emu.py start` reported `startup_s` 0.248 (port 9297), then 0.252, 0.229, and 0.23–0.37 s across 9 pytest setups. That's the time from process spawn to the `/__admin/health` `ok` response. Teardown (SIGTERM, clean exit, files deleted) took about 0.02 s. RSS was about 320 MB after startup (docs: about 160 MiB idle).
- **Isolation:** each process has its own in-memory state, keys and certificate. `-p 0` lets the OS pick a port, which is read from the JSON startup line `{"message":"emulator server information","endpoint_url":"https://127.0.0.1:NNNNN",…}`. `test_isolation_b` (a new emulator) sees no reservations from `test_isolation_a`. There's no reset API: a clean state means a new process. Each emulator is one account (`000000000000`) and effectively one Region.
- **pytest wiring:** in the demo's `pytest_demo/conftest.py`, a function-scoped fixture does this:
  1. Deletes every `AWS_*` env var.
  2. Calls `Emulator(port=0, idle_timeout=600).start()` (`--idle-timeout` kills forgotten emulators).
  3. Sets the 8 env vars.
  4. Resets `boto3.DEFAULT_SESSION = None`.
  5. Yields, then sends SIGTERM.
  
  **Pitfall found:** without step 4 the second test fails with `AccessDenied: Sign the request with the emulator credentials`, because boto3's cached default session keeps the previous run's per-start keys.
  
  Results (uv, Python 3.13, boto3 latest): `9 passed in 3.74s` serial (wall 4.3 s incl. uv), `9 passed in 1.93s` with `pytest -n 4` (xdist, one emulator per test per worker). No emulator processes were left over.
- Alternatives from the docs: Docker (same CLI), or embedded mode, which is Rust-only (AWS SDK for Rust) and so not usable from Python tests. The binary is 1.1 GB, so CI needs the RPM (203 MB) cached.

## Fidelity scores (release v1.0.553)

The release notes body contains only a list of fixes. The scores ship as the release asset `scores.json.gz` (commit `d587c76…`, scoredAt 2026-11-21T05:16Z, 46,037 test units). They were counted per service with `scores.py` (output `12-fidelity-scores.txt`). These are this note's own aggregation of the published per-test outcomes, not a headline figure printed by AWS:

| service | single-service tests passed | all tests involving the service |
|---|---|---|
| EC2 | **1957 / 2758 (71%)** | 2706 / 4013 |
| Service Quotas | **62 / 289 (21%)**: 227 of 249 wire tests fail | 62 / 289 |
| DynamoDB | 1796 / 2100 | 2388 / 2778 |
| SNS | 282 / 296 | 600 / 676 |
| Scheduler | 124 / 147 | 178 / 204 |
| Lambda | 584 / 810 | 2535 / 3112 |
| FIS | 98 / 101 | 102 / 109 |

Units mentioning the AleRTX operations:
- CreateCapacityReservation: 18 pass / 6 fail
- ModifyCapacityReservation: 13 / 1
- CancelCapacityReservation: 19 / 5
- DescribeCapacityReservations: 11 / 1
- DescribeInstanceTypes: 2 / 8
- DescribeInstanceTypeOfferings: 5 / 6
- DescribeAvailabilityZones: 46 / 43
- GetServiceQuota: 7 / 0
- ListServiceQuotas: 9 / 0

Failing ODCR units:
- `ec2-capacity-reservation-error-paths` (body mismatch on CreateCapacityReservation)
- `ec2-describe-capacity-reservations-contract`
- `ec2.op-contract-modify-capacity-reservation-state-conflict`
- `ec2.capres-*` instance-consumption cases. These don't matter to AleRTX, which never launches instances.

## Relevance to AleRTX (facts only)

- **Probe success path, cancel (notify mode), keep (hold mode), grow/shrink an existing ODCR, end-date expiry, teardown listing by tag and state:** all exercisable on the emulator with the real boto3/CLI calls.
- **Probe failure path ("no capacity")** cannot come from the emulator: you need a client-side botocore hook or a stub. Generic EC2 failures (500/503) *can* come from emulated FIS for a target role.
- **Quota check:** L-DB2E81BA doesn't exist, quotas aren't enforced against ODCRs, and the G/VT quota defaults to 0 under a non-real code. The quota-shortfall path needs a fake or a code mapping.
- **Wizard GPU totals:** the emulator returns no GpuInfo for G/P types, so describe-instance-types must be faked for those tests.
- **Lambda in the emulator:** the handler can't create ODCRs (no ec2 in the stub boto3, and RustPython). Test the handler by calling it in-process from pytest against the emulator endpoint. Scheduler -> Lambda wiring can be smoke-tested with a trivial handler.
- **Terraform:** a DynamoDB + SNS (+ email subscription) config applies, plans clean and destroys. The rest of the AleRTX stack (scheduler, lambda, iam) was not applied with Terraform.

## Not tested / issues encountered

- **Vendored real boto3/botocore inside the emulator Lambda:** not tested. Open issues in the repo suggest it would fail: `20261105T083215Z-…-has-no-socket-extension.md` (`No module named '_socket'`) and `…-has-a-crippled-stdlib.md` (`os.register_at_fork` missing).
- Real-AWS comparison of any behaviour above: not done (out of scope, no real calls).
- The ODCR count ceiling of 4096 per emulator (`RequestLimitExceeded`) was read from source, not exercised.
- Two small differences seen but not proven against AWS:
  - `State` is `active` immediately on create.
  - `availability-zone-id` is rejected as a describe filter.

## Files

- Evidence: the raw outputs of the original run (not published):
  - `01-odcr-create.txt`
  - `02-odcr-modify.txt`
  - `03-fis.txt`
  - `04-ec2-describe.txt`
  - `05-quotas.txt`
  - `06-quotas-set.txt`
  - `07-services.txt`
  - `09-terraform.txt`
  - `10-pytest-serial.txt`
  - `11-pytest-xdist.txt`
  - `12-fidelity-scores.txt`
  - `13-odcr-expiry.txt`
  - the scripts, `tf/`, `pytest_demo/`, `docs/` (fetched user-guide markdown) and `scores.json`
- No emulator processes were left running.
