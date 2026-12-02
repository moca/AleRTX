# AleRTX grilling decisions (working notes, input for the spec)

← [README](../../README.md) · [Docs index](../README.md)

- Blueprint: each user deploys their own stack in their own account (one home region; Probes may target other regions).
- Primary target: G-family; any instance type allowed. README: P instances are better served by Capacity Blocks.
- Probe = real CreateCapacityReservation (DryRun only checks IAM). A failed Probe costs nothing; a success is billed per second, 60 s minimum.
- Stack: EventBridge Scheduler -> Lambda (Python 3.13, boto3, arm64) -> SNS email; DynamoDB on-demand for state. Terraform only.
- One Probe frequency for the whole deployment (1-60 min, default 5), set in the wizard. Standalone Watches and lists are probed in parallel, each with its own timeout; one slow or failing Watch must not delay the others.
- Notify mode (default): on success cancel immediately, send the Alert, then a cooldown of 30 min (configurable) during which that Watch is NOT probed at all. Worst case is 1440/cooldown successes a day (48 at 30 min). "Gone" Alert when a later Probe fails. No repeat emails while the state is unchanged.
- No spend cap. The wizard shows the worst-case daily cost per Watch.
- Quota: the wizard's first check is the On-Demand vCPU quota for each family/region; it offers to file an increase request (with consent). The stack re-checks every cycle; on a shortfall it sends one "fix quota" Alert and skips the Probe. A quota error is never reported as "no capacity".
- Pre-deploy: the wizard runs a one-off consented Probe and cancels it immediately. If capacity is available now, it says AleRTX may not be needed and asks "still deploy?".
- terraform.tfvars is the contract; the wizard (Bash + AWS CLI + jq + terraform) only writes it. "Add another Watch?" loop. The wizard makes real AWS calls.
- Existing ODCRs: the wizard lists matching ODCRs per Watch and asks whether to grow one (modify-capacity-reservation) instead of creating a new one. In notify mode a grow is reverted straight away.
- Hold mode: on success keep the ODCR. The Alert gives the reservation ID, AZ ID, count and end time; probing for that Watch pauses while the Hold is active.
- Hold end time: set in the wizard; open-ended is allowed. For a grown existing ODCR, the stack removes only the instances it added and never changes the reservation's own end date.
- Unused-Hold Alert: 60 min grace (configurable), repeated every 6 h until an instance uses the Hold.
- All-or-nothing vs partial: per Watch in the wizard, default all-or-nothing. Partial search halves the count on failure (N, N/2, ... 1), holds what succeeds, and later cycles try to grow the Hold.
- Instance matching (open/targeted): per Watch in the wizard, default open.
- No global limit on Holds.
- Candidate List: Watches inside a list are probed one after another in wizard order and stop at the first success. The first Hold (full or partial) cancels the other Watches for good. The list is finished when that Hold is closed by the user or expires.
- No cost figures in Alerts for v1 (link to the EC2 pricing page instead).
- Next: prototype the wizard (real AWS calls) before the spec.
- Teardown: a wizard teardown command lists active Holds (incl. grown ODCRs) and asks keep-or-cancel for each one before terraform destroy.
- Candidate List mode: one mode per list (notify or hold); the wizard asks it FIRST, when the list is created. A notify list emails whenever any candidate finds capacity and never finishes on its own; a hold list finishes at the first Hold.
- Equivalence across candidates: manual. The user sets each candidate's type and count (e.g. 2x g4dn.xlarge OR 1x g6e.xlarge); the wizard shows each one's totals (GPUs, GPU memory, vCPUs) from describe-instance-types so they can be compared. The user knows the ratios.
- Hold end time: the wizard asks which kind per hold Watch/list: (a) duration counted from Hold creation (hold_duration_hours), (b) fixed deadline (hold_until, timestamp), or open-ended. With a deadline, a Watch that hasn't found capacity by then stops probing and sends one "deadline passed" Alert. For a grown existing ODCR the optional end applies only to AleRTX’s addition and defaults to open-ended.
- Quota math: check each Watch on its own (count x vCPUs <= free quota, where free = quota - running instances - active ODCRs of that family/region). Plus one combined warning if all hold Watches succeeding together would exceed free quota; a list counts as its largest candidate. The stack re-checks live before every Probe.
- Growing an existing ODCR: the wizard skips partial and matching questions (the reservation keeps its own settings). The stack records instances added per reservation in DynamoDB; expiry shrinks by exactly that and never below the original count. The pre-deploy Probe grows then shrinks (tests what the stack will do).
- Teardown script: lists EVERY ODCR AleRTX touched (created or grown) and asks per reservation: leave alive (keep current state), delete (cancel), or leave as it was (restore the pre-AleRTX state: shrink a grown ODCR back to its original count; for an ODCR AleRTX created this equals delete). Then terraform destroy.
- Teardown "delete" on a pre-existing (grown) ODCR: allowed only with an extra confirmation that names what will be lost (the user's original instances) and requires typing the reservation ID.
- Grilling complete (Q1-Q43). Next: the spec, then the tickets.
