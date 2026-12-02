# Configuration

← [README](../README.md) · [Docs index](README.md)

AleRTX has two kinds of configuration:

- **Stack settings**: the home region, the alert email, the Probe frequency and the other [settings](#settings). To change one, run `alertx deploy` again: your current values are the defaults. [`terraform/variables.tf`](../terraform/variables.tf) is their contract and checks them at plan time. If you use the module directly, they are in your Terraform root, such as `deploy/default/terraform.tfvars`. Then you change them with `terraform apply` ([Manual setup](#manual-setup), [Using the module directly](#using-the-module-directly)).
- **Requests**, in the stack's config table: one versioned [Requests document](#the-requests-document) that every Cycle reads. The `alertx` CLI manages it through the stack's settings Lambda: `alertx request add`, `ls`, `edit`, and `rm`. Changing a Request needs no `terraform apply`: the next Cycle reads the new document.

## Manual setup

1. **Write `deploy/default/terraform.tfvars`.** Start from [`deploy/default/terraform.tfvars.example`](../deploy/default/terraform.tfvars.example).
2. **Deploy:**
   ```sh
   cd deploy/default
   terraform init
   terraform apply
   ```
3. **Confirm the subscription** that AWS emails to `alert_email`. Open the link in the email from AWS Notifications. Then click **Confirm subscription** on the page. The page then says "Subscription confirmed!". If you only open the link, the subscription stays pending. SNS delivers no Alerts until you click ([SNS: confirm an email subscription](https://docs.aws.amazon.com/sns/latest/dg/sns-email-notifications.html)).
4. **Add Requests** with `alertx request add` ([below](#adding-a-request)). Until the stack has a Requests document, each Cycle only logs `config_missing` and probes nothing.

You need Terraform 1.10 or later and AWS provider 6.37 or later. Your credentials must be allowed to create the resources listed in [safety.md](safety.md#what-the-stack-creates), including IAM roles ([admin-permissions.md](admin-permissions.md)).

## Team use: remote state

`alertx deploy` configures a versioned S3 backend for managed buckets and saves settings beside the state. For a direct deployment with no backend configuration, Terraform keeps its state in `deploy/default/terraform.tfstate`, on the machine you deployed from. Teardown and later edits need it. For a team, keep it in an S3 bucket instead. Add a file such as `deploy/default/backend.tf` before the first `terraform init`:

```hcl
terraform {
  backend "s3" {
    bucket       = "my-team-terraform-state"
    key          = "alertx/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true # needs Terraform 1.10 or later
  }
}
```

If you already deployed, run `terraform init -migrate-state` to move the existing state there. Everyone who runs teardown or `terraform apply` then needs read and write access to that bucket.

## Adding a Request

Run `alertx request add` in a terminal to answer the questions. `alertx request edit NAME` offers the current values as defaults. For a one-line add, supply the fields and `--yes` to accept defaults for optional fields. Without a terminal, supply at least `--name` and `--candidate`.

After you enter a region, AleRTX reads the instance facts, AZ names and family quota through the settings Lambda. If the Candidate needs more free vCPUs, the CLI shows the quota increase. Typing `yes` at that specific question files it using your own AWS login, which requires `servicequotas:RequestServiceQuotaIncrease`. `--yes` only confirms the Request.

Examples:

```sh
alertx request add --name training --mode notify --candidate g4dn.xlarge:1:us-east-1
alertx request add --name training --mode hold --ends 8h \
  --candidate g6e.12xlarge:1:us-east-2 --candidate g5.12xlarge:1:us-east-2:use2-az1,use2-az2
```

| Flag | Request field |
|---|---|
| `--name` | `name` |
| `--mode notify\|hold` | `mode` (default `notify`) |
| `--ends open\|8h\|90m\|2d\|<RFC 3339 deadline>` | `hold_end` (hold only; default open). A duration is at least 1 minute; a deadline has `Z` or an offset. |
| `--matching open\|targeted` | `instance_match_criteria` (hold only; default open) |
| `--partial` | `partial: true` on every Candidate (default all or nothing) |
| `--tag key=value` | One of `tags` (hold only); repeat it. `edit` also takes `--untag key` and `--clear-tags`, applied first. |
| `--group NAME\|ARN` | One of `groups` (hold only); repeat it. `edit` also takes `--ungroup NAME\|ARN` and `--clear-groups`, applied first. See [Capacity Reservation groups](#groups). |
| `--like-tags '[N=]{json}'` | Candidate `tags`. Copied user tags for this Candidate’s Holds. |
| `--like [N=]ID` | Candidate `like`. Reservation ID to copy when saving the Candidate. |
| `--platform [N=]PLATFORM` | Candidate `platform`. EC2 instance platform. |
| `--tenancy [N=]TENANCY` | Candidate `tenancy`. EC2 instance tenancy. |
| `--placement-group-arn [N=]ARN` | Candidate `placement_group_arn`. Placement group for the reservation. |
| `--schedule 'MON-FRI 09:00-12:00,14:00-18:00 Europe/Madrid'` | `search_schedule`: days (a comma list of days and ranges; `FRI-MON` runs past Sunday), slots, time zone |
| `--candidate type:count:region[:azid,azid][:partial\|full]` | One Candidate, of 1 to 999999999 instances; repeat it, in priority order |

`--stack <name>` picks the stack when your account has more than one. The CLI checks the Request. Then the settings Lambda checks it again, with the time zone database of the Cycle. The settings Lambda then writes the next version of the document. The search starts from the next Cycle, within the schedule of the Request.

For a refused Request, the CLI exits with status 2 and gives the reasons. For any other failure, it exits with 1. Sometimes the CLI cannot tell whether the Request was saved. Then it says so and gives an `--op-id <uuid>`. Run the same command again with it to settle that, without adding the Request twice.

If the write committed, the settings Lambda answers a resend from its receipt, without checking groups or quota again. An `--op-id` that no write used is a fresh add or edit, and is checked in full. An edit checks the whole result, including its groups, even when it does not change them. `alertx request ls` lists one Request per line, with its Candidates in order. A Request that the Cycle skips is shown with its reasons instead. `--json` prints each entry including its Request id.

## Changing Requests

For example, `alertx request edit training --add-candidate g5.xlarge:1:us-east-1 --at 1` inserts a first-choice Candidate. `--move-candidate g5.xlarge@us-east-1:2` moves it to second place. `--remove-candidate g5.xlarge@us-east-1` drops it. Repeated `--candidate` flags replace the list. Choose one Candidate operation per edit.

Without `--partial` or `--no-partial`, new Candidates inherit the existing setting when all Candidates agree. Mixed settings default to all-or-nothing for new Candidates. Review the before and after summaries to confirm the change. `alertx request rm training` removes the whole Request. Both commands refuse a stale version and ask you to run the command again.

- **Adding a name again starts a fresh search.** Each add through the settings Lambda sets the Request `id` to the version that the add committed. Edits preserve it. AleRTX remembers up to 50 removed names and gives priority to names with a Hold or pending work at removal. If you add or restore the same name less than 123 seconds after `request rm`, the CLI asks before starting a separate search. A Cycle that started before removal may still probe a Notify Request and send an Alert. In Hold mode it may still make a Hold. You see the warning even when you remove a Request just to fix a typo. From 123 seconds onward, the CLI asks only if an earlier search still has a Hold or pending work. Without a terminal, supply `--yes` to confirm a separate search.
- **A Candidate is its instance type and region.** Changing either makes a new Candidate: the old one is handled like a removed Candidate. Adding, removing or reordering Candidates leaves every other Candidate's state as it was.
- **Editing a Request does not change a Hold that it already made.** The Hold keeps its original terms. A hold Request finishes at its first Hold.
- **Removing a hold Request does not release its Hold.** AleRTX keeps tracking it until its end time. An open-ended Hold lasts until you end it with `alertx release <name>` or with teardown. The release command also ends the Hold of an earlier Request: `--reservation cr-…` picks among the Holds of a name.
- **Removing a Request with unfinished work** (a Create whose reply was lost, an unreleased reservation) still lets AleRTX finish that work. It never probes the removed Request again.
- **An invalid Request is skipped**, with its reasons in the Cycle's log (`skipped_request`). Its unfinished work and Holds still finish, and its state is kept. The other Requests run as usual.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `home_region` | `"us-east-1"` | Where the stack runs. Requests may be in other regions. AleRTX supports the `aws` partition only: `alertx deploy` refuses a GovCloud or China region, and `alertx teardown` can't destroy a stack there. |
| `alert_email` | (required) | Where every Alert goes. |
| `probe_frequency_minutes` | `5` | How often a Cycle runs: 1 to 60. |
| `notify_cooldown_minutes` | `30` | How long a Notify Request isn't probed after a success. 0 or more. |
| `unused_hold_grace_minutes` | `60` | How long a Hold may sit unused before the first reminder. |
| `unused_hold_repeat_hours` | `6` | How often the reminder repeats while the Hold stays unused. At least 0.0167 (one minute). |
| `extra_tags` | `{}` | Tags for every resource and reservation AleRTX creates. `ManagedBy = "AleRTX"` is always added. Reservations also carry `alertx:stack=<name>`. `ManagedBy`, `aws:*` and `alertx:*` are reserved, in any case. At most 47 keys, so a Notify Probe's 3 own tags fit EC2's 50, and each entry follows the [Hold tag](#hold-tags) rules (`=` is fine in a value). As compact JSON (`jsonencode`), the map may take at most **2048 UTF-8 bytes**: it is the settings Lambda's `ALERTX_EXTRA_TAGS` environment variable, and Lambda allows 4 KB for all of them. A non-ASCII character counts 2–4 bytes, and `<`, `>` and `&` 6 each. Terraform normalises every string to NFC first, and so does `alertx deploy`'s count: U+FA6C (3 bytes) becomes U+242EE (4). `alertx deploy` and Terraform refuse a larger map: "extra_tags is too large for the settings Lambda environment (<n> bytes; at most 2048)". A stack deployed before a rule may have saved tags it breaks: `alertx teardown` destroys it without them ([teardown.md](teardown.md)). Every reservation carries these, Notify Probes too: select workloads on [Hold tags](#hold-tags), never on `extra_tags`. |
| `reserved_concurrency` | `1` | Lambda reserved concurrency. `null` for unreserved, on accounts with a low concurrency quota. See [safety.md](safety.md#one-cycle-at-a-time). |

## The Requests document

The config table (`<name>-config`, output `config_table_name`) keeps one current item and its history:

| Item `pk` | Attributes |
|---|---|
| `config` | The current document: `version` (number, raised by one on every write; writers update it conditionally on the version they read), `schema` (number, `2`), `doc` (string: the JSON below) and `updated_at` (string, an RFC 3339 time). |
| `config#v<version>` | The same attributes, written with each version and never changed: the history. The settings Lambda's writes also carry `recent_ops`: the receipts of its last 50 writes, by `op_id`, for resends. `removed` records earlier owners by Request name. `removed_at` records when each generation was removed. `removed_keys` tracks their Candidate keys and keys detached by edits. `removal_flags` records the mode and whether the generation was idle at removal. These four JSON values share a 32 KiB budget. A write evicts expired idle generations first, then recent idle generations, then generations with activity, oldest names first in each group. It drops detached keys last. An evicted entry can no longer trigger a re-add warning. The Cycle continues to manage its state. |
| `emailed#<op_id>#v<n>` | The settings Lambda's record that the change email of its write `op_id`, which committed version `n`, went out, with `expires_at` (DynamoDB TTL, 30 days). Not part of the document. |

`doc` is a JSON object with one field, `requests`, a list of Requests:

```json
{
  "requests": [
    {
      "name": "training",
      "mode": "hold",
      "hold_end": { "kind": "duration", "hours": 8 },
      "candidates": [
        { "instance_type": "g6e.12xlarge", "instance_count": 1, "region": "us-east-1", "partial": false },
        { "instance_type": "g5.12xlarge", "instance_count": 2, "region": "us-east-2", "partial": true,
          "availability_zone_ids": ["use2-az1", "use2-az2"] }
      ]
    }
  ]
}
```

Each Cycle, AleRTX probes the Candidates of a Request in order. It stops at the first Candidate that finds capacity. Its first Hold finishes a hold Request. A Request with one Candidate works the same way.

**Request fields:**

| Field | Default | Meaning |
|---|---|---|
| `id` | set by the settings Lambda | Dropping or changing the Request id in a manual write starts a new search. A finished hold Request can make a new Hold. |
| `name` | (required) | 1–64 letters, digits, `_`, `.` or `-`. Unique in the document. |
| `mode` | (required) | `"notify"` or `"hold"`. |
| `hold_end` | open | Hold Requests only. `{ "kind": "duration", "hours": 8 }`, `{ "kind": "deadline", "deadline": "2027-01-31T18:00:00Z" }` (RFC 3339, with `Z` or an offset, in the years 2000 to 9999 in UTC) or `{ "kind": "open" }`. Durations up to 876,000 hours (100 years of 365 days). |
| `instance_match_criteria` | `"open"` | Hold Requests only: `"open"` or `"targeted"`. Notify Probes always use targeted. |
| `tags` | none | Hold Requests only: the Hold tags, an object of tag keys to string values, set on each Hold by its Create. See [Hold tags](#hold-tags). |
| `groups` | none | Hold Requests only: 1 to 10 Capacity Reservation group names or ARNs each Hold joins once active. See [Capacity Reservation groups](#groups). |
| `search_schedule` | always | `{ "timezone", "days", "slots" }`: an IANA time zone, distinct days `MON`–`SUN`, and `"HH:MM-HH:MM"` slots. |
| `candidates` | (required) | One or more Candidates, in priority order. |

**Candidate fields:**

| Field | Default | Meaning |
|---|---|---|
| `instance_type` | (required) | Any EC2 type such as `"g4dn.xlarge"`. Mac types are refused. |
| `instance_count` | (required) | 1 or more. |
| `region` | (required) | The region to look in. |
| `partial` | (required) | `true` accepts fewer instances than `instance_count`. |
| `availability_zone_ids` | any | AZ IDs to probe, in order. See below. |
| `tags` | `{}` | Copied user tags for this Candidate’s Holds. |
| `like` | `none` | Reservation ID to copy when saving the Candidate. |
| `platform` | `Linux/UNIX` | EC2 instance platform. |
| `tenancy` | `default` | EC2 instance tenancy. |
| `placement_group_arn` | `none` | Placement group for the reservation. |

<a id="size-limits"></a>**Size limits.** A Request has at most 20 Candidates. A time zone has at most 64 characters, `days` at most 7 (distinct), `slots` at most 24, and `availability_zone_ids` at most 16. Any other string has at most 256 characters. The whole document must fit in one DynamoDB item (400 KB): an `add` that would pass it is refused.

Each `(instance_type, region)` pair must be unique within its Request. It is the identity of the Candidate, and AleRTX keeps its state under `<name>~<id>/<instance_type>@<region>`. Manual entries without an `id` omit `~<id>`. AleRTX refuses unknown fields.

AleRTX refuses the retired field `availability_zone_id`, and gives the `availability_zone_ids` value to use instead. It also refuses `grow_capacity_reservation_id`, because AleRTX never changes a reservation that it did not create. It creates its own Hold, and workloads reach it through open matching, [tags](#hold-tags) or a [Capacity Reservation group](#groups).

<a id="hold-tags"></a>**Hold tags.** The `tags` of a hold Request go on each of its Holds, in the Create itself. So a tag selector finds the Hold as soon as it exists. Notify Probes never carry them, and a notify Request with `tags`, even `null` or `{}`, is refused. `edit --mode notify` drops a Request's tags, as it drops its Hold end and matching. A Hold also carries `ManagedBy=AleRTX`, `alertx:stack=<name>`, `alertx:client-token` and your `extra_tags`. A Hold tag overrides an `extra_tags` value with the same key.

Hold tags follow the tag rules of EC2. A Request can have at most 40 Hold tags. Keys have 1–128 characters, and values have up to 256, in any characters that EC2 accepts. A key may not contain `=`, because the `--tag` flag splits its text at the first one. A key or value may not start or end with whitespace. For tags that other AWS services also accept, use only letters, digits, spaces and `+ - = . _ : / @`.

AleRTX refuses keys that start with `aws:` or `alertx:`, and the key `ManagedBy`, in any case. These keys belong to AWS and AleRTX, and IAM compares tag key names without case ([safety.md](safety.md#what-the-stack-creates)).

EC2 allows 50 tags on a reservation. Each key counts once. The total must fit in 50: AleRTX's own 3 tags, your `extra_tags`, the copied tags of the Candidate and the Hold tags of the Request. The settings Lambda refuses a save that does not fit, and names the Candidate and the count. A Notify Probe carries only AleRTX's own 3 tags and your `extra_tags`. The same limit of 50 applies to it.

If a hand-written document does not fit, the Cycle records the reason as the last error of the Candidate. It also sends one Alert. The Candidate can probe again after its tags fit.

A Create may be saved before an upgrade and carry more than 50 tags. AleRTX never sends such a Create again. EC2 refuses it, so it made no reservation. The Cycle records why and starts a new Probe.

Editing the tags of a Request does not change the tags of a Hold that it already made. A Hold that grows keeps its tags. A Hold that teardown leaves alive keeps its Hold tags and the copied tags of its Candidate. The guided `request add` and `request edit` ask for one tag per prompt. On an edit, they show the current tags first. If you keep them, they stay exactly as they are.

> **Select on Hold tags, never on `extra_tags`.** Your `extra_tags` go on every reservation that AleRTX creates, including Notify Probes, for cost allocation. AleRTX cancels a Notify Probe immediately. But in the meantime, a selector on an `extra_tags` key (Karpenter, EKS Auto Mode) could launch into it. Hold tags are never on a Notify Probe.

<a id="rolling-back-hold-tags"></a>Rolling back to an older AleRTX build is unsupported. An older build may be unable to read state written by a newer one.

For example, `alertx request add --name training --mode hold --tag gpu-pool=training --candidate p5.48xlarge:1:us-east-1 --yes` makes Holds that the configuration below uses. It is for Karpenter v1.3 or later, behind the `ReservedCapacity` feature gate before v1.6, or for EKS Auto Mode:

```yaml
apiVersion: karpenter.k8s.aws/v1
kind: EC2NodeClass
metadata:
  name: gpu
spec:
  # ... amiSelectorTerms, role, subnet and security group terms as usual
  capacityReservationSelectorTerms:
    - tags:
        gpu-pool: training
---
apiVersion: karpenter.sh/v1
kind: NodePool
metadata:
  name: gpu
spec:
  template:
    spec:
      nodeClassRef:
        group: karpenter.k8s.aws
        kind: EC2NodeClass
        name: gpu
      requirements:
        - key: karpenter.sh/capacity-type
          operator: In
          values: ["reserved", "on-demand"]
```

Karpenter looks for matching reservations every minute. So Karpenter uses a Hold made later, with no change to this configuration. Karpenter ignores open matching: it launches into a reservation only when a term selects it. Remove `"on-demand"` to launch only into Holds.

On EKS Auto Mode, put the same `capacityReservationSelectorTerms` in a `NodeClass` (`apiVersion: eks.amazonaws.com/v1`, `kind: NodeClass`). Point the NodePool at it with `nodeClassRef.group: eks.amazonaws.com` and `nodeClassRef.kind: NodeClass`. After any NodeClass in the cluster has them, every NodeClass uses an open reservation only if a term selects it ([AWS docs](https://docs.aws.amazon.com/eks/latest/userguide/auto-odcr.html)).

<a id="groups"></a>**Capacity Reservation groups.** The `groups` of a hold Request name Capacity Reservation groups that its Holds join. A Capacity Reservation group is an AWS resource group of reservations. Auto Scaling groups, EC2 Fleet, ParallelCluster and `run-instances` can target the ARN of a group instead of one reservation ID. So a workload keeps working while Holds start and end. AleRTX never creates, changes or deletes a group. Create one yourself, once in each region that your Candidates use:

```sh
aws resource-groups create-group --region us-east-1 --name gpu-training \
  --configuration '{"Type":"AWS::EC2::CapacityReservationPool"}' \
    '{"Type":"AWS::ResourceGroups::Generic","Parameters":[{"Name":"allowed-resource-types","Values":["AWS::EC2::CapacityReservation"]}]}'
```

Then `alertx request add --name training --mode hold --group gpu-training --candidate p5.48xlarge:1:us-east-1 --yes`. AleRTX looks up a name in the region of each Candidate. So one name can stand for a group in every region. An ARN (`arn:aws:resource-groups:…`) names one group in one region. It must be in the commercial partition only, as `alertx deploy` is. Every Candidate must be in that region.

A Request can list at most 10 groups, each once. AleRTX refuses a name and the ARN of the same group as listed twice. A Request saved with both joins the group once. A group name has 1–300 letters, digits, `_`, `.` or `-`, and does not start with `aws`. Notify Probes join no group, and a notify Request with `groups`, even `null` or `[]`, is refused. `edit --mode notify` drops them.

`request add` and `request edit` check each group with your own login, as they do when they file quota increases. The group must exist in the region of every Candidate, be in this account and have the configuration above. The check uses `resource-groups:GetGroup` and `GetGroupConfiguration`.

If your login may not read some of the groups:
- the flag form warns `Groups not checked: …` and names only those groups. It saves the Request with them unchecked when all other checks pass;
- the guided form refuses the Request.

In both forms, the CLI refuses the Request if it finds a group missing, not a Capacity Reservation group, or in another account. The settings Lambda has no Resource Groups rights.

After a Hold is active, the Cycle joins it to each group. It calls `GetGroup`, then `ListGroupResources`. It calls `GroupResources` with the ARN of that Hold only if the Hold is not a member yet. If the reply or record of a join was lost, the Cycle finds the Hold as a member, and never sends the join again.

If the Hold cannot join a group, AleRTX keeps the Hold. AleRTX makes no second Hold. AleRTX records why as the `last_error` of the Candidate. It sends one Alert with the `aws resource-groups group-resources` command to run. It tries again each Cycle until the Hold joins.

`alertx status` (and `status --json`) shows the groups of each Hold as joined or not, with the command. `request ls` shows the groups of each Hold with their state. Both show the groups that the Hold was made with. An edit changes the groups of the Request for its next Hold only. `request ls --json` is the Requests document only.

When the Hold ends or you release it, AleRTX only cancels it. AWS removes a cancelled reservation from its groups immediately. The Cycle cannot remove anything from a group: its role has no `UngroupResources`.

A Hold joins the groups that its Request had when the Hold was made. Editing the groups of a Request does not move a Hold that the Request already made. `--ungroup` removes a group from the Request only.

`alertx teardown` changes no group either. A Hold that teardown deletes leaves its groups when teardown cancels it. A Hold that teardown leaves alive keeps its memberships. Teardown names a join that is still pending or failed in its summary, with the command to run. The paused stack no longer tries the join again ([docs/teardown.md](teardown.md)).

**Switching a workload from one reservation ID to a group.** A launch that names `CapacityReservationId` uses only that reservation. An open Hold does not change that. Open matching serves launches that name no reservation, never a launch pinned to an ID. Editing the Request does not move its existing Hold into the group. So switch in this order:

1. Make the group and add it to the Request.
2. Put the reservation that the launch uses now in the group by hand (`aws resource-groups group-resources --group=<group> --resource-arns <its ARN> --region <region>`). Or wait for a later Hold that `alertx status` shows as joined.
3. Check that the group has it: `aws resource-groups list-group-resources --group=<group> --region <region>`.
4. Only then change the launch to `CapacityReservationTarget={CapacityReservationResourceGroupArn=<group ARN>}` (in a launch template, `CapacityReservationSpecification.CapacityReservationTarget`). If you switch before the group has a reservation, the launch goes to an empty group.

Every later Hold joins the group, so the launch needs no further change.

### Writing the document by hand

Keep the Request id (`id`) when you write an existing entry. Dropping or changing it starts a new search, so a finished hold Request can make a new Hold.

`alertx request add` is the safe way to write a Request. You can also write a whole version yourself from a checkout, for example to restore one from the history. For this, you need the right to write the config table. Read the current `version` (0 if there is no item yet). Then write the next version with its history item in one transaction.

The transaction writes both items only if:
- the current item still has the version that you read, or, for version 0, no current item exists;
- no history item exists yet for the new version.

So a writer that loses a race to another writer writes neither:

```sh
table=alertx-config region=us-east-1   # requests.json: a list of Requests
current=$(aws dynamodb get-item --region "$region" --table-name "$table" --consistent-read \
  --key '{"pk":{"S":"config"}}' | jq -sr '.[0].Item.version.N // "0"')
transaction=$(mktemp "${TMPDIR:-/tmp}/alertx-transaction-XXXXXX.json")
uv run python -m alertx.config_store "$table" "$current" < requests.json > "$transaction"
aws dynamodb transact-write-items --region "$region" --cli-input-json "file://$transaction"
rm "$transaction"
```

The transaction goes through a file because a long document does not fit in one command-line argument.

If the transaction is cancelled, someone else wrote a version first. Read that version, and write yours again on top of it.

A manual write is a privileged path, outside the settings Lambda:

- **It sends no change email.** Nobody else learns of it from the alert topic.
- **It clears the resend receipts** (`recent_ops`). If an `alertx request add` wrote before the manual write, a resend of it is then checked as a new add. The resend is refused if its name is in the document.
- **It clears `removed` and its retained Candidate keys.** A later add of the same name loses the warning about earlier Holds and pending work.
- **Its document is checked as the Cycle reads it** before the transaction is printed. But its Requests are not validated. The Cycle skips an invalid one.

<a id="when-the-document-cant-be-read"></a>
### When the document cannot be read

Each Cycle reads the current item once, with a consistent read. The role of the Cycle may only read the table, never write it. The Cycle **fails closed** if the item is missing, cannot be read, or is not valid JSON. It also fails closed if the item has fields other than `requests`, or a `schema` other than `2`. Then the Cycle does this:

- it runs Recovery only. Unfinished work and Holds finish, saved Creates are looked up by their tag, and Holds end on time;
- it sends no new Probe;
- it retires nothing. It retires the state of a Request only after a document that it read and parsed no longer lists that Request;
- it logs one line: `config_missing` (level `info`) for a stack with no document yet, or `config_unavailable` (level `error`) with the reason.

A document that reads fine but lists an invalid Request only skips that Request.

## Choosing AZ IDs

For a new workload, do not set `availability_zone_ids`. AleRTX then tries every AZ ID that offers the type. Your instances may have to launch where your VPC or other resources already are. Then list those AZ IDs, in the order to try them.

AZ IDs (such as `use1-az4`) name the same zone in every account. AZ names (such as `us-east-1a`) do not, so AleRTX accepts IDs only. These commands show the AZ IDs that offer a type, and the name of each one in your account:

```sh
aws ec2 describe-instance-type-offerings --region us-east-1 \
  --location-type availability-zone-id \
  --filters Name=instance-type,Values=g6e.xlarge --query 'InstanceTypeOfferings[].Location'
aws ec2 describe-availability-zones --region us-east-1 --query 'AvailabilityZones[].[ZoneId,ZoneName]'
```

- One AZ ID is probed directly, with no offering check.
- With two or more, AleRTX skips those that do not offer the type.
- A Local Zone's AZ ID (such as `usw2-lax1-az1`) is accepted.
- An AZ ID you remove gets no new Create or Modify. AleRTX still settles work already started there.

How each choice is probed is in [how-it-works.md](how-it-works.md#where-a-request-probes).

## Using the module directly

To deploy from your own root configuration, pass the same settings to the module in `terraform/`. The region of its AWS provider must be `home_region`.

```hcl
provider "aws" {
  region = "us-east-1"
}

module "alertx" {
  source      = "github.com/moca/AleRTX//terraform"
  home_region = "us-east-1"
  alert_email = "you@example.com"
}
```

The module also takes these deployment settings, which `deploy/default` does not expose:

| Setting | Default | Meaning |
|---|---|---|
| `name` | `"alertx"` | Prefix of every resource name, so several stacks can share an account and region. |
| `iam_role_path` | `"/"` | Path for the IAM roles, for accounts that only allow roles under a given path. |
| `permissions_boundary_arn` | none | A managed policy to set as the permissions boundary of both roles. |
| `log_retention_days` | `30` | How long the Lambda's logs are kept. |

The module outputs `log_group_name`, `state_table_name`, `config_table_name` and `alert_topic_arn`, among others. [`deploy/sandbox/`](../deploy/sandbox/) is the maintainers' own example of this setup, with a remote S3 backend.

## Monitoring

- **Logs.** Each completed Cycle writes one `cycle` line to `/aws/lambda/alertx-cycle`. What it contains is in [how-it-works.md](how-it-works.md#timing-and-logs).
- **Alarm.** A Cycle that fails (an error or a timeout) raises `alertx-cycle-errors`, which emails `alert_email`.
- **State.** Each Candidate's DynamoDB item (`request#<name>~<id>/<instance_type>@<region>`) records its `last_outcome` and, after a failure, `last_error`. A Hold that has not joined all its groups keeps the reason there until it does.
- **Requests document.** A Cycle that cannot use the document logs `config_missing` or `config_unavailable` and probes nothing ([above](#when-the-document-cant-be-read)).

### Copy a reference reservation

`alertx request add --name training --mode hold --candidate g5.xlarge:2:us-east-1 --like cr-0123456789abcdef0` reads the reference through the settings Lambda. It copies the instance type, platform, AZ ID, tenancy, placement group and user tags. Matching applies to the entire Request.

When the reference differs from the Request’s matching criterion or its default, guided Hold setup asks before changing it. Flag-based setup warns and keeps the Request’s value. The Candidate keeps its `like` ID and a snapshot of the copied values. Later changes to the reference do not change a running Request.

`--like VALUE` selects the first Candidate. `--like 2=VALUE` selects the second, in `--candidate` order. `--platform`, `--tenancy`, `--placement-group-arn` and `--like-tags` use the same numbering and override the copied values. Pass tags as a quoted JSON object, for example `--like-tags '2={"Project":"training"}'`. Set Request-wide Hold tags next to copied tags with `--tag Project=training`. On edit, `--untag Project` removes a Request tag and `--clear-tags` clears them all.

For an uncertain write, the CLI prints a replay command with the confirmed Candidate snapshot. A Notify Probe uses the copied capacity attributes. It carries the `extra_tags` of the stack and AleRTX’s own tags. AleRTX cancels it after the Probe.

Guided add offers active reservations owned by the stack account. An explicit reference may also be pending. AleRTX excludes its own reservations and RAM-shared reservations owned by another account. Only AleRTX's own partial Hold grows.

AleRTX checks reserved tag keys (`aws:*`, `alertx:*`, `ManagedBy`) without case. Each Request may set up to 40 Hold tags. A Hold takes stack tags first, then copied Candidate tags, then Request tags, then AleRTX’s own tags. The settings Lambda and the Cycle enforce the 50-tag limit of EC2 on the merged result.

For a Hold with a reference reservation, the Hold Alert prints a Move command for you to run. AleRTX never runs it. AWS requires that both reservations are active and owned by your account. They must also share “Instance type”, “Platform”, “Availability Zone”, “Tenancy”, “Placement group” and “Capacity Reservation end time - At specific time or Manually”. To move used capacity, both reservations and the instances must use open eligibility, and the two reservations must be shared with the same accounts. [EC2 User Guide](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/capacity-reservations-move.html) · [AWS CLI reference](https://docs.aws.amazon.com/cli/latest/reference/ec2/move-capacity-reservation-instances.html)

The existing tagged Create permission of the Cycle covers placement groups. EC2 lists `ec2:PlacementGroup` as a condition key on `capacity-reservation`, the sole resource type for `CreateCapacityReservation`. [EC2 service authorization reference](https://servicereference.us-east-1.amazonaws.com/v1/ec2/ec2.json)

A partial Hold grows only while its Request still permits the Hold's type, region, AZ, platform, tenancy and placement group. Editing those terms leaves the existing Hold at its current capacity.

Why it works this way: [ADR 0008](adr/0008-candidates.md), [ADR 0011](adr/0011-holds-reach-workloads-through-tags-and-groups.md).

Next: [How workloads use Holds](consumers.md)
