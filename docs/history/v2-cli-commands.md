# AleRTX v2 CLI: proposed commands (draft for grilling Q9a; "Watch" renamed "Capacity request" in Q11)

← [README](../../README.md) · [Docs index](../README.md)

Every command uses your current AWS login (Q5), talks to the stack's control Lambda or AWS APIs (no open ports), and refuses to run against an account other than the stack's (account check). After `alertx deploy`, commands find the stack on their own; `--stack <name>` picks another.

Requirement (owner): feature parity with v1. The parity map at the end says where v1's behaviour lives in v2. A number in it is a story of the v1 spec, which is not public; each one stands beside the behaviour it names.

## Running the stack

### `alertx deploy`
Install the stack, or change its settings.
- Checks that Terraform is installed before asking anything (story 1; the AWS CLI and jq are no longer needed).
- Asks for the stack name and home region, shows the account and identity, and asks you to confirm (stories 2–3).
- Then asks for alert email (story 4), Probe frequency (1–60 min, default 5), notify cooldown (default 30 min), unused-Hold reminder delay and repeat, extra tags (story 29).
- Advanced settings as flags (v1 tfvars knobs): `--reserved-concurrency`, `--log-retention-days`, `--iam-role-path`, `--permissions-boundary-arn`, `--state-bucket <existing bucket>`.
- First run: creates the state bucket (unless `--state-bucket`).
- Shows the settings and Terraform's plan, applies on `yes` (story 35), and remembers the stack for later commands.
- Re-run: your current values are the defaults; change one and re-apply (replaces story 36's hand edit; editing the tfvars in the state bucket by hand still works).
- Ends with a reminder to confirm the SNS email (story 5), then "run `alertx request add`".

### `alertx teardown`
Remove the stack completely (stories 59–62).
1. Confirms the account, then pauses the stack (schedule off, Lambda stopped). Declining the plan or quitting restores the schedule (as v1).
2. Saves your Requests to a YAML file, except Requests whose Hold you choose to keep (they're named in the summary).
3. Lists every reservation AleRTX created, from the stack's state and a tag scan of every enabled region, and asks for each: **delete** (cancel it), or **leave alive** (it becomes yours: AleRTX's tags are removed, your tags and group membership stay).
4. Shows the full plan; you type `apply`.
5. Carries out and verifies every action, runs `terraform destroy` only after every reservation is decided (story 62), and deletes the state bucket if AleRTX created it.
If it stops halfway, run it again to finish: every run works everything out again from AWS, with an earlier run's decisions as defaults (its journal, `<name>/teardown.json` in the state bucket), and each action reads AWS first. Anything in doubt stops it before `terraform destroy`, with the stack paused.
Flags (Q9b): `--delete-all`, `--keep cr-…` (repeatable), `--export-to`, `--export-lost` (finish a destroy that removed the config table without the export that is gone), `--force-unlock <nonce>` (a teardown that died), `--stack`, `--bucket` (a state bucket you chose, from a machine with no record of the stack), and `--yes` (no confirmation and no `apply` prompt). A reservation's decision is `--keep`, else an earlier run's, else `--delete-all`, else your answer; a reservation being released can only be deleted. With `--delete-all --yes` no question is asked, but kept reservations, an earlier run's leave alive and reservations without the stack's tag stay alive and bill, and `--export-lost` still asks for its phrase. Details: [docs/teardown.md](../teardown.md#teardown), ADR 0014.

## Capacity requests

### `alertx request add`
Start looking for capacity (stories 6–18, 22–28, 66–69).
- Asks, in order: name (with a default); instance type (any type; warns for non-G types and points P types to Capacity Blocks; refuses types reservations can't hold, e.g. Mac); count; region, then "Do you need a specific AZ?" (default any; otherwise pick AZ IDs, shown with their names in your account).
- Quota check right after the region (story 22): count × vCPUs against free quota (quota minus running instances minus active reservations of that family); on a shortfall prints the quota increase and files it only if you type `yes` (story 25).
- Shows the Request's total GPUs, GPU memory and vCPUs (story 13).
- Lists your matching active reservations and offers one as a reference (`--like cr-…`, story 26 as rewritten in Q14): copies its type, platform, AZ, tenancy, placement group and your tags. Matching stays at Request level. Your reservation is only read.
- Request-level `--tag k=v` (Hold tags, for Karpenter / EKS Auto Mode) and `--group <name|arn>` (Capacity Reservation groups each Hold joins; checked to exist in the Candidate's region with the right type). Warns when a targeted Hold has no group and no tags (nothing could use it except a launch naming its new ID). The CLI refuses `ml.` types because SageMaker doesn't use EC2 reservations.
- Otherwise: mode (notify default, or hold); for hold: how it ends (duration, deadline, open-ended) and matching (open default, or targeted); partial (default all-or-nothing).
- Search schedule: continuously (default) or days and time slots in a time zone; the previous Request's schedule is offered as the default (story 69).
- Candidates (Q10): after the Request-level answers (name, mode, Hold end, matching, schedule), asks the first Candidate (type, count, region, AZs, quota, GPU totals, reference reservation, partial), then "Add another Candidate?". Candidates are tried in the order added (stories 19–21).
- One combined warning if your hold Requests together could exceed free quota, a Request counting as its largest Candidate (story 24).
- Worst-case daily cost as a formula (story 28), a summary, then save on `yes`. The first Probe runs within one Probe interval.
- Ends with "Add another Request? [y/N]" (story 6).

Reference flags for add and edit use `N=` for the Candidate’s one-based position. Omitting `N=` selects the first Candidate.

| Flag | Document field | Meaning |
|---|---|---|
| `--tag key=value` | Request `tags` | Hold tag shared by all Candidates. Edit also accepts `--untag key` and `--clear-tags`. |
| `--like-tags '[N=]{json}'` | Candidate `tags` | Copied user tags for this Candidate’s Holds. |
| `--like [N=]ID` | Candidate `like` | Reservation ID to copy when saving the Candidate. |
| `--platform [N=]PLATFORM` | Candidate `platform` | EC2 instance platform. |
| `--tenancy [N=]TENANCY` | Candidate `tenancy` | EC2 instance tenancy. |
| `--placement-group-arn [N=]ARN` | Candidate `placement_group_arn` | Placement group for the reservation. |

### `alertx request edit <name>`
Change any field except the name (a new name is a new Request), and add, remove or reorder its Candidates. Shows before and after, re-runs the relevant checks, asks for a typed `yes` to save, and applies from the next Cycle. Without a TTY, edit requires `--yes` and otherwise exits without saving. A Hold the Request already has keeps its own terms.

### `alertx request rm <name>`
Stop looking. If the Request has a Hold, shows it with its end time and the `alertx release` command; the Hold keeps running until then. Unfinished work (a release, a lost reply) still completes.

### `alertx request ls`
One line per Request: name, mode, its Candidates in order (type × count, region/AZs), and what it's doing now (`now: searching`, `cooldown until …`, `holding cr-… until …`, `finished`, `quota-blocked`, `outside schedule`, `deadline passed`), from the same reads as `alertx status`, which also gives each Candidate's last Probe time and result.

## Holds

### `alertx release <name>`
End the Request's Hold now, so it stops billing (owner Q19, [ADR 0013](../adr/0013-release-cancels-through-the-settings-lambda.md)). The settings Lambda cancels the reservation AleRTX created, through the Cycle's own Hold end and under the Request's Lease, verifies it, and sends the "Hold ended" Alert once under the Lease (at least once, like every Alert: a Publish whose reply is lost can be sent again by the next Cycle). AWS removes a cancelled reservation from its groups at once.
- Finds the Hold of the current Request and of earlier, removed Requests of the name. When more than one matches, it lists them and asks for `--reservation cr-…`; it never picks one by name. `alertx release --reservation cr-…` releases that reservation if it's a Hold of this stack.
- Releases only the Hold you confirmed: if the name finds another Hold, or a second one, by the time you answer, it lists what it finds now, releases nothing and exits 2.
- Shows the Request, reservation ID, type × count (the count AWS reports now, or the saved one, labelled, if AWS can't be read), AZ, start, Hold end and whether instances use it, and warns: "Cancelling cr-… ends the reservation now. Instances running in it keep running as On-Demand and are billed at On-Demand rates."
- Asks "Are you really sure you want to release? Only 'yes' will be accepted:". Anything but exactly `yes`, the end of input or an interrupt prints "Release cancelled. Nothing changed." and exits 1.
- `--yes` skips the question, for scripts, as Terraform's `-auto-approve` does. **Warning:** the reservation is cancelled at once.
- Refuses a reservation without this stack's `alertx:stack` tag (exit 2); IAM denies it too.
- Once AWS reports the Hold ended, says how: "Hold ended (AWS reports it cancelled)", or "(AWS reports it expired)" if it expired first, "(AWS reports it failed)", or "(AWS no longer reports it)".
- "Nothing to release" when there is no Hold, as for a second release. "Release started; the next Cycle verifies it and emails you." when AWS doesn't report it cancelled yet, or the invocation runs out of time after the Cancel: the release ends its Lease, so the next Cycle finishes it.
- If the invocation runs out of time while looking up the Hold, before it claims the Lease: "Release not started: time ran out while looking up the Hold; nothing was cancelled. Try again." (exit 1).
- If the reply to its claim on the Request's Lease is lost, it says that whether it holds the Lease is unknown and that nothing was cancelled: run it again once the Lease has run out (a few minutes).
- If the Requests document can't be read, or its read fails, it says "Requests document unavailable" first, even when no Hold or several match, and shows whether the Hold's Request is current or removed as unknown.

## Information

### `alertx status`
One screen, through the settings Lambda:
- the stack: account, region, Probe frequency and the last Probe seen;
- each Request, grouped by its owner key (`<name>~<id>`): what it's doing now, and each Candidate's last Probe result and time (kept after a Hold ends; "time unknown" for a result saved before the time was; "last Probe at <t>: result unknown" for a time whose result wasn't kept). Earlier Requests of a name are marked, e.g. "earlier training (removed, Request id 1)". If the Requests document can't be read, or its read fails, it says "Requests document unavailable", keeps the Holds it finds, and shows each Request as current or removed: unknown;
- live Holds: reservation, type × count, AZ, in use, started, Hold end, and whether it is being released;
- pending work: Probe intents, Pending releases and Alerts not yet sent;
- free On-Demand vCPU quota of each family in use, per region.

`--json` prints the settings Lambda's answer as it is.

## Backup around teardown

### `alertx export [file]`
Write your Requests and their Candidates to a YAML file (default `alertx-requests-<stack>-<YYYY-MM-DD>.yaml` in the current directory, the date in UTC; an existing file only with `--force`). The file appears whole or not at all: it is written beside its target, synced, read back with restore's parser, and only then renamed into place; export prints its absolute path. A comment header names the stack, account, region, Requests version and export time; then `requests: [...]`, each Request as the document holds it, without its `id`. A Request the Cycle skips (invalid, or a name listed twice: the Cycle's own rules) goes in a separate `skipped:` list, as it is, with its reasons (at most 5, then `… and <k> more`); the header counts them, and export warns for each. Restore never loads `skipped:`: it warns per entry and restores only `requests:`. Numbers are exact: `1e400` or a 30-digit integer reads back as the same JSON number. A Request that would not read back the same refuses the export, naming it. So does a file over 5 MB, the most restore reads (`The export would be <n> MB; restore reads at most 5 MB`); a file already at the target is kept.

### `alertx restore <file>`
Load an export file into a stack with no Requests; refuses otherwise (remove them with `alertx request rm` first, or restore into a fresh stack). An export of no Requests onto a stack with none is `Nothing to restore`, exit 0. Every Request under `requests:` is validated before anything is written, and the file is refused naming each bad one (index and name), or a name listed twice. A key repeated in a mapping, and the YAML 1.1 forms that would re-type a value (the whole of `010`, `0o17`, `0x1F`, `1:30`, and `yes`/`no`/`on`/`off`/`y`/`n` in any case; `0backup` is a plain name), are refused naming the line: quote them, or write a decimal number, `true` or `false`. A null is bare `null`, as export writes it: `~`, `Null`, `NULL` or an empty value is refused. The file is read with PyYAML's safe loader, extended only to read numbers exactly: a `!!python/...` or unknown tag (on the file or its `requests:` too), a value its tag can't make (`!!bool maybe`), a key that isn't a string, an alias (`*name`), a date, binary or set, and a file over 5 MB are refused. Shows what it will add and asks first (`--yes` skips the prompts), warns per name if a Request removed earlier under that name still holds a reservation or has pending work, and asks again, then adds every Request in one write: all land or none does, each with a new `id`, and one change email names the op `restore` and says `Requests restored: N` (its SNS `request` attribute, which names a Request elsewhere, is left out). An `id` in the file is ignored, with a warning. If the outcome is unknown, it prints the `--op-id` and `--based-on` to resend it with; a resend needs both. First Probes within one Probe interval.

## v1 parity map (v1 spec stories)

- Same, now in the CLI (see the commands above): deploying and changing the stack settings; adding, editing, removing and listing Requests, with the quota check and increase, GPU totals, search schedules and the daily cost formula; teardown, with `terraform destroy` only after every reservation is decided. Candidate Lists become a Request's Candidates (Q10).
- Same, unchanged engine and infrastructure:
  - probing: one Probe frequency for the whole stack (Q9c; 1–60 minutes, default 5); Requests probed in parallel, each with its own timeout; a Candidate with no AZ ID probed in every AZ ID that offers its type; quota checked before each Probe;
  - partial Candidates: the search starts at the largest halving step that fits the free quota (5 requested and quota for 4 starts at 3), and halves the count after a definite capacity miss; later Cycles grow its Hold toward the full count; the local quota check sends the quota Alert only when not even one instance fits, and EC2 refusing an admitted Create for quota also sends one (ADR 0006);
  - Notify mode: a successful Probe released at once; an "available" Alert on the first success, and when capacity returns after a miss; a cooldown (default 30 minutes) with no Probe; after the cooldown, a repeat success for the same Candidate starts another cooldown without an Alert; one "gone" Alert when capacity goes; targeted matching for every Probe;
  - Hold mode: a successful Probe kept, with an Alert naming the reservation, AZ ID, count, matching and end time; no Probe while the Request has a Hold; the unused-Hold reminder (after 60 minutes, then every 6 hours); an Alert when a Hold ends; no limit on the number of Holds;
  - Candidate Lists: Candidates probed in order, stopping at the first success; a hold list finishes at its first Hold and nothing restarts it; a notify list never finishes, and each Candidate has its own cooldown and "gone" Alert;
  - tags: every reservation AleRTX creates carries `ManagedBy=AleRTX` and the user's extra tags;
  - plus the failed-Cycle alarm email and the `cycle` log line.
- Changed on purpose:
  - 1: only Terraform (and uv) are needed; no AWS CLI or jq.
  - The pre-deploy Probe: dropped (Q4). The first Cycle probes within one interval; its "available" or quota Alert replaces the test result.
  - 36, hand-edited tfvars: Requests change with `alertx request edit`; stack settings with `alertx deploy` (or editing the tfvars in the state bucket).
  - Teardown exports your Requests to a YAML file before it destroys the stack. This is new in v2: Requests moved out of the tfvars (Q3, Q3b).
  - Hold duration: AleRTX fixes a Hold's end before its Create, and a `duration` counts from the start of the first Probe's Cycle, not from the reservation's creation ([how-it-works.md](../how-it-works.md)).
- Changed on purpose (Q14, ADR 0011): AleRTX never modifies your reservations. So these v1 decisions are gone:
  - 26: the offer to grow an existing reservation instead of creating one;
  - 27: after you accepted that offer, skipping the partial, end-time and matching questions;
  - 47: shrinking a Notify grow straight back;
  - 51: ending a Hold on a grown reservation by shrinking it;
  - at teardown, the undo that shrank your grown reservation back, and deleting a reservation of yours after you typed its ID. Teardown now asks only about reservations that carry the stack's tag;
  - grow consent, and `grant` / `revoke`.

  Instead, a Candidate can copy a reference reservation; Holds carry your tags and join your groups. Workloads pinned to one reservation ID switch once to a group. For literally one reservation, the Hold Alert prints `aws ec2 move-capacity-reservation-instances` for you to run.
- The README's cost model and quota trap: carried over.
- Kept as a Terraform module: deploying from your own root configuration still works.
