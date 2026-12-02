# Docs index

← [README](../README.md)

This page lists every docs page, grouped by what you want to do. User pages come first. Design history comes last.

To read the user pages in order, start at [How AleRTX works](how-it-works.md). Then follow the "Next:" link at the bottom of each page. The path ends at [Teardown](teardown.md).

## Deploy and run it

- [How AleRTX works](how-it-works.md): what AleRTX decides in each Cycle, and in what order.
- [Deploy AleRTX](deploy.md): what you need, how to install the CLI, and what `alertx deploy` asks.
- [Operating AleRTX](operating.md): status, Alerts, logs, releasing a Hold, and fixes for common problems.
- [Examples](examples.md): one `alertx request add` command for each task, with when billing starts and stops.
- [Quota](quota.md): how to check your GPU vCPU quota and ask for an increase.

## Use the capacity

- [How workloads use Holds](consumers.md): how Karpenter, EKS, Auto Scaling groups and other services launch into a Hold.

## Costs and safety

- [What AleRTX costs](costs.md): the prices, the worst cases, and what keeps billing after teardown.
- [Safety](safety.md): what the stack creates, what its Lambda can do, and how it prevents double work.
- [The admin's AWS permissions](admin-permissions.md): the AWS permissions that your own login needs for each `alertx` command.

## Settings

- [Configuration](configuration.md): the stack settings and the Requests document, with each field and its limits.

## Remove it

- [Teardown](teardown.md): how `alertx teardown` removes the stack, and which reservations you can keep.

## Terms

- [Glossary](../GLOSSARY.md): the meaning of each term that the code and the docs use.

## Contribute

- [Contributing](../CONTRIBUTING.md): how to build, test and change AleRTX.
- [Live smoke test](maintainers/smoke-test.md): how maintainers run the test against real AWS.

## Design history

These pages record why AleRTX works the way it does. You do not need them to use AleRTX.

### Decisions (ADRs)

- [ADR 0001](adr/0001-engine-owns-per-request-persistence.md): the Cycle engine saves the state of each Request and sends its Alerts.
- [ADR 0002](adr/0002-request-worker-lifetime.md): Requests run on threads, and the handler waits for them before it returns.
- [ADR 0003](adr/0003-pending-work-index.md): an index finds the pending work of Requests that no longer run.
- [ADR 0004](adr/0004-hold-mode.md): a Hold is pending work, and the engine ends it.
- [ADR 0005](adr/0005-unused-hold-reminders.md): reminders about an unused Hold come from the Hold check.
- [ADR 0006](adr/0006-partial-capacity.md): a partial search is a sequence of Probes, and a partial Hold grows.
- [ADR 0007](adr/0007-growing-an-existing-reservation.md): growing an existing reservation. ADR 0011 replaces it.
- [ADR 0008](adr/0008-candidates.md): a Request with more than one Candidate, and why a hold Request stops at its first Hold.
- [ADR 0009](adr/0009-teardown.md): the v1 teardown. ADR 0014 replaces it.
- [ADR 0010](adr/0010-request-search-schedules.md): how an optional weekly schedule limits when a Request starts new Probes. Without one, a Request searches at all times.
- [ADR 0011](adr/0011-holds-reach-workloads-through-tags-and-groups.md): workloads reach a Hold through tags and Capacity Reservation groups.
- [ADR 0012](adr/0012-a-hold-request-ends-at-its-first-hold.md): a hold Request ends at its first Hold.
- [ADR 0013](adr/0013-release-cancels-through-the-settings-lambda.md): `alertx release` cancels a Hold through the settings Lambda.
- [ADR 0014](adr/0014-teardown-in-the-cli.md): `alertx teardown` runs in the CLI, with the login of the admin.
- [ADR 0015](adr/0015-teardown-destructive-gate.md): each destructive call in teardown goes through one gate.

### Research

- [AWS Emulator](research/aws-emulator.md): tests of the local AWS emulator as the test world for AleRTX.
- [Live smoke, 2026-11-23](research/live-smoke-2026-11-23.md): the results of the v1 live smoke test.
- [v1 leftovers](research/v1-leftovers-triage.md): the open v1 items, checked against the code after the v1 smoke test.
- [v2 architecture](research/v2-architecture-assessment.md): a summary of three reviews of the v1 design.
- [Consent to grow a reservation](research/v2-grow-consent.md): a summary of three reviews about growing a reservation that you own.
- [Interruptible reservations](research/v2-interruptible-reservations.md): how interruptible Capacity Reservations change the vCPU quota count.
- [Live smoke, 2026-11-29](research/v2-live-smoke-2026-11-29.md): the results of the v2 live smoke test.
- [Tags and groups](research/v2-r3-tags-and-groups.md): can tags and Capacity Reservation groups replace growing a reservation?
- [Capacity Reservation groups, live](research/v2-spike-cr-groups.md): live measurements of Capacity Reservation groups.

### Planning notes

- [v1 planning decisions](history/grilling-notes.md): the decisions that defined v1.
- [v2 planning decisions](history/v2-grilling-notes.md): the decisions that defined v2.
- [v2 CLI commands](history/v2-cli-commands.md): the first design of the v2 commands, with the v1 parity map.
