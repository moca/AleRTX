# AleRTX

← [README](README.md) · [Docs index](docs/README.md)

AleRTX searches for EC2 capacity, mainly G-family GPUs, and tells you when AWS has it. It is a template: each person deploys their own copy.

## Terms you need

In alphabetical order. Each term has the same name in the CLI, the Alerts and these docs.

**AZ ID**:
The ID of an Availability Zone, such as `use1-az4`. It means the same zone in every AWS account. An AZ name, such as `us-east-1a`, can be a different zone in another account. So AleRTX accepts AZ IDs only.
_Avoid_: zone name, AZ (alone, when the ID is meant)

**Candidate**:
One way to meet the need of a Request. It has an EC2 instance type, an instance count and a region. It can list AZ IDs, in order. If it lists none, AleRTX tries every AZ ID that offers the type. A partial Candidate accepts fewer instances than its count. A Candidate can copy the attributes and user tags of a reservation that you own (`like`). AleRTX never changes that reservation. The position of a Candidate in its Request sets its Probe priority.
_Avoid_: Option, alternative, member

**Capacity request** (short: **Request**):
One need for capacity, for example "training". It has a mode (Notify or Hold), a Hold end in Hold mode, a search schedule and one or more Candidates, in priority order. AleRTX uses the first Candidate that finds capacity. In Hold mode, the first Hold (full or partial) finishes the Request. AleRTX never makes a second Hold for it. To hold again, you remove the Request and add it again.
_Avoid_: Target, subscription, waitlist entry, Candidate List, Spot request (an AWS term). Use "request" for nothing else. For example, say "quota increase", not "quota increase request".

**Capacity reservation** (On-Demand Capacity Reservation, ODCR):
An EC2 reservation of instances of one type, in one Availability Zone. AWS bills it at the On-Demand rate while it exists, even if no instance uses it. AleRTX creates one to learn if capacity exists (a Probe) and to keep it (a Hold).
_Avoid_: booking, Capacity Block (another AWS product)

**Cycle**:
One scheduled run of AleRTX. Each Cycle reads every Request, and probes the Requests that can search now. A Cycle runs at the Probe frequency: every 5 minutes by default. The function that runs it is the Cycle Lambda.
_Avoid_: Run, tick, poll

**Find**:
A Probe that finds capacity, and so creates a reservation. AWS bills each find for at least 60 seconds. In Notify mode, AleRTX cancels the reservation immediately. In Hold mode, the reservation becomes the Hold.

**Hold**:
A reservation that AleRTX keeps for you, for a Request in Hold mode. It is always a reservation that AleRTX created. AleRTX never changes a reservation that it did not create.
_Avoid_: Reservation (ambiguous with Capacity Blocks), DCR

**Hold end**:
When a Hold ends. AleRTX sets it before it creates the Hold: a duration from the find, a deadline, or never (open-ended). After the Hold end, the next Cycle tries to cancel the reservation. A Hold with a duration or a deadline also has an AWS end date. If AleRTX cannot cancel the Hold, AWS ends it at most about one hour after the Hold end. An open-ended Hold has no AWS end date, so AWS bills it until a cancel succeeds.
_Avoid_: Expiry (that is AWS ending it), TTL

**Matching** (instance matching criteria):
How launches use a Hold. You set it for each hold Request.

- **Open** (the default): a launch uses the Hold if it has the same instance type, platform, AZ and tenancy. Its reservation preference must be `open`, and it must not target another reservation. If the Hold is in a cluster placement group, the launch must be in that group too. The workload needs no change.
- **Targeted**: only a launch that targets the reservation ID or its Capacity Reservation group uses the Hold. Other launches cannot use it by mistake. Any launch that targets the ID or the group can use it, so give each workload its own group.

Notify Probes always create targeted reservations.
_Avoid_: mode (that is Notify or Hold)

**Probe**:
One try to create a capacity reservation for a Candidate. AleRTX uses it to learn if capacity exists now. A Probe that finds no capacity costs nothing.
_Avoid_: Check, poll, test

**Stack**:
The AWS resources that `alertx deploy` creates in your account with Terraform. They include two Lambdas, their schedule, two tables, the alert topic, an alarm and IAM roles. The regional resources are in one region, the home region. IAM roles are global. Each stack has a name (default `alertx`), and `alertx teardown` removes it.
_Avoid_: deployment, installation

**State bucket**:
The S3 bucket for the Terraform state of a stack. It also holds the stack record, `<name>/stack.json`. By default, `alertx deploy` creates it as `<name>-tfstate-<account>`, with the stack name in lower case, before the first plan. You can give a bucket of your own with `--state-bucket`. Teardown deletes the bucket only if AleRTX created it and nothing else is in it.

## Internal terms

These terms are for people who work on AleRTX's code and design. Their wording is not yet in plain English.

**Request id**
The document version at which the settings Lambda added a Request: the identifier of its Generation. The `id` field stays with that search through edits. Removing and adding the same name gives it a new Request id.

**Generation**
One Request id's run of a name, the thing its Request id identifies: removing a Request and adding the same name again starts a new Generation, while an earlier one may still hold or have pending work. Its state is kept under its **owner key**, `<name>~<id>` (just `<name>` for a manual entry without an id). In what users read, say "earlier Request": `alertx status` shows one as "earlier `<name>` (removed, Request id 1)", and `alertx release` never picks between them by name.
_Avoid_: version, incarnation; "generation" in user-facing text

**Requests document**:
The stack's one versioned list of Requests, in its config table, with an append-only history. Each Cycle reads it once; a Cycle that can't use it fails closed: Recovery only, no Probe, nothing retired.
_Avoid_: config file, tfvars

**Export file**:
A YAML file of a stack's Requests, without their Request ids, written by `alertx export` (and by teardown before it destroys the stack). `alertx restore` adds them as new Requests to a stack with no Requests. A backup around teardown, not a way to edit Requests.
_Avoid_: config file, Request file, backup (alone), snapshot

**Search schedule**:
The days and Slots when a Request can start a new Probe, in the Request's configured time zone. A Request without a search schedule searches continuously.

**Slot**:
A local time interval in a Search schedule, from its start time up to its end time. A Slot that crosses midnight belongs to the day it starts.

**Cooldown**:
The time after a successful Notify Probe during which that Candidate is not probed again.
_Avoid_: Quiet period, snooze, backoff

**Lease**:
A Cycle's short, exclusive claim on one Request, so that no other Cycle probes it or sends its Alerts at the same time.
_Avoid_: Lock, mutex

**Pending release**:
A Probe's capacity reservation that AleRTX has not yet seen released. It must be released before that Request is probed again.
_Avoid_: Orphan, leftover reservation

**Pending work**:
What a Request's state still owes AWS or the user: a Probe intent to replay, a Pending release, an active Hold to check and end on time, or an Alert not yet sent. A Cycle finishes it even after the Request is removed or skipped, using the Request as it was saved. That is **Recovery**. It never sends a fresh Probe and never replays a Create, for a removed or a skipped Request alike: a lost Create is only looked up by its client-token tag.
_Avoid_: Orphan, cleanup

**Alert**:
An email sent when a Request changes state: capacity became available, or capacity is gone again; a Hold was made, sits unused, or has ended; a deadline passed with no Hold, a quota blocked the Probe, or an interrupted Create was never found after its Request was removed or stopped listing its AZ ID or region. A quota Alert gives the increase command when the family is known.
_Avoid_: Notification, ping

**Notify mode**:
The default mode of a Request: a successful Probe is released immediately and only an Alert is sent.

**Hold mode**:
An opt-in mode of a Request: a successful Probe is kept as a Hold.
_Avoid_: Hog, grab, reserve mode

**Release** (of a Hold):
The admin ending a Hold now with `alertx release`, before its Hold end: the settings Lambda cancels it through the Cycle's own Hold end, under the Request's Lease, and its Hold ended Alert says so. A Hold released but not yet seen cancelled stays released until a Cycle sees it cancelled.
_Avoid_: Pending release (that is a Probe's reservation), cancel (the EC2 call)

**Handover**:
What teardown's "leave alive" does to a reservation: AleRTX removes its own tags (every `alertx:*` tag, and `ManagedBy=AleRTX`) and keeps the user's tags and group memberships. The reservation is then the user's: no stack manages it, and it bills until the user cancels it. The Request that held it is left out of teardown's Export file, and teardown says: "Its reservation cr-… is now yours. Re-add the Request with `alertx request add` after you cancel cr-… yourself (`aws ec2 cancel-capacity-reservation …`)." Not "release": after the teardown no stack is left to release it.
_Avoid_: orphan, release (that cancels). The flag is `--keep cr-…`; say "leave alive" in prose.

**CLI**:
The `alertx` command the cloud administrator uses to deploy the stack, manage Requests and tear it down.
_Avoid_: helper script, installer

**Settings Lambda**:
The stack's Lambda that the CLI invokes, with the administrator's login, to read and write the Requests document. It is the document's one writer: it validates each change, writes it conditionally on the version it read, and emails the change.
_Avoid_: Control Lambda, API

**Any-AZ Candidate**

A Candidate with no AZ IDs. It tries the AZ IDs offering its instance type in numeric order until a Probe succeeds or an uncertain Create needs replay. A Candidate that lists two or more AZ IDs searches the same way, over only those that offer the type, in its listed order; one that lists one AZ ID is pinned to it.

**Quota-blocked**

A Candidate whose regional quota has too few free vCPUs for its Probe, or whose Create EC2 refused because of a limit. A change to the blocking quota or required vCPUs earns a new Alert.

**Partial Candidate**

A Candidate for which fewer instances than its count will do. A Probe that finds no capacity is followed, in the same Cycle and AZ ID, by one for half the count, rounding up, down to one; a Hold of fewer grows toward the full count in later Cycles.
_Avoid_: Best-effort Request, partial Request

**Grow**

Raising the instance count of a partial Hold with `modify-capacity-reservation`, toward its Candidate's full count, while that Candidate as configured is still partial in a hold Request for that Hold's instance type, region and an AZ ID it lists (or any AZ ID). Only AleRTX's own Holds are grown.

**Reference reservation** (`like`)

A reservation the user owns that a Candidate names so AleRTX copies its type, platform, AZ, tenancy, placement group and the user's tags. Matching stays at Request level. Read only.

**Hold tags**

The user's tags a hold Request puts on each of its Holds at Create (never on Notify Probes), so tag selectors such as Karpenter's find them. Unlike the stack's `extra_tags`, which every reservation carries, they are safe to select on.

**Capacity Reservation group** (group)

An AWS resource group of type `AWS::EC2::CapacityReservationPool` that launches can target instead of one reservation ID. A Request can name groups; AleRTX adds each Hold after it becomes active and just cancels it at Hold end; AWS removes a cancelled reservation from its groups at once (measured in the [Capacity Reservation groups spike](docs/research/v2-spike-cr-groups.md)). AleRTX never creates or deletes the user's group.
