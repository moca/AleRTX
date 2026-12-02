# AleRTX v1 leftovers: triage against main after v1's smoke test (2026-11-23)

← [README](../../README.md) · [Docs index](../README.md)

Sources: the v1 tickets' iteration logs and one open issue. Paths are relative to the repository root. Read only: no AWS, gh or git write commands were run.
Status: STILL OPEN / FIXED / OBSOLETE / UNSURE. "Accepted" means an ADR documents the limit on purpose, but the behaviour is still in the code.
Items that appear in more than one log are merged.

## Summary

| Leftover | Item | Status | Severity | Evidence |
|---|---|---|---|---|
| 1 | Skipped Watch replays a lost Create in Recovery (a removed or AZ-edited one only looks it up by tag) | STILL OPEN | billing-risk (latent) | `engine.py:497` `retire = watch is None and name not in skipped`; `engine.py:823` `lookup_only=retire or unlisted`; ADR 0003:20 "Only skipped Watches can replay a Create". Can't happen today: `config.py:21` `NOT_YET_ACTIVE = {}`, guarded by `tests/test_pending_work_recovery.py:22-26` |
| 2 | Wizard treats an ICE (no capacity) answer to its replayed Create as final; the engine keeps its intent | STILL OPEN | billing-risk (bounded) | `wizard/probe.sh:157-170`: the replay's ICE deletes the breadcrumb and reports "scarce". The engine keeps a notify intent until EndDate (ADR 0002:13) |
| 3 | No conditional count update: an owner edit between Describe and Modify races | STILL OPEN (accepted) | billing-risk (narrow) | ADR 0007:17; an EC2 API limit, with no code fix possible |
| 4 | One `won_candidate_list` per candidate can be overwritten, which allows a second Hold for a restored list | STILL OPEN (accepted) | billing-risk (narrow) | ADR 0008:27 ("no code covers it") |
| 5 | An edited Watch takes effect only when the retained notify intent retires (up to ~1 h), and a Candidate List waits on it | STILL OPEN (accepted, narrowed) | correctness | ADR 0002:13, ADR 0008:11. Since the AZ-choice change, AZ/region edits are lookup-only (`engine.py:819-824`, `1155-1160`). Type/count edits still wait |
| 6 | AZ-loop and halving progress isn't saved: a Cycle out of budget restarts at the first AZ | STILL OPEN | correctness (low) | `engine.py:2057-2058`, ADR 0006:23. Live smoke: ~112 Creates fit the budget vs a 27-Create worst case (`docs/research/live-smoke-2026-11-23.md:39`) |
| 7 | A hold Candidate List can skip one Cycle when the shared admission budget runs out | STILL OPEN (accepted) | correctness (low) | ADR 0008:28; delays probing only |
| 8 | A partial Hold's `modify_floor` never lapses: if a Modify never took, growth retries only that count | STILL OPEN (accepted) | correctness (low) | ADR 0006:15; `engine.py:1384-1404` |
| 9 | ADR 0004 accepted limits: Alerts delivered at least once (duplicate emails); a duration Hold can be one Probe interval short; a hand-copied `alertx:client-token` tag is out of scope | STILL OPEN (accepted) | correctness | ADR 0004:9, 12, 22; `engine.py:2422` |
| 10 | Quota math ignores interruptible reservations | STILL OPEN | correctness (impact unsure) | `git grep -i interruptible` finds nothing. `wizard/usage.jq:21` and `src/alertx/quota.py:115` filter on `ReservationType` only |
| 11 | Live coverage gaps: no interactive setup-wizard run without a pipe; the wizard's scarce (ICE) path is never hit live, because FIS targets the Lambda role | STILL OPEN | correctness (verification gap) | `smoke/run.sh:27-35` sources `probe.sh` with a here-string; `smoke/common.sh:132` pipes teardown through `tee`; the setup wizard is never run live |
| 12 | The user's own email delivery test | STILL OPEN | correctness (verification gap) | The smoke run used SQS only (`live-smoke-2026-11-23.md:3`); `wizard/alertx-wizard.sh:258` |
| 13 | `retire(watch_name, at)` no longer uses `at` | STILL OPEN | cleanup/naming | `store.py:304-329` (`at` unused); Protocol `engine.py:409` |
| 14 | Wizard Probe: dynamic scoping (pass region/type/az as arguments); split create and grow Probes | STILL OPEN | cleanup/naming | `probe.sh:5-9` reads the caller's `$region/$original/$count`; `41-57` uses globals; `90-230` is one function that branches on `$grow` |
| 15 | Generic input-loop refactor | STILL OPEN | cleanup/naming | Ad-hoc `while :` loops remain at `alertx-wizard.sh:58, 81, 97, 196` and `questions.sh:88, 97`, beside the `field`/`choice` helpers |
| 16 | Isolated apply directory | STILL OPEN | cleanup/naming | `alertx-wizard.sh:22, 222-257` still writes and applies in `deploy/default` |
| 17 | Duplicated "Quota not checked" exits; path-helper refactor | STILL OPEN | cleanup/naming | `account.sh:97-165` has 11 copies; `$session_dir/$list-$region.json` is built inline |
| 18 | No test fails when "No Running On-Demand vCPU quota covers" is blanked or the generic non-G warning is removed | STILL OPEN | cleanup/naming (test gap) | `account.sh:117`, `alertx-wizard.sh:104`. `wizard/tests/run.sh:105, 340` check only the P-family message |
| 19 | Quota key is a "region code" string | STILL OPEN | cleanup/naming | `account.sh:169` `quota_key="$region $code"` |
| 20 | Inf/Trn/F accelerators shown as "0 GPUs" | STILL OPEN | cleanup/naming (cosmetic) | `totals.jq:6, 11` read only `GpuInfo` |
| 21 | ADR wording left stale by fixed items | STILL OPEN | docs | ADR 0005:17 still says grown Holds "will have to" compare against the Addition "once grown-Hold usage lands" (done: `engine.py:1511-1515`). ADR 0002:13 says Recovery of a removed Watch "drops" the intent on a miss; it is lookup-only now (ADR 0003:20, the teardown-shrink fix) |
| 22 | Review nits never listed: naming/Primitive Obsession calls; 2 surviving mutations | UNSURE | cleanup/naming | The logs give no list. Example: tuple key `quota_blocked` in `engine.py:2122` |
| 23 | Teardown shrink then failed destroy then apply → engine re-grows an unverified grow intent | FIXED | — | the teardown-shrink fix; `engine.py:1679-1682` finishes `shrink_target` first; Holds at `engine.py:1271` |
| 24 | Real DynamoDB accepts `save_shrink`'s `#work = :seen` condition | FIXED | — | Accepted live: `live-smoke-2026-11-23.md:21` |
| 25 | Legacy breadcrumb (no `added_count`): the summary says restoring drops owner increases | FIXED | — | the teardown-shrink fix; `teardown.sh:240, 320-321` |
| 26 | `IdempotentParameterMismatch` is definitive only while Create is rebuilt from the saved intent (two TODOs); intent retired, ~2 h untracked | FIXED | — | `engine.py:2512-2513` builds the request only from the intent; `2333-2337`; ADR 0004:9. No TODO left (`git grep TODO` is empty). Residual: if EC2 ever returned it anyway, the intent drops without a tag lookup; teardown's ManagedBy scan is the backstop |
| 27 | Flaky emulator TLS errors | FIXED | — | the emulator TLS retry in the test harness |
| 28 | Recovery for removed/skipped Watches; edit to an inactive feature abandoned a pending release | FIXED | — | the removed-Watch recovery fix; `engine.py:538-559` |
| 29 | Timing test pins ADR 0002 startup allowance; 45/105/115 s timeouts | FIXED | — | `tests/test_terraform_module.py:28-47` |
| 30 | Duplicated effective-mode lookup | FIXED | — | the removed-Watch recovery fix; `terraform/main.tf:16, 33-35` |
| 31 | Non-capacity errors abort the whole Cycle | FIXED | — | the per-Watch isolation change; `engine.py:492-501` isolates each Watch |
| 32 | Lambda timeout below lease, reserved concurrency 1, fault layer out of zip | FIXED | — | `terraform/main.tf:55-65`, `variables.tf:308-311`, `package.tf:1-9` |
| 33 | In-Cycle retry of `RequestLimitExceeded` | FIXED | — | `aws.py:52` (Retryable); `engine.py:621-633`; ADR 0002:9 |
| 34 | Per-halving-step quota reserve/drop; the "drop unless uncertain send" rule in one place | FIXED | — | `engine.py:2030-2041`; `_sent` at `engine.py:2478-2508` |
| 35 | `RegionalQuota.record` must charge a grow as a delta | FIXED | — | `engine.py:1727, 1774`; `quota.py:116-117` |
| 36 | One quota Alert per list, not per candidate | FIXED | — | `engine.py:2127-2129`; ADR 0008:15 |
| 37 | Per-Watch leases don't arbitrate between list members | FIXED | — | List item and lease, ADR 0008:9 |
| 38 | Reminders count from `created_at`, cover removed Watches; a stuck Publish never blocks a cancel | FIXED | — | `engine.py:150-163, 848-859`; ADR 0005:7, 11 |
| 39 | `_settled` for new reservation paths; grow saves original and increment before Modify, never Cancel | FIXED | — | `engine.py:2173` (partial steps), `1730-1736`; ADR 0007 |
| 40 | Load-sensitive timing tests (`test_hung_adapter…`) | FIXED | — | the isolation-stall timing fix |
| 41 | Partial Hold: report the held count, keep the unused interval across growth | FIXED | — | ADR 0006:17 |
| 42 | Grown Holds: usage vs the Addition, shrink (not cancel) guidance | FIXED | — | `engine.py:1511-1515`; `notifier.py:163-169` (see leftover 21 for stale ADR text) |
| 43 | Keep a winning grown Hold in list recovery | FIXED | — | ADR 0008:13; `tests/test_candidate_lists.py:372` |
| 44 | Teardown finds AleRTX reservations by client-token, ManagedBy and grown-by in every enabled region; treats `modify_floor` as possibly applied; ignores queued reminder snapshots (describes live) | FIXED | — | the teardown reservation-decision change; `teardown.sh:93-129, 186-189, 315`; `teardown-state.jq` |
| 45 | Teardown: list items are coordination history; include removed Watches; merge with tags; dedupe by region+ID | FIXED | — | `teardown-state.jq:1` (`watch#` only); `teardown.sh:113-141`; ADR 0009 |
| 46 | Teardown: a pre-deploy Probe left over is a leaked Probe (cancel only); read the breadcrumb, offer shrink-back; grown ODCRs restored by shrink | FIXED | — | `teardown.sh:128, 130-138, 205, 220-235` |
| 47 | Compose teardown with `probe_exit`'s EXIT trap / single trap helper (a teardown TODO) | FIXED | — | `probe.sh:62-64` calls `restore_quiesce` via `declare -F`; the TODO is gone. No generic helper was built (the need is met) |
| 48 | First real `create-capacity-reservation --cli-input-json` | FIXED | — | `live-smoke-2026-11-23.md:9` |
| 49 | Quota checks, ODCR offer and pre-deploy Probe, teardown; test that `yes` writes the tfvars | FIXED | — | the wizard account checks, the ODCR-offer change and the teardown reservation-decision change; `wizard/tests/run.sh:40, 361` |
| 50 | Deployments of v1 builds from before pending-work recovery, Hold mode and partial capacity must be redeployed, not upgraded | OBSOLETE | — | v1 is the first release, so there is nothing to upgrade (ADR 0003:15, 0004:29, 0006:22) |

## STILL OPEN items by severity

### Billing risk

- **Leftover 1: Skipped Watch replays a lost Create.** Suppose a Watch's Create reply was lost and the Watch is then skipped as "not yet active". Recovery sends the same Create again. If the first send never landed and capacity is free now, that replay makes a new reservation for a Watch the user turned off; for a hold Watch, it keeps billing as a Hold. Removed Watches and AZ-edited Watches already avoid this: they only look the reservation up by its client-token tag. No Watch can be skipped in v1, because `NOT_YET_ACTIVE` is empty and a test fails if anyone adds an entry. So this must be fixed before the first not-yet-active feature ships.
- **Leftover 2: Wizard Probe trusts an ICE replay.** When the pre-deploy Probe's first Create gets no clear answer, the wizard sends it again. A "no capacity" answer to that second send makes the wizard delete its breadcrumb and report "scarce". The engine doesn't trust the same answer and keeps watching for a late reservation. If the first send did land, a targeted reservation bills unnoticed until its one-hour EndDate (plus AWS's expiry grace). Teardown's `alertx:probe=pre-deploy` tag scan can still find it. The owner question from the wizard Probe ticket was never settled.
- **Leftover 3: Owner edits race AleRTX's Modify (accepted, ADR 0007).** EC2 can't update a count conditionally. If the owner changes the count in the moment between AleRTX's Describe and its Modify, AleRTX can undo an owner shrink, so the owner pays for capacity they removed, or drop an owner increase. The window is narrow, and the limit comes from the AWS API.
- **Leftover 4: A Candidate List's win can be overwritten (accepted, ADR 0008).** A candidate records only one `won_candidate_list`. It takes a failed list write, then the list's removal, a new win in another list, and the list's restoration. After that, nothing records the first list's win, and a second Hold can be made. ADR 0008 suggests the fix: keep each unacknowledged win until its own list records it.

### Correctness

- **Leftover 5: Edits wait for a retained intent (accepted).** After a no-capacity replay, a pinned notify Watch keeps replaying its saved Probe for up to an hour. Edits to its type or count only apply after that, and its Candidate List is held up too. AZ and region edits already switch to lookup-only.
- **Leftover 6: The AZ search isn't resumable.** A Cycle that runs out of budget partway through the AZ list or the halving steps starts again from the first AZ. In regions with many AZs, later AZs could starve. The live latencies show today's worst case fits the budget about four times over, so this is low priority.
- **Leftover 7: A hold list can skip a Cycle (accepted).** When earlier calls use up the shared admission budget, a hold list's probe slips one Cycle. Hold upkeep is not affected.
- **Leftover 8: The partial-Hold floor never lapses (accepted).** If a Modify truly never took, the Hold only ever retries that same count. It never shrinks, and ending and reminders still work.
- **Leftover 9: ADR 0004 limits (accepted).** Alerts are delivered at least once, so duplicate emails are possible. A duration Hold found by a replay can end up to one Probe interval early. A user who copies the `alertx:client-token` tag by hand onto a similar reservation can make AleRTX adopt, and later cancel, that reservation.
- **Leftover 10: Interruptible reservations.** Neither the wizard nor the engine handles interruptible ODCRs in the vCPU quota math. I did not check whether AWS counts them against the quota, so the size of the error is unknown.
- **Leftover 11: Live wizard coverage gaps.** The smoke test ran the pre-deploy Probe by sourcing `probe.sh` with scripted input, and ran teardown through a pipe. A real interactive setup-wizard session was never run live, and neither was the wizard's scarce path (FIS can't inject ICE for the user's credentials).
- **Leftover 12: Email delivery is untested.** Live Alerts were checked through SQS only. The user's own email delivery (the SNS subscription confirmation and actually receiving the mail) was deferred.

### Cleanup and naming

- **Leftover 13:** `StateStore.retire` still takes an `at` argument that it ignores.
- **Leftover 14:** The wizard's Probe code passes state through dynamic scoping and globals, and one function handles both create and grow Probes. It needs arguments and a split.
- **Leftover 15:** Some wizard prompts still use their own ad-hoc retry loops instead of a shared input-loop helper.
- **Leftover 16:** The wizard writes and applies in the shared `deploy/default` directory rather than an isolated apply directory.
- **Leftover 17:** `quota_check` repeats the "Quota not checked" exit 11 times and builds session file paths inline, where a path helper would do.
- **Leftover 18:** No test fails when the "No Running On-Demand vCPU quota covers" message is blanked or the generic non-G warning is removed.
- **Leftover 19:** The quota key is a "region code" string rather than a structured key.
- **Leftover 20:** Inferentia, Trainium and FPGA types show "0 GPUs" in the wizard totals (cosmetic; the wizard already warns that these types are not G-family).
- **Leftover 22 (UNSURE):** The logs left review nits unlisted: naming and Primitive Obsession calls, and two surviving mutations. They need a fresh look if they matter.

### Docs

- **Leftover 21: Stale ADR text.** ADR 0005 still describes the grown-Hold usage comparison as future work, though it is done. ADR 0002 still says Recovery of a removed Watch drops its intent on a miss, though since the teardown-shrink fix that intent is lookup-only (as ADR 0003 now says).
