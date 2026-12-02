# AleRTX architecture assessment: synthesis (the maintainers, 2026-11-23)

← [README](../../README.md) · [Docs index](../README.md)

Inputs: three independent reports on v1's `main` after the Candidate List rename (read-only clones, no AWS calls):
- Analyst A — lens: fit and migration
- Analyst B — lens: security design (a different model family from A and C)
- Analyst C — lens: devil's advocate
- the AWS facts the maintainers re-checked themselves

## Verdicts

| | Q1: CLI + backend fits better? | Q2: access path |
|---|---|---|
| Analyst A | Yes, high. Migrate before the live smoke test. | (d) CLI writes DynamoDB directly; Cycle re-validates. (c) function URL as step-up for identity. |
| Analyst B | Yes, high. Run the live smoke test as a baseline first. | (a) direct `lambda:InvokeFunction` on a control Lambda. |
| Analyst C | Not yet, medium. Make IAM static first, run the live smoke test on tfvars, decide on measured churn. | If built: (a) direct Invoke. (d) is "the trap". |

The maintainers' verdict:
- **Q1: yes.** The core evidence (all three agree on it): every Watch edit today is a `terraform apply` that rewrites an IAM policy (`terraform/iam.tf:8-62` derives quota regions, the hold Modify grant and grow ARNs from the Watches), so routine "I need GPUs tomorrow / done" edits need IAM-admin credentials plus Terraform state. There is also no `status` view of Holds at all. The engine already takes a parsed `Config` (`engine.py:405`) and already handles Watches removed or edited between Cycles (ADR 0003/0004/0008), so the 2,347-line engine barely changes. Analyst C's dissent is valuable but rests on "churn is unknown"; the owner's proposal states the churn pattern. Analyst C's useful point is adopted: making the Cycle IAM static is the first ticket, because it is needed by both designs and carries most of the security gain.
- **Q2: (a) direct Invoke of a dedicated control Lambda**, 2 of 3 analysts, and it best matches "no open ports, no OIDC, temporary credentials". Rejected (d) because validation would only run client-side before commit, the operator credential would need DynamoDB write + EC2/Service Quotas reads + tagging (+ Create/Cancel for the Probe in Analyst A's sketch), and one malformed document currently fails the whole Cycle (`handler.py:33`, `Config.from_payload` raises). Analyst A's defence-in-depth points are kept: the Cycle re-validates and enforces the envelope per Watch.

## Recommended split

Terraform (rare, admin credentials):
- the whole stack, `home_region`, `alert_email`, `probe_frequency_minutes` and the timings (they drive the schedule rate, alarm period and Lambda timeout, `main.tf:63-65,190,207`), `extra_tags`, `reserved_concurrency`;
- NEW: a config table, the control Lambda, an `alertx-operator` role (or a policy for an Identity Center permission set);
- NEW: the **envelope** = what the stack may ever reserve: allowed instance-type patterns, allowed regions, max instances per Create, max Watches, whether Holds / open-ended Holds are allowed, and (decision D2) enrolled existing ODCR IDs for grows.

CLI (`alertx`, Python, same package as the engine; frequent, operator credentials):
- `watch add|edit|rm|ls`, `list add|rm`, `diff`/`preview` (per-Watch diff + worst-case daily cost + affected Holds), `apply -f watches.yaml` (git-friendly, replaces `terraform plan` as the review step), `status` (Holds, pending releases, last outcomes, `last_error`), `history`, `rollback`.
- Teardown stays an admin action (it pauses the schedule, zeroes concurrency, destroys).

## Security design (Q2)

Access path: CLI → AWS Lambda `Invoke` API (SigV4) → `alertx-control`. Nothing of ours listens on the internet: no API Gateway, no function URL, no VPC. Unauthenticated or IAM-denied calls never reach the function and aren't billed as invocations.

Credentials (no long-term keys, no OIDC to build):
1. IAM Identity Center: `aws sso login --profile alertx` with an AleRTXOperator permission set (AWS CLI handles the browser flow).
2. No Identity Center: `aws login` (console sign-in → temporary credentials, auto-refreshed), or `aws sts assume-role` into `alertx-operator` with `aws:MultiFactorAuthPresent` in the trust policy.
The CLI uses only the boto3 default chain and embeds no ARNs.

Principals:
- Operator: only `lambda:InvokeFunction` on the control function's alias. Nothing else; status also goes through the control Lambda.
- Control Lambda role: Get/Put on the config table; read-only on the state table + `outstanding` index; read-only EC2/Service Quotas lookups for the account checks; `sns:Publish` for a "config changed" email. No EC2 writes; cannot invoke the Cycle. **Superseded in part by [ADR 0013](../adr/0013-release-cancels-through-the-settings-lambda.md) (owner, Q19):** the settings Lambda (this control Lambda) also cancels this stack's own Holds for `alertx release`, under the Request's Lease, with `CancelCapacityReservation` only on reservations tagged `alertx:stack=<name>` and Candidate-item writes on the state table.
- Cycle role, made static: `GetItem` only on the config table (cannot rewrite its config); `CreateCapacityReservation` conditioned on the envelope (`ec2:InstanceType`, `ec2:InstanceCount` ≤ max, `ec2:Region`, `ec2:InstancePlatform`, `aws:RequestTag/ManagedBy` + a new `alertx:stack` tag; Deny `ec2:EndDateType=unlimited` if open-ended Holds are off); Cancel/Modify only on reservations tagged ManagedBy + this stack; Modify on enrolled external ODCRs; quota reads for allowed regions.
- IAM can cap **creates** but not **grows**: `ModifyCapacityReservation` has no `ec2:InstanceCount`/`ec2:InstanceType` condition key (verified; all three analysts and the maintainers). Grow targets must be capped in code, so the enrolled-ARN list is the IAM boundary for growing a user's ODCR.

Validation, in layers:
1. CLI (same validator, for fast feedback);
2. control Lambda (authoritative, before commit; conditional write on `version`, operation id for idempotent resends);
3. Cycle re-validates and enforces the envelope **per Watch** (an invalid Watch becomes a skipped Watch whose pending work still runs; existing `SkippedWatch` path);
4. IAM conditions on Create;
5. the account's vCPU quota.

Fail closed: a missing, unreadable or unknown-schema config document must never be read as "zero Watches" (that would silently stop every search and retire Watches through the recovery path, `engine.py:458-461`). Keep the last valid version, alarm, keep recovery running.

Audit: CloudTrail data-event selector on the control function only (Lambda Invoke isn't logged by default; ~$0.10 per 100k events), the append-only config history, and a "config changed: <diff>" email on every write. That email is what tells you a stolen credential is in use. The control Lambda cannot see the caller's IAM ARN on a direct Invoke (verified). That's fine for one operator per stack. If several people with different rights ever share a stack, switch the transport to a function URL (AWS_IAM) or IAM-auth API Gateway, which pass `userArn`; the control code stays the same.

Data model: a separate config table with one document item `pk=config`: `version` (optimistic lock), `schema`, `doc` (exactly today's payload shape, so `Config.from_payload` is reused), `updated_at`; plus append-only `config#v<n>` history items. One document gives each Cycle an atomic snapshot (Candidate List order and cross-Watch checks hold), read once per Cycle with a consistent read.

Side finding (Analyst B, pre-existing): two AleRTX stacks in one account share the literal `ManagedBy=AleRTX`, so neither marker identifies the stack. Add an `alertx:stack=<name>` tag to scope Cancel/Modify and teardown.

## What changes (Analyst A's mapping, checked)

- Stays: engine policy, `aws.py`, `notifier.py`, `ports.py`, state table + index, Scheduler → Lambda → SNS, lease/timeout arithmetic, teardown decision logic, ~240 scenario tests (the harness seam is a payload dict, `tests/harness.py`; `World.configure` would write it to the config table instead).
- Changes: `handler.py` (loads the document), `config.py` (becomes the only validator: port the 30 `validation` blocks in `variables.tf` and the `main.tf:122-134` precondition), Terraform (drop `watches`/`candidate_lists`, the payload and the Watch-derived IAM; add config table, control Lambda, operator role, envelope), the wizard's per-Watch flow becomes `alertx watch add` (largest rework), teardown also reads the config table.
- Migration safety (Analyst C): remove `watches` from `variables.tf` in the same release, so an old checkout fails at plan instead of overwriting CLI edits; import once with `alertx apply -f`.

## Proposed sequence (harness-sized PRs)

0. Spec + ADR 0010 (config store, envelope, operator), changing the v1 stories on reviewing and hand-editing the tfvars, and adding CLI stories.
1. Static Cycle IAM + envelope + stack tag (useful even if the CLI were dropped).
2. Python validator port (all HCL rules, including those of the AZ-choice change) + per-Watch skip reasons + fail-closed.
3. Config table + Cycle reads the document + constant schedule input + test harness writes the document.
4. Control Lambda (validate, preview/diff, versioned put, status, config-changed email) + operator role.
5. CLI core (`apply -f`, `diff`, `watch add|rm|ls` non-interactive, `status`, `history`).
6. Interactive `watch add` (port the wizard's per-Watch checks). Large: split in two.
7. Slim `setup` (stack + envelope), teardown reads config, README.
Then search schedules per Watch on the new contract, then the live smoke test on the final path. The AZ-choice change (in review) merges as it is; its HCL rules become part of step 2.

## Decisions for the owner (the maintainers' recommendation in brackets)

D1. Access path: direct Invoke of a control Lambda, or the CLI writing DynamoDB directly? [direct Invoke]
D2. Growing an ODCR you already own: enrol its ID in Terraform (exact ARN in IAM, as today) or a consent tag you place on it from the CLI? [enrol in Terraform; growth can't be capped by IAM, so keep the ARN boundary]
D3. Pre-deploy Probe: keep it as a CLI command with extra operator rights, or drop it since the first Cycle after `watch add` probes within one frequency? [drop it; the first Cycle is the probe]
D4. When to run the live smoke test: before the migration as an engine baseline, or after it on the final path? [after; it runs on the real final path once]
D5. Envelope defaults. [types `g*`, regions = home region, max 4 per Create, Holds on, open-ended Holds on as the spec allows]
D6. Keep tfvars Watches as a second input? [no; one source of truth, `apply -f` for git]
D7. Who may share a stack? [one operator trust level; revisit transport if that changes]

## AWS facts (VERIFIED unless marked)

- Lambda Invoke is a CloudTrail data event, not logged by default (repost.aws/knowledge-center/lambda-user-invoked-function; lambda/latest/dg/logging-using-cloudtrail.html).
- Directly invoked Lambda gets no IAM caller identity: context `identity` is Cognito-only (lambda/latest/dg/python-context.html).
- Function URL (AWS_IAM) passes `requestContext.authorizer.iam.userArn`; API Gateway IAM auth passes `$context.identity.userArn` (lambda/latest/dg/urls-invocation.html; apigateway access-logging variables).
- CreateCapacityReservation condition keys include ec2:InstanceType, ec2:InstanceCount, ec2:Region, ec2:AvailabilityZoneId, ec2:InstancePlatform, ec2:EndDateType, aws:RequestTag; ModifyCapacityReservation only aws:ResourceTag, ec2:Attribute(/name), ec2:CapacityReservationFleet, ec2:FutureCapacitySpecification, ec2:Region (service-authorization/latest/reference/list_amazonec2.html). Whether ec2:Attribute/InstanceCount can cap a grow: UNVERIFIED.
- `aws login` gives temporary credentials from a console session and refreshes them (cli/latest/reference/login; AWS Security Blog "Simplified developer access to AWS with 'aws login'"). `aws sso login` for Identity Center.
- dynamodb:LeadingKeys needs ForAllValues plus a Null guard (amazondynamodb/latest/developerguide/specifying-conditions.html).
- DynamoDB item 400 KB max; Scheduler Input 256 KB max (size is not a reason to migrate).
- UNVERIFIED: whether API Gateway bills REST/HTTP requests that fail IAM auth (only WebSocket is documented as not billed). Irrelevant for path (a).

## To measure in the live test
IAM caps actually deny an over-envelope Create (and the engine classifies it as not "no capacity"); config read latency at Cycle start; remove/re-add between Cycles (no duplicate Alerts, Holds still tracked); a raw write that bypasses the control Lambda gets skipped per Watch; a CLI write appears in CloudTrail with the SSO session name; credential refresh during a long `watch add`.
