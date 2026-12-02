# Contributing to AleRTX

← [README](README.md) · [Docs index](docs/README.md)

Start with [GLOSSARY.md](GLOSSARY.md): the code and docs use its terms exactly. [docs/how-it-works.md](docs/how-it-works.md) shows the decision flow. Report a bug or propose a change in the repository's issues.

## Run every check

```sh
scripts/check.sh         # pytest, mypy, Terraform tests in every test root, offline smoke tests
scripts/check.sh --terraform  # Terraform tests in every test root
scripts/check.sh --fast  # pytest -m "not emulator", mypy, Terraform validation in every test root
```

When this script was added, the gated checks took 31 min 20 s in full mode and 52 s in fast mode on an 8-vCPU machine, excluding queue time. All modes run offline checks against local fakes or mocked AWS providers. Terraform init may download providers.

Install Bash 4.4 or newer, uv and Terraform on `PATH`. On macOS, install a newer Bash if the system version is too old. For emulator tests, install `aws-emulator` on `PATH` or set `ALERTX_EMULATOR_BIN` (see [Python tests](#python-tests)).

Full and fast modes run mypy and Terraform before pytest. Set `CHECK_PRE_HOOK` to a shell command to request admission before each Python test suite, including offline smoke in full mode. Each invocation announces `pre-hook: waiting…` and forwards the hook's stderr to the terminal. A failed hook stops the run.

Suite lines have the form `<suite> PASS|FAIL|INTERRUPTED <seconds>s`. A hook line has the form `pre-hook PASS|FAIL <seconds>s (queue, not in overall)`. The `overall PASS|FAIL|INTERRUPTED <seconds>s` line excludes time spent in both hooks. Suite failures allow later suites to run and produce a nonzero exit. Ctrl-C ends the run with status 130. For prompt CI cancellation, signal the whole process group (for example, run the check under `timeout`). Sending SIGTERM only to the script PID delays cancellation until its foreground command returns. If a script starts `scripts/check.sh` as a background job, Ctrl-C can't stop it, because the shell ignores SIGINT for background jobs. Cancel it with `kill -TERM -<pgid>` only if the launcher started the check in its own process group (for example `setsid scripts/check.sh`, or CI's job). A background job in a shared group has the launcher's PGID, so signal the script's PID instead, and accept the delay described above.

The first and last `Log:` lines give the unique path `${TMPDIR:-/tmp}/check-<tree>-<mode>.<suffix>.log`. `check-<tree>-<mode>.latest.log` points to the newest run started for that tree and mode. In a checkout, `<tree>` identifies the committed tree and the opening line notes any uncommitted changes.

Three tiers of the Python tests:

- **Fast tier**, for an inner loop: `uv run pytest -m "not emulator"`, under a minute. `tests/conftest.py` marks every test that uses an emulator, directly or through a fixture such as `world`, with `emulator` (`tests/test_markers.py`). Every emulator comes from the `unstarted_emulator` fixture or from a worker's warm spares (`tests/spares.py`), which only the `emulator` fixture takes, so the fast tier needs no `aws-emulator` binary.
- **Your area:** `uv run pytest tests/test_<area>.py`.
- **The full suite**, before a merge: `uv run pytest`. Every run lists its 25 slowest tests (`--durations=25` in `pyproject.toml`).

`SMOKE_WORKERS` sets the worker count for `smoke/tests/run.sh`. It defaults to 4 locally, and CI sets it to 2.

Every PR push runs `static`. To request the full CI (the four emulator shards and offline smoke), add the `ci:full` label. Until then, the required `checks` job stays red because the full CI has not run. The label stays on the PR, so later pushes also run the full CI. Add it when the PR is ready to merge. PR checks test the PR head commit; rebase onto main before adding `ci:full`. Maintainers wait for `checks` to pass before merging. On a push to `main`, the `plan` job (`scripts/ci_full_needed.py`) skips the full CI only if the pushed commit is the merge of one PR, has the same tree as that PR's head, and one attempt of a `checks.yml` PR run on that head passed every full job (the four `pytest` shards, `smoke`, `static` and `checks`), with the step `Tested commit is the PR head` passed in each job that checks out code. A run without that step, such as one from an older workflow revision, gives the full CI. This evidence covers mistakes and old runs, not a maintainer who edits the workflow to fake the step. In all other cases the full CI runs: a PR that was behind `main`, a direct push, or any API error. The job summary gives the reason, and a manual run (`workflow_dispatch`) always runs the full CI's jobs: on a branch, its shards leave out the `matrix_full` rows as a PR's do; on a `v*` tag, they run every row.

GitHub Actions runs the fast tier in `static` and the emulator tier in time-balanced shards with two pytest workers each. On a PR and on `main`, the shards leave out the fault matrices' `matrix_full` rows (`-m "emulator and not matrix_full"`): `tests/test_teardown_gate_matrix.py` keeps the first row of each outcome (each refusal message, with the table where the message names it, each containment and the history fallback), the first of each run kind, and every containment row, by a rule written there. For the Cancel, DeleteTags, fence and restore rows, a containment row is kept only as the first of its outcome, and the rows it names (the Cancel rows where the stack tag is removed before the lock's re-read) are kept as well. That is one row per outcome, not per read boundary: the other reads of a check, and the resumed variants of each check, run on tags and in the local full check. A push of a `v*` tag runs every row, as does `scripts/check.sh` without arguments; the plan never skips a tag's full CI. Refresh the committed `.test_durations` after timing changes with `uv run --locked pytest -m emulator -n 4 --store-durations --clean-durations` (about 15 min, with `aws-emulator` on `PATH` or `ALERTX_EMULATOR_BIN` set). pytest-split records every worker's tests under xdist, and shard balance needs only the tests' relative weights, so a parallel run will do; `-n 0` gives serial times.

To refresh one file, run `uv run --locked pytest -n 4 --store-durations tests/test_teardown_gate_matrix.py` (substitute the target file). Omit `--clean-durations` to retain measurements for other files.

In an Actions run, the longest parallel job sets the critical path into `checks`. Public repositories run GitHub-hosted standard runners at no cost. The job durations still set the wait for `checks`; in a private fork they also set the billed minutes (each job's duration rounded up to a whole minute).

Each release: refresh the dated prices in `docs/costs.md`, `docs/examples.md` and the README's use cases from the AWS Price List API, with their check date.

## Layout

The Lambda engine lives directly in `src/alertx/`. The engine uses only what the AWS Lambda Python 3.13 runtime provides (boto3/botocore).

| Module | Role |
|---|---|
| `cli/__init__.py` | Click entry point, deploy prompts and saved-plan approval. |
| `cli/stacks.py` | Account-bound Stack resolution and local records. |
| `cli/bucket.py` | State bucket protections, records, conditional puts and deletes, the deploy lock, refusing a deploy during a teardown, listing a prefix's versions, its creation date, and deleting one batch of versions by ID. |
| `cli/settings.py` | Stack questions, defaults and validation. |
| `cli/groups.py` | The CLI's check of a hold Request's Capacity Reservation groups, with the admin's own login: each exists in its region, is a Capacity Reservation group in this account, and is listed once. |
| `cli/questions.py` | Guided Request questions, Candidate assessments and quota messages. |
| `cli/fields.py` | Shared conversions for Request flags and guided answers. |
| `cli/requests.py` | `alertx request add`, `ls`, `edit` and `rm`: Request flags, the CLI's own check, and the invoke contract of the settings Lambda's `live` alias (exit 2 refused, exit 1 failed). |
| `cli/holds.py` | `alertx release` (the Hold shown, the exact-`yes` confirmation, `--reservation`) and `alertx status`. |
| `cli/alert_email.py` | Whether the stack's alert email subscription is confirmed (`status` and `deploy` warn while it is not), and sending its confirmation again. |
| `cli/backup.py` | `alertx export` and `alertx restore`: the Export file as YAML (PyYAML, CLI-only; the safe loader and dumper, extended only to keep numbers exact and refuse what would re-type a value), the CLI's restore check, and `render()` and `publish()` for teardown (`exclude` by owner key, an atomic write read back byte for byte, never over a file). |
| `cli/terraform.py` | Version check, staging, provider cache and planning; `apply_staged`, the one plan-and-apply of `alertx deploy` and teardown (account pin, deploy lock, the destroy plan's check). |
| `cli/gate.py` | The evidence captured under the teardown lock and the ordered checks immediately before each destructive call: the destroy apply, Cancel and DeleteTags, the fence and restore writes, each batch of the state's version deletes, and DeleteBucket (ADR 0015). |
| `cli/teardown.py` | `alertx teardown`, with the admin's login: pause and fence, the inventory merged by reservation, delete or leave alive, the export, `terraform destroy`, the bucket; every run works everything out again from AWS; a lock (conditional create, takeover and release) and a journal of defaults bound to its deployment in the state bucket; its waits on an injected `Clock`, and every AWS read after the lock through an injected reader, `TeardownReads`, whose clients teardown's writes share and whose observer sees each call. |
| `cli/resources.py` | Teardown's inventory of the stack's module resources: each resource of `terraform.physical_names` looked up in AWS by its identity, observed present, absent or unknown; whether the stack is intact and whether it is empty, both fail-closed. |
| `engine.py` | The cycle engine, `run_cycle(config, now, aws, store, notifier)`. It holds all the policy and sees AWS, the store and the notifier only through interfaces, so it never imports boto. |
| `ports.py` | The `Aws` interface the engine uses and its value types. It imports no boto, so importing the engine loads neither boto3 nor botocore. |
| `aws.py` | The AWS adapter: `Boto3Aws`, the boto3 implementation of `Aws`, with regional clients for Create and release, and Resource Groups clients for a Hold's group joins. It classifies AWS errors. |
| `aws_faults.py` | Test-only fault layer: scripted `InsufficientInstanceCapacity`, errors, ignored calls and lost responses, which AWS Emulator can't produce. Delete it once the emulator can. |
| `store.py` | The DynamoDB state store. See below. |
| `notifier.py` | Publishes Alerts to the SNS topic, one method per Alert kind, and the settings Lambda's "Requests changed" email. Every email format lives here. |
| `config.py` | Builds the Cycle's `Config` from the stack settings and the Requests document: each valid Request as its Candidates, keyed `<name>~<id>/<instance_type>@<region>`, and the reasons for each skipped Request. |
| `config_store.py` | Reads the Requests document from the config table, and refuses one it can't trust (the Cycle then fails closed); `no_constant`, which refuses `NaN` and `Infinity`, is shared with the settings Lambda. Builds the one transaction every writer uses for a new version and its history item. |
| `validation.py` | Validates a logical Request and its ordered Candidates and returns field-specific reasons. |
| `quota.py` | Free regional vCPU quota, as the engine's quota gate counts it. |
| `probe_match.py` | Which reservation a Probe's Create made, by its client-token tag: the one pure rule the engine and teardown share (token, shape, ambiguity). |
| `handler.py` | Thin Lambda handler: wires the real adapter, store and notifier, runs one Cycle and logs what it found. The schedule's input names the tables; it reads `ALERTX_TOPIC_ARN` from the environment. |
| `settings.py` | The settings Lambda: the writer of the Requests document and the op table. It serves `ls` (and `ls` raw: each Request as its stored text, for export), serves `lookup` for Candidate assessment, commits `add`, `edit`, `rm` and `restore` with resend receipts and change email, and hands `status` and `release` the document it read (`alertx.holds`). Edits, removals and restores check `based_on`. `removed` and the pending-work index track earlier Holds and pending work. `removed_at` and `removal_flags` track the reuse window, mode and idle removals. It never raises to Lambda. |
| `holds.py` | The settings Lambda's state ops: `release`, through the engine's `release_hold` on the Cycle's transport, and the `status` answer. `DescribedHold` is the Hold shape it shares with `cli/holds.py`. |
| `status.py` | A stack's Requests by owner key, one Generation each, read from the state for `status`, `release`, `request ls`, plus `lookup` for Candidate facts, offered AZ IDs, free quota and eligible reference reservations. |

| Terraform | Role |
|---|---|
| `terraform/` | The stack as a reusable module, with the stack settings contract and its validation in `variables.tf`. `package.tf` builds the Lambda package without `aws_faults.py`, for both Lambdas; `settings.tf` holds the settings Lambda, its `live` alias and its role. |
| `deploy/default/` | The root staged by `alertx deploy` for S3 state, also usable directly with local tfvars. |
| `deploy/sandbox/` | The maintainers' sandbox deployment. |

Other directories: `smoke/` (the live smoke test, see [docs/maintainers/smoke-test.md](docs/maintainers/smoke-test.md)), `tests/` (the Python tests).

### The engine in more detail

`run_cycle` runs Requests concurrently, each on the Candidates path, even with one Candidate. A Request's candidates run one after another under the Request's own Lease ([ADR 0008](docs/adr/0008-candidates.md)). For each Candidate, the engine:

1. claims the Candidate, recording the Probe it is about to send;
2. finishes any earlier Probe that has no saved outcome;
3. releases any reservation still pending release;
4. sends the Probe if it is due and no Candidate of the Request had work left over;
5. persists the state and sends the Alerts.

It also finishes the pending work of Requests that no longer run: removed, or skipped as not yet active. It uses the Request as it was saved, and never probes them ([ADR 0003](docs/adr/0003-pending-work-index.md)). It persists in the middle of a Request, so callers must not publish the Alerts it returns again ([ADR 0001](docs/adr/0001-engine-owns-per-request-persistence.md)).

Each Request gets up to 27 seconds, subject to the Lease and the remaining Lambda time. The handler drains workers before returning ([ADR 0002](docs/adr/0002-request-worker-lifetime.md) has the timing and replay rules).

- A failed Request appears in `transient_requests`.
- A Request that no longer runs, but whose pending work the Cycle finished or advanced, appears in `recovered_requests`.
- A Request with multiple Candidates whose own item couldn't be read or written appears in `transient_candidates`. Each candidate it didn't finish is transient and records the list's failure as its `last_error`.
- A transient Request's conditional, best-effort DynamoDB update records `last_error` and `transient_at` alongside the last capacity observation.

### The state store

`store.py` keeps one item per Candidate (`request#<name>~<id>/<type>@<region>`) and one shared item (`candidates#<name>~<id>`). Manual entries without a Request id omit `~<id>`. A list's item holds its Lease, finished flag and winner, and the candidate whose Create may be in flight. Writes are conditional. A short Lease per Request and per list keeps overlapping invocations from both probing. Items with pending work are also in the sparse `outstanding` index.

## Python tests

The tests run the real handler, engine and AWS adapter in-process against [AWS Emulator](https://docs.aws.amazon.com/emulator/latest/userguide/). They never call real AWS: each test strips every `AWS_*` variable and uses only the credentials of its own emulator. `tests/conftest.py` enforces it for the whole suite and every process it starts: fake credentials, no profile, no instance metadata service, every endpoint a closed local port (`AWS_ENDPOINT_URL=https://127.0.0.1:9`, which the emulator fixture replaces with its own), and a `before-send` hook on every botocore session that refuses a host other than the emulator or a local fake. Child interpreters (the fake `terraform`, smoke's Python) get the hook from `tests/guard/sitecustomize.py`, on their `PYTHONPATH` (`tests/test_no_real_aws.py`).

Requirements: [uv](https://docs.astral.sh/uv/) and the `aws-emulator` binary. [Install it](https://docs.aws.amazon.com/emulator/latest/userguide/) from the RPM or Debian package; [docs/research/aws-emulator.md](docs/research/aws-emulator.md) shows how to unpack the RPM without root. The tests look for `aws-emulator` on `PATH`. To use another binary, set `ALERTX_EMULATOR_BIN`:

```sh
ALERTX_EMULATOR_BIN=/path/to/aws-emulator uv run pytest
```

`uv run` creates `.venv` on Python 3.13 with the dev dependencies. The tests run on 4 workers by default (`-n 4` in `pyproject.toml`), with no environment variable needed; 4 workers suit an 8-vCPU machine. An explicit `-n` overrides it; `-n 0` runs them serially, for debugging (`tests/test_pytest_config.py`). A test that took a warm spare holds an emulator that exits after 120 s without a request (`IDLE_TIMEOUT_S` in `tests/spares.py`): if you stop at a `--pdb` or `breakpoint()` prompt for longer, its next AWS call fails to connect. Restarting it without the timeout would lose its tables, and the emulator cannot change the timeout while it runs, so for a longer session raise `IDLE_TIMEOUT_S` locally. A cold-started emulator keeps the default of 600 s.

A few tests read git's tracked-file list (`tests/checkout.py`). In a copy without a git checkout, such as a `git archive` export, they skip with the reason "needs a git checkout (tracked-file list)". A new test that needs the tracked-file list uses `tracked_files()` from there; one that needs another git command extends that module. A git error in a checkout fails the test.

### How the harness works (for new scenario tests)

- `emulator` fixture (`tests/conftest.py`): a fresh emulator for every test, on a port the OS picks, with its own HOME.
  - It takes a warm spare of the worker's if one of its kind is ready, and otherwise starts the `unstarted_emulator` fixture's emulator. A test about starting one (`tests/test_emulator.py`) takes that fixture instead of building an `Emulator` itself, so it is marked `emulator` too. `Spares` builds its own (`tests/spares.py`); a test of the pool (`tests/test_spares.py`) takes `unstarted_emulator` too, for the marker.
  - It resets `boto3.DEFAULT_SESSION`, because a cached session keeps the previous emulator's keys and fails with `AccessDenied`.
  - Each emulator is one account and one Region (`us-east-1`).
  - The emulator holds a new DynamoDB table in CREATING for 3 s of real time. The `world` fixture creates its two tables together, then waits for both (`tests/test_world.py`).
  - Warm spares (`tests/spares.py`): while tests run, each worker keeps two new emulators starting for the tests to come, with the World's tables already created when those tests use a World, so most of the 3.5 s passes during earlier tests. Each spare is a new process that serves one test, never a reset one: the emulator has no reset route, and a cancelled reservation still reads (`tests/test_spares.py`). Its start and its tables run in a process of its own (`tests/spare_start.py`), so it shares no botocore client, session or patch with the running test, and it idles out after 120 s. A starter that takes over 60 s is stopped with its emulator, logged once, and the test starts its own. `tests/test_isolation.py` runs two tests in order through these fixtures, and checks that the second sees nothing the first left. A test that finds no spare of its kind starts its own.
- `faults` fixture: the `FaultLayer`, installed on the shared Session. All its rules apply only during the given cycles (numbered from 0). Apart from `response_lost`, a faulted call is stopped client-side and never reaches the emulator:
  - `faults.no_capacity(type, az_id, cycles=..., count=None)` makes `CreateCapacityReservation` fail with `InsufficientInstanceCapacity`.
  - `faults.error(operation, code, cycles=..., when=None)` fails any AWS operation (e.g. `"CancelCapacityReservation"`, `"Publish"`) with that error code; with `when`, only the calls whose parameters it matches.
  - `faults.before_call(operation, script, cycles=...)` runs `script(params)` before a matching API call reaches AWS.
  - `faults.no_op(operation, cycles=...)` answers an empty success without sending the call, e.g. a cancel that doesn't take.
  - `faults.response_lost(operation, cycles=...)` lets the call through, then makes the SDK retry it as if the response was lost.
  - `faults.report_state(operation, states, cycles=...)` lets `CreateCapacityReservation` or `DescribeCapacityReservations` through, but reports the given reservation states, one per call, then the real ones. A state of `None` answers `InvalidCapacityReservationId.NotFound`.
  - `faults.edit_response(operation, edit, cycles=...)` runs `edit` on each matching response from the emulator. Use `DescribeByClientTokenTag` for lookups by client-token tag or `DescribeReservationState` for reads by reservation ID.
  - Rules apply only while a cycle runs, so the harness's own calls between cycles are never faulted.
- `world` fixture (`tests/harness.py`): the stack's state and config tables and topic, plus an SQS queue subscribed to the topic so that published Alerts can be read back.
  - `world.configure(requests=[...], **settings)` writes the Requests document (and its history item) and sets the stack settings. It takes v2 Requests (`request(name, mode, candidates=[...])`) and the older one-entry helpers (`notify_request`, `hold_request`): each entry is one Candidate, and the World answers for it by the entry's name (its state, Alerts and report entries).
  - `world.write_document(doc, schema=2)` and `world.delete_document()` write any document, or none, for the fail-closed scenarios.
  - `world.regional_session()` returns the fault-instrumented Session for regional clients.
  - `world.run_cycle(context=...)` accepts an optional Lambda context and returns the handler response (`probes`, `alerts`, `transient_requests`, `recovered_requests`, `transient_candidates`). It invokes the handler and moves the clock one Probe frequency on, even if the cycle raises.
  - `world.run_cycle(next_after=timedelta(...))` moves the clock on by that much instead, e.g. for an invocation by hand. The clock starts at the real current time, because the emulator rejects reservation end dates in the past. Within a cycle it advances in real time.
  - `world.run_overlapping_cycle(second_starts_after)` runs one cycle as two overlapping invocations.
  - `world.alerts()`, `world.reservations(region=None)`, `world.probe_attempts`, `world.ec2_calls` (operation, parameters and region), `world.dynamodb_calls` and `world.item_calls(name, since=...)` (the DynamoDB operations on one Request's item) and `world.stored_request(name)` show what happened.
- Releasing a reservation that won't read as cancelled takes about 3 s of real time (three checks). A scenario that scripts one costs that much more. Waiting for a reservation created `pending` costs up to the same.

A new scenario test configures Requests with `notify_request(...)`, scripts faults, runs cycles, and asserts on Alerts, reservations and AWS calls:

```python
def test_example(world: World) -> None:
    world.configure(requests=[notify_request("g4dn", "g4dn.xlarge", 1, "use1-az1")])
    world.faults.no_capacity("g4dn.xlarge", "use1-az1", cycles=range(0, 3))
    for _ in range(4):
        world.run_cycle()
    assert [a.kind for a in world.alerts()] == ["available"]
```

## Teardown tests

`tests/test_teardown.py` runs `alertx teardown` end to end on the emulator, with a fake `terraform` on `PATH` (`tests/fake_terraform.py`: its destroy deletes what `FAKE_DESTROY` names, `show` prints `FAKE_PLAN` and `state list` its addresses, both empty once a destroy applied). Teardown takes its clock and its AWS reader from click's context object: `obj=TeardownDeps(clock=..., reads=...)`, each one left None the real one. The `deployed` fixture injects a fake `Clock` (`deployed.clock`, which the `teardown()` helper passes). A poll moves the clock by the whole wait and takes no real time: on teardown's sessions, a table the emulator still holds in DELETING (3 s of real time, which no emulator setting changes) reads as gone, as once its delete is done (`deleting_done`). The hook is on every DescribeTable of teardown's sessions, not only its table-identity read: another reader of a table's status there sees ACTIVE or gone, never DELETING, unless the test is marked. The arrangement's own waits (a test's botocore waiters, the fake destroy) stay real, and `deleting_done`'s docstring lists them. A test about the emulator's own transitions is marked `real_waits`: it sees the DELETING hold, and each poll takes 0.1 s of real time. A test that needs other timing patches a method of `deployed.clock`, and says why in a comment. A test of the reader builds a `TeardownReads` with a read observer, which sees each AWS call its clients make (each page, each probe, each error) as it is made, once a call even if a botocore handler fails it or answers it, and can fail any of them. An observer implementing `ExportObserver` also sees the export digest read-back. A wait that never ends fails the test instead of hanging the run: the `Clock` after 5000 sleeps and polls, and `table_stays_deleting`, a table that reads DELETING for good, after 130 reads. The Bash wizard and its teardown, from v1, are gone.

## Terraform tests

The module's tests use mocked providers and need no AWS credentials. The commands are in [Run every check](#run-every-check).

## Design decisions (ADRs)

| ADR | Decision |
|---|---|
| [0001](docs/adr/0001-engine-owns-per-request-persistence.md) | The cycle engine persists each Request's state and sends its Alerts itself. |
| [0002](docs/adr/0002-request-worker-lifetime.md) | Requests run on threads, port calls are bounded, and the handler drains workers before returning. |
| [0003](docs/adr/0003-pending-work-index.md) | A sparse index finds the pending work of Requests that no longer run. |
| [0004](docs/adr/0004-hold-mode.md) | A Hold is pending work, and the engine ends it itself. |
| [0005](docs/adr/0005-unused-hold-reminders.md) | Unused-Hold reminders ride on the Hold check. |
| [0006](docs/adr/0006-partial-capacity.md) | A partial search is a sequence of Probes, and a partial Hold grows by absolute counts. |
| [0007](docs/adr/0007-growing-an-existing-reservation.md) | Growing an existing capacity reservation. Superseded by ADR 0011. |
| [0008](docs/adr/0008-candidates.md) | The unit of claim for a Request with multiple Candidates is the set of Candidates, and a hold list finishes at its first Hold. |
| [0009](docs/adr/0009-teardown.md) | v1's Bash teardown of a deployed stack. Superseded by 0014. |
| [0010](docs/adr/0010-request-search-schedules.md) | Limit new Probes to each Request's local search schedule. |
| [0011](docs/adr/0011-holds-reach-workloads-through-tags-and-groups.md) | Holds reach workloads through tags and Capacity Reservation groups, not by growing the user's reservation. |
| [0012](docs/adr/0012-a-hold-request-ends-at-its-first-hold.md) | A hold Request ends for good at its first Hold, however many Candidates it has. |
| [0013](docs/adr/0013-release-cancels-through-the-settings-lambda.md) | `alertx release` cancels a Hold at once, through the settings Lambda, under the Request's Lease, after an exact-`yes` confirmation. |
| [0014](docs/adr/0014-teardown-in-the-cli.md) | `alertx teardown` in the CLI, with the admin's login: pause and fence, an inventory merged by reservation, delete or Handover, everything worked out again on every run (a journal of defaults, never of progress), and no `terraform destroy` on any doubt. |
| [0015](docs/adr/0015-teardown-destructive-gate.md) | Every destructive call in teardown goes through one gate, which re-reads the evidence ADR 0014 requires just before the call and refuses on any difference. |
