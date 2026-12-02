# How AleRTX works

← [README](../README.md) · [Docs index](README.md)

This page shows what AleRTX decides, and in what order. Terms are defined in [GLOSSARY.md](../GLOSSARY.md) and in [Words used on this page](#words-used-on-this-page). The reasons behind each rule are in the design notes (ADRs) linked at the bottom of this page.

## Words used on this page

- **Create**: the EC2 call that makes a new reservation. Each Probe of a new reservation sends one.
- **Modify**: the EC2 call that changes an ODCR's instance count. AleRTX uses it only to grow its own partial Holds. It never changes a reservation that it did not create.
- **Release**: cancel a reservation that AleRTX created.
- **Lease**: a short lock that a Cycle takes on one Request or one of its Candidates. While the Cycle has the Lease, no other Cycle works on that Request or Candidate. To **Claim** is to take the Lease.
- **List**: a Request with its Candidates, in priority order. The diagrams and notes about multiple Candidates use this word.
- **Client token**: a unique ID saved with each Create. Sending the same Create again with the same token cannot make a second reservation. AleRTX also tags the reservation with it (`alertx:client-token`).
- **Settle**: read the state of a reservation and act on it. AleRTX keeps it as a Hold, or releases it.
- **Transient**: a Request whose work failed or ran out of time in this Cycle. The next Cycle tries again.
- **Probe frequency**: the time between Cycles (`probe_frequency_minutes`).
- **ADR**: a design note in the `docs/adr/` folder. It records a decision and why it was made.

## One Cycle, one Request

Each Cycle first reads the Requests document once. If the Cycle cannot use the document, it runs Recovery only. This happens when the document is missing, unreadable, malformed or of an unknown schema. The Cycle then sends no new Probe and retires no state ([configuration.md](configuration.md#when-the-document-cant-be-read)). Otherwise, it runs the steps below for every Request, and for each Candidate in turn. Work left from an earlier Cycle always comes first, even outside the search schedule.

```mermaid
flowchart TD
  B{"What's left from<br/>earlier Cycles?"}
  B -- "unfinished work" --> C["Finish the work left from an earlier Cycle<br/>(see Recovery). No new Probe this Cycle."]
  B -- "an active Hold" --> H{"Hold end time passed?"}
  C -. "it turned out to be a Hold" .-> H
  H -- yes --> H2["End it<br/>+ 'Hold ended' Alert"]
  H -- no --> H3["Unused: reminder Alert.<br/>Partial: may grow it"]
  B -- nothing --> D{"Deadline passed?"}
  D -- yes --> D1["'Deadline passed' Alert once.<br/>Stop probing"]
  D -- no --> S{"Search schedule open?"}
  S -- no --> X["No Probe this Cycle"]
  S -- yes --> CD{"In cooldown?"}
  CD -- yes --> X
  CD -- no --> Q{"Enough free quota?"}
  Q -- no --> QA["'Fix your quota' Alert<br/>(once per change)"]
  Q -- yes --> P["Probe AZ IDs in order.<br/>Partial: halve the count"]
  P --> F{"Capacity found?"}
  F -- "yes, Notify" --> N["Release at once + cooldown.<br/>'Available' Alert unless the last Probe<br/>also found capacity"]
  F -- "yes, Hold" --> HH["Keep it<br/>+ 'Hold' Alert"]
  F -- no --> G["Notify only: 'gone' Alert<br/>if the last Probe found capacity"]
```

Not shown (rare paths):

- **Another Cycle has the Lease of the Request.** This Cycle skips the Request.
- **An expired Notify Create.** A saved Notify Create can be past its 1-hour end date. Then AleRTX only looks it up, by its tag, until the 1-hour expiry grace of AWS after that end date has also passed. Until then, it blocks a new Probe. Only then does AleRTX drop it, so the Request can probe as normal from the next Cycle. The saved Create of a removed or skipped Request is only ever looked up. So is a saved Create whose region or AZ ID is no longer listed. ([Recovery](#recovery-of-interrupted-work))
- **EC2 rejects a replayed Create outright.** AleRTX drops the Create, and the Request probes as configured now from the next Cycle. ([Recovery](#recovery-of-interrupted-work))
- **A Probe with no clear answer.** This happens when EC2 refuses it for quota (a quota Alert), when AleRTX cannot verify its release yet, or when a call fails. AleRTX leaves the rest for the next Cycle. AleRTX cancels a reservation that is still provisioning after a few checks, as a miss.
- **Bookkeeping while not probing.** A closed or cooling-down Request still records a schedule change, and can send the "time zone unknown" Alert. ([Search schedules](#search-schedules))
- **An instance type that AleRTX cannot map to a quota.** The Probe goes ahead without the quota check.

Notes on the order, as the code runs it:

- The **deadline** check comes before the search schedule. A deadline that passes while the schedule is closed still sends its Alert.
- A **cooldown** follows each Notify success, 30 minutes by default. A Notify Request sends "available" on its first success and when capacity returns after a miss. A success right after a success only starts the cooldown. It sends "gone" when a later Probe finds none. A hold Request never sends "gone".
- AleRTX checks the **quota** before the Probe. A partial Request starts at the largest count that the quota fits. It gets the quota Alert only when not even one instance fits.
- Some Alerts of a Request may not be delivered yet. Until they are, the Request sends no new Probe. AleRTX still checks its Hold, and attempts to end it at the first eligible Cycle after its end time.

## Architecture

```mermaid
flowchart LR
  S["EventBridge Scheduler<br/>every N minutes"] --> L["Lambda (Python 3.13, arm64)<br/>runs one Cycle"]
  L -- "create, describe, cancel<br/>and grow its own ODCRs; read instances,<br/>reservations and vCPUs" --> E["EC2"]
  L -- "read quota limits" --> Q["Service Quotas"]
  L <-- "read the Requests document;<br/>one item per Candidate and per Request" --> D[("DynamoDB")]
  L -- "Alerts" --> T["SNS topic"]
  T --> M["Your email"]
  L -. "a failed Cycle" .-> A["CloudWatch alarm"]
  A --> T
```

- **EventBridge Scheduler** starts a Cycle every `probe_frequency_minutes`. Neither it nor Lambda retries a failed Cycle. The next Cycle starts soon enough.
- **Lambda** runs the Cycle. Its package has only the code of AleRTX. The runtime provides boto3.
- **Service Quotas** gives the quota limit. AleRTX calculates the free quota itself. It subtracts the vCPUs of your running On-Demand instances and owned reservations. It reads these from EC2.
- **DynamoDB** (on-demand) has two tables. The state table keeps one item per Candidate (`<name>~<id>/<instance_type>@<region>`). It also keeps one shared item for the Candidates of each Request. The items record the last outcome, cooldown, Hold and unfinished work. A sparse index lists only the items with unfinished work. The config table keeps the Requests document, which each Cycle reads once ([configuration.md](configuration.md#the-requests-document)).
- **SNS** emails every Alert to `alert_email`.
- **CloudWatch** keeps the logs (`/aws/lambda/alertx-cycle`) and raises the `alertx-cycle-errors` alarm.

## The full Cycle for one Request

This diagram is for contributors. It shows every step the engine takes for one Request.

```mermaid
flowchart TD
  A["Load the Request's saved state"] --> A1["Drop a Notify Create once its end date<br/>and AWS's 1 h expiry grace have passed<br/>(Request configured and valid, not removed or skipped;<br/>its region and AZ ID still listed).<br/>Until then it is only looked up.<br/>Dropped, it still blocks a new Probe<br/>until the next Cycle"]
  A1 --> B{"Leftover work? A saved Create,<br/>an unreleased reservation, a Hold,<br/>an unsent Alert"}
  B -- yes --> CL["Claim the Lease"]
  CL --> W{"Alerts still waiting<br/>to be sent?"}
  W -- no --> R["Settle a saved Create<br/>(see Recovery)"]
  R --> PR["Settle an unreleased reservation by its state<br/>(see Recovery)"]
  PR --> HC{"A Hold now?"}
  W -- yes --> HC
  HC -- yes --> HC1["Check the Hold: released, end, reminders, grow<br/>(see A Hold's life)"]
  HC -- no --> SV
  HC1 --> SV
  B -- no --> B1{"Deadline passed?"}
  B1 -- "yes, Alert already sent" --> Z["Nothing this Cycle"]
  B1 -- "yes, not yet alerted" --> DA["Claim, queue 'deadline passed'"]
  B1 -- no --> B2{"Schedule open<br/>and cooldown over?"}
  B2 -- no --> Z
  B2 -- yes --> QG{"Free quota fits?<br/>(partial: largest step that fits)"}
  QG -- no --> QA["Claim, queue 'fix your quota'<br/>if the block is new"]
  QG -- yes --> PO["Claim, then Probe: each AZ ID in turn,<br/>each attempt saved before its Create"]
  PO --> PO1{"Result?"}
  PO1 -- "found, Notify" --> PO2["Cancel and verify. Start the cooldown.<br/>Queue 'available' unless the last Probe also found capacity"]
  PO1 -- "found, Hold" --> PO3["Keep it as the Hold, queue 'Hold'"]
  PO1 -- "none, or still provisioning<br/>after a few checks (cancelled)" --> PO4["Notify: queue 'gone'<br/>if the last Probe found capacity"]
  PO1 -- "EC2 refused for quota" --> PQ["Queue 'fix your quota' if the block is new<br/>(same Lease, no second Claim)"]
  PO1 -- "unclear: release not verified,<br/>a call failed" --> PO5["Leftover work for the next Cycle"]
  DA --> SV
  QA --> SV
  PQ --> SV
  PO2 --> SV
  PO3 --> SV
  PO4 --> SV
  PO5 --> SV["Save the state, then send queued Alerts<br/>oldest first, each saved as sent"]
```

Not shown:

- **Each Claim can fail** when another Cycle has the Lease. The Request then does nothing this Cycle.
- **A replayed Create that EC2 rejects outright.** AleRTX drops it. The Request probes as configured now from the next Cycle.
- **Schedule and time-zone bookkeeping.** A Request that is not due still claims its Lease. It does this to record a change of its search window, or to queue the "time zone unknown" Alert.
- **Settling leftover work is a Cycle's only work for that Request.** A fresh Probe waits for the next Cycle. A deadline Alert that is due may wait for it too, for example after AleRTX gives up a lost Create (one "Create not found" Alert). In some cases, such as a closed search schedule, the deadline Alert comes in the same Cycle.

### Where a Request probes

- **Any AZ** (no `availability_zone_ids`): every AZ ID that offers the type, in numeric order.
- **One AZ ID**: probed directly, with no offering check.
- **Several AZ IDs**: the ones that offer the type, in your order. AleRTX skips and logs the AZ IDs that do not offer it.
- **Partial** (`partial = true`): after a miss, AleRTX asks the same AZ ID for half the count, rounded up (5, 3, 2, 1). The next AZ ID starts again at the full count. The first success ends the search. Its Alert says "k of N".
- After you remove an AZ ID, it gets no new Create or Modify. AleRTX still settles unfinished work there (see Recovery).

Alerts about one AZ give the AZ ID, and its name in your account when AleRTX can read it. AleRTX reads the names at most once per region per Cycle. If that fails, the Alert still carries the ID. Launch into a subnet in that AZ ID.

### Notify

AleRTX cancels the reservation of a successful Probe immediately. AleRTX verifies the release before it probes that Request again. The reservation also has a 1-hour end date, as a fallback. If a Cycle is interrupted, the reservation ends by itself within about two hours. AWS may take up to an hour past the end date.

## Requests with multiple Candidates

Every Request runs as one unit, with its own Lease, so two overlapping Cycles never probe two of its Candidates. A Request with one Candidate runs the same way. Requests run in parallel. The Candidates of a Request run one after another.

```mermaid
flowchart TD
  A["Claim the list's Lease"] -- "another Cycle has it" --> Z["Skip the list this Cycle"]
  A --> F{"Hold list already finished?"}
  F -- yes --> F1["Only finish the candidates' own work,<br/>the winner first. No candidate probes again"]
  F -- no --> U{"Unfinished work on any candidate,<br/>or on the one recorded in flight?"}
  U -- yes --> U1["Finish that work only. No candidate probes<br/>this Cycle. A Hold that results finishes the list"]
  U -- no --> N["Next candidate, in list order"]
  N --> D{"Due? (schedule open,<br/>not in cooldown, deadline not passed)"}
  D -- no --> N
  D -- yes --> P["Record it in flight, then probe it as a Request"]
  P --> R{"Result"}
  R -- "no capacity or quota-blocked,<br/>nothing left unresolved" --> N
  R -- "failed before writing anything" --> N
  R -- "Notify: found" --> S["Stop for this Cycle.<br/>The list never finishes"]
  R -- "Hold: found (full or partial)" --> W["Record the winner.<br/>The list is finished for good"]
  R -- "unclear: work left unresolved,<br/>failed after a write, or state unreadable" --> S2["Stop for this Cycle"]
  N -- "no candidates left" --> E["End of the list's Cycle"]
```

- **Candidates take the mode of the list**, whatever their own `mode` says.
- **A hold list finishes at its first Hold, for good.** No Candidate probes again, even after the Hold ends or after you edit the Request. Adding the Request again starts a new search. The winning Hold keeps its end, reminders and growth.
- **A notify list never finishes.** Each Candidate has its own cooldown and "gone" Alert. So the list skips a Candidate in cooldown.
- **Quota Alerts are grouped.** The list sends one "fix your quota" Alert per quota and need, not one per Candidate.
- **The Candidate in flight.** Before a Candidate probes, the list records it as in flight. If you then remove or move that Candidate, the list still reads it. Its own run, or Recovery, settles its work, and the list waits for that. If a Hold results, it still finishes the list.

Not shown:

- **Bookkeeping for Candidates skipped or not reached.** They still record a change of their search window. A closed one can still send its "deadline passed" or "time zone unknown" Alert.

## A Hold's life

```mermaid
stateDiagram-v2
  [*] --> Active: Probe found capacity
  Active --> Active: partial and allowed (list below) - grow toward the full count
  Active --> Unused: no instance uses it (the grace starts again)
  Unused --> Unused: reminder after the grace, then every repeat interval
  Unused --> Unused: partial and allowed - grow toward the full count
  Unused --> Active: an instance uses it
  Active --> Ending: end time passed
  Unused --> Ending: end time passed
  Ending --> Ending: cancel not verified - try again next Cycle
  Ending --> Ended: cancelled
  Active --> Ended: released outside AleRTX (cancelled, expired, or not found twice)
  Unused --> Ended: released outside AleRTX (cancelled, expired, or not found twice)
  Ended --> [*]: 'Hold ended' Alert
```

Each Cycle checks a Hold in this order: was it released outside AleRTX? Has its end time passed? Is it in use? May it grow?

- **AleRTX fixes the end before the Create**, in the Cycle of the first Probe. A `duration` counts from the start of that Cycle. A `deadline` ends at that time. `open` never ends. You cancel it. Editing the Request later does not change the saved end.
- **Workloads reach the Hold through its matching.** With `"open"` (the default), matching instances launched in its AZ use it. With `"targeted"`, only launches that name its ID or target one of its groups use it. The Hold tags of a Request let tag selectors find the Hold. Its Capacity Reservation groups let launches that target a group use the Hold. The Cycle joins each group after the Hold is active ([configuration.md](configuration.md#groups)).
- **AleRTX checks every Hold every Cycle.** It attempts to end the Hold at the first eligible Cycle after its end time. An eligible Cycle is one that claims the Lease of the Request and does not fail. It does this even when the Request is removed, skipped or outside its schedule. A search schedule never ends a Hold.
- **"Released" needs proof.** EC2 reads can lag. A reservation counts as released only in two cases. The first is a terminal state: cancelled, expired or failed. The second is when it is not found in two Cycles at least one Probe frequency apart.
- **Unused reminders.** A Hold is unused when no instance runs in it. The first reminder comes after `unused_hold_grace_minutes` (default 60), then every `unused_hold_repeat_hours` (default 6). They stop when an instance uses the Hold. If it becomes unused again, the grace starts again. Holds of removed and skipped Requests get reminders too.
- **Growing a partial Hold.** In later Cycles, used or unused, AleRTX asks EC2 to raise the count toward the full count. It halves the remainder on a miss, starting at the largest step that the quota fits. Each grow sends "Hold grown". It grows only when all of these are true:
  - the Request's search schedule is open;
  - the Request, as configured now, is still a partial hold Request for that instance type, region, AZ ID, platform, tenancy and placement group. If you change any of those terms, or disable `partial`, AleRTX stops growing that Hold;
  - free quota fits at least one more instance;
  - the Hold is below the full count, and below the Request's `instance_count` now if that is lower;
  - the Hold still carries this stack's `alertx:stack=<name>` tag. Without it, AleRTX sends no Modify, keeps the Hold, and logs a warning each Cycle;
  - no Alerts are waiting to be sent.

  AleRTX still checks the use of the Hold when growth is blocked. AleRTX never shrinks a Hold.
- **After the end**, the Request is finished. AleRTX no longer probes it, however many Candidates it has. Cancelling a Hold leaves its instances running. AleRTX is there to get capacity for a project once, not to get it again and again. Adding the Request again starts a new search.

## Recovery of interrupted work

A Cycle can be interrupted between a Create and its reply. AleRTX saves each Create (with a client token) before it sends it. So the next Cycle can learn what happened. It tags every reservation it creates with `alertx:client-token`.

```mermaid
flowchart TD
  A["Saved Create, reply never seen"] --> B{"Where is the Request now?"}
  B -- "configured and still lists that region<br/>and AZ ID" --> C{"Create past<br/>its end date?"}
  B -- "removed, skipped (invalid or uses a<br/>feature not active yet), or its<br/>region or AZ ID dropped" --> M["Never replay, even past its end date.<br/>Look it up by tag each Cycle"]
  C -- no --> D["Replay the same Create,<br/>same client token"]
  C -- yes --> L["Never replay (EC2 rejects a past end date).<br/>Look it up by tag each Cycle"]
  D --> E{"EC2 returns a reservation?"}
  E -- yes --> K["Settle it by its state<br/>(list below)"]
  E -- "no capacity" --> F{"Which Create?"}
  F -- "configured Notify,<br/>not saved as a search step" --> F1["Record a miss ('gone' if it was available).<br/>Replay each Cycle until its 1-hour end date"]
  F -- "Hold, or saved as<br/>a search step" --> G["Look it up by tag"]
  G -- found --> K
  G -- "empty twice,<br/>a Probe frequency apart" --> H["Drop it. The Request may<br/>probe again from a later Cycle"]
  L -- found --> K
  L -- "still empty 1 h<br/>after its end date" --> H2["Drop it"]
  M -- found --> K
  M -- "empty for long enough<br/>(list below)" --> N["Give up: queue one<br/>'Create not found' Alert naming the tag"]
```

The split after "no capacity" follows how AleRTX **saved** the Create. It saved it either as one step of a search (any AZ, several AZ IDs, or a partial step), or not. Editing the Request later does not change this.

**Settling a reservation it found**, by its state:

- **Active, from a hold Probe**: it becomes the Hold. If its end time has already passed, the Hold check ends it in the same Cycle.
- **Still provisioning**: AleRTX keeps it as an unreleased reservation and reads it again in the same Cycle. If it is still provisioning then, AleRTX cancels it as a miss.
- **Anything else** (the reservation of a Notify Probe, or one that did not become active): AleRTX cancels it and verifies the cancel. Then the outcome of the Probe applies.
- **Already ended** (`expired` or `cancelled`), found by a lookup-only search: AleRTX settles it as ended. It says nothing about capacity now. So the last observed outcome stays, and AleRTX sends no "gone" Alert. A reservation found `failed` is a miss, as for any Probe.

**Giving up a lookup-only Create** (removed or skipped Request, or dropped region or AZ ID) needs all of:

- at least 3 empty lookups,
- spanning at least 60 minutes,
- and, for a Notify Create, 1 hour past its end date.

Then AleRTX clears the saved Create of the Request. Teardown still finds a surviving reservation by its `alertx:stack` tag, but keeps no list of given-up tokens.

Not shown:

- **EC2 refuses the replay for quota.** AleRTX first looks up a hold Create or a search step by tag, and settles a match as usual. If it finds nothing, or for any other Create, a configured Request queues the quota Alert, once per change. AleRTX keeps any other Create and replays it next Cycle.
- **EC2 rejects the replay outright.** AleRTX drops the saved Create, and a configured Request probes as configured now from the next Cycle.

Rules:

- **A Request with a saved Create starts no new one.** There are two exceptions. The first is after an outright rejection. The second is after AleRTX drops an expired Notify Create, 1 hour past its end date. By then, AWS has expired any reservation that the Create made. This rule keeps a Hold from being made twice.
- **More than one match** for a token: AleRTX never adopts or cancels them. The Request reports an error with their IDs until you resolve it.
- **A failed lookup is not an answer.** AleRTX keeps the saved Create and tries it again next Cycle.
- **Removed and skipped Requests.** Each Cycle also finds Requests that are no longer configured but still have unfinished work. AleRTX finishes their work from the Request as it was saved.

  AleRTX treats a **removed** Request and a **skipped** one alike. A skipped Request is invalid, or uses a feature not active yet. For both, AleRTX looks up a lost Create by its client-token tag, and never sends it again. Neither ever gets a fresh Probe. AleRTX retires the state of a removed Request when nothing is left. A skipped Request keeps its state.
- **A closed search window** still allows a same-token replay and a release.

### Lost Modify replies

A partial Hold grows by Modify, not Create, so a lost reply is recovered differently.

- **Modify sends an absolute count**, so sending it again cannot go past the target. AleRTX saves the target count first.
- **A lost reply**: the read of the next Hold check settles it. If the count is at or above the target, the grow succeeded. Otherwise, AleRTX sends that same count again before any other count. It never sends a smaller one: a Hold never shrinks.
- **A Hold whose Request no longer grows it** (removed, edited, or outside its search window): AleRTX only reads it. If a grow succeeded, AleRTX adopts it from the read.

## Search schedules

A Request searches all the time by default. With `search_schedule`, it starts new Probes only in its slots, in its own time zone.

- AleRTX checks the local day and time at the start of each Cycle, so every Candidate sees the same moment. AleRTX handles daylight-saving changes.
- A slot that crosses midnight belongs to the day it starts. With `days = ["FRI"]` and `"22:00-06:00"`, a Cycle at 22:00 on Friday can probe through the night. The slot closes at 06:00 on Saturday.
- A closed window pauses new Creates, growth and Notify Probes. It never ends a Hold. Holds keep their end times and reminders. A replay, a deadline and an unfinished release still run.
- The schedule is the Request's, so all its Candidates are inside or outside the window together.
- Teardown runs at any time.
- If the Lambda runtime does not know the time zone, the Request stops searching. AleRTX logs it each Cycle and sends a `schedule_timezone_unresolved` Alert. Fix `search_schedule.timezone` in the Requests document.

## Timing and logs

- Requests run in parallel, each with its Candidates in turn, on at most 16 workers. Each Request gets up to 27 seconds of work, within its Lease and the time left in the Lambda.
- The Lambda's timeout is always shorter than the Lease. The numbers are in [safety.md](safety.md#one-cycle-at-a-time).
- Every Cycle that completes writes one `cycle` line to `/aws/lambda/alertx-cycle`. It lists each Probe's outcome and reservation ID, and:
  - `transient_requests`: Requests whose work failed or ran out of time this Cycle. A transient Request does not fail the Cycle or raise the alarm. Its state item records `last_error` and `transient_at`, and the next Cycle tries again.
  - `recovered_requests`: Requests no longer configured whose unfinished work this Cycle finished or advanced.
  - `transient_candidates`: lists whose own item AleRTX could not read or write. Each Candidate that the list did not finish is transient. It records the failure of the list as its `last_error`.
- A Cycle that fails as a whole logs its error and raises the alarm. The Requests it finished before the failure keep their outcomes.
- AleRTX publishes each Alert to SNS at least once. If AleRTX loses the reply of a Publish, a later Cycle publishes the Alert again if it is still pending. So you may get the same email twice. SNS does not promise order, so two Alerts may arrive in the opposite order.

Why it works this way: [ADR 0006](adr/0006-partial-capacity.md), [ADR 0011](adr/0011-holds-reach-workloads-through-tags-and-groups.md), [ADR 0012](adr/0012-a-hold-request-ends-at-its-first-hold.md), and [all ADRs](README.md#decisions-adrs).

Next: [Safety](safety.md)
