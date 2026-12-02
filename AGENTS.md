# AleRTX

Monitors AWS GPU capacity and notifies (e.g. by email) when it becomes available; optionally creates an EC2 On-Demand Capacity Reservation (ODCR) to hold it.

`CLAUDE.md` is a symlink to this file. Edit `AGENTS.md` only. Keep it short: one pointer line per thing, not a copy of the docs (`tests/test_agents_map.py` checks the paths and the line limit).

## Where things are

- How to build, test and lay out code: `CONTRIBUTING.md`.
- AWS Emulator: `tests/emulator.py`; its fixtures (`emulator`, `unstarted_emulator`, `faults`, `world`): `tests/conftest.py`.
- The stack world (tables, topic, Alerts, `run_cycle`): `tests/harness.py`.
- The fault layer for injected AWS errors: `src/alertx/aws_faults.py` (test-only, not in the Lambda package).
- The fake terraform for deploy and teardown: `tests/fake_terraform.py`.
- The shared validator cases: `tests/request_cases.json` (Requests) and `terraform/tests/settings_cases.json` (stack settings, shared with Terraform).
- The smoke folder `smoke/`: `smoke/run.sh` and `smoke/live.py` are live-only (real AWS, maintainers only); `smoke/tests/` is offline, against fakes in `smoke/tests/bin/`.
- Admin permissions: `docs/admin-permissions.md`, its test `tests/test_admin_permissions.py`, and the smoke policy renderer `smoke/policy.py`.
- Every PR check in one command: `scripts/check.sh`.
- Decisions: `docs/adr/`. Terms: `GLOSSARY.md` (see `docs/agents/domain.md`).
- Issues: `docs/agents/issue-tracker.md`.

## Agreed test seams

These seams are agreed. A headless run (an agent with no human watching) picks from them without stopping to confirm, and lists the ones it used in its PR:

- the CLI (click `CliRunner`) against the AWS Emulator;
- the engine through the stack world (`tests/harness.py`);
- the fault layer for injected AWS errors;
- the fake terraform for deploy and teardown;
- the shared validator case tables;
- the module-boundary tests (`tests/test_module_boundaries.py`);
- the offline smoke against its fakes (`smoke/tests/run.sh`);
- Terraform tests with mock providers (`terraform/tests/`, `deploy/default/tests/`, `deploy/sandbox/tests/`, `smoke/terraform/tests/`).

A new seam outside this list needs agreement first.

## Rules for headless runs

- Put temp files under `$TMPDIR`.
- Never call real AWS. The suite-wide guard in `tests/conftest.py` enforces it (`tests/test_no_real_aws.py`). The live smoke is for maintainers only.
- Make small commits.
- Builders open PRs and never merge. Reviewers change no code.
- Worker count (`-n`) comes from `addopts` in `pyproject.toml`, or from the command line. Never export it in `PYTEST_ADDOPTS`: nested pytest runs inherit it and multiply the workers.

## The check command

- `scripts/check.sh`: the full check, about 32 min.
- `scripts/check.sh --fast`: the fast tier, about 1 min. For pytest only: `uv run pytest -m "not emulator"`.
- After you fix a failing test, re-run its file (`uv run pytest tests/test_<area>.py`), not the whole suite.

## The permissions rule

A new AWS call in the CLI, or a new Terraform resource, updates `docs/admin-permissions.md` and `tests/test_admin_permissions.py` in the same PR.

## Agent skills

The planning skills (`to-spec`, `to-tickets`, `triage`, `wayfinder`) read this block and `docs/agents/*.md` as their configuration. Don't remove them as unused.

### Issue tracker

Issues and specs live in GitHub Issues on `moca/AleRTX`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
