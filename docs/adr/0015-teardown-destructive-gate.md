---
status: accepted
---

# Every destructive call in teardown goes through one gate

← [README](../../README.md) · [Docs index](../README.md)

[ADR 0014](0014-teardown-in-the-cli.md) decides what teardown must have proved before each destructive or billable call. Its fix rounds 4–6 added rules one call at a time, and the code applies them in three separate places:
- the final destroy's ordered checks;
- the cancel and hand-over writes;
- the state bucket's cleanup.

Each review round then found another read between one of those checks and its call. No single place answers "may this call run now?", so the window between proof and action can't be tested directly.

## Decision

- **One gate.** Every call teardown makes that destroys, cancels, hands over, deletes state or changes the fence goes through the gate:
  - the destroy (`terraform apply`);
  - Cancel and DeleteTags;
  - each batch of object-version deletes;
  - DeleteBucket;
  - the fence and restore writes.

  The call names the evidence it needs. Just before the call, the gate reads again the facts that must be fresh, through teardown's injected reader, and compares them with what the run observed under its lock. Some facts can no longer be read at that point (the stack record, after cleanup has deleted it). The gate checks those once, at the point ADR 0014 names, and keeps that result for the call.

- **On any difference the call doesn't run, and the outcome is the one ADR 0014 gives that call.** No call gets a new outcome.
  - **Before and at the destroy** (fence and restore writes, Cancel, DeleteTags, the apply): the run's existing doubt. The run stops, and every known reservation that may bill is named with its cancel command. The stack is left paused, or, if a restore was cut short between its writes, the run says the restoration is unverified.
  - **After the destroy** (version deletes, DeleteBucket): what is left is kept and named, as today, each case with its own message. The run ends normally in cases such as these:
    - the bucket is suspended or unversioned;
    - the stack record is a legacy one, or there was none from the start;
    - the bucket is one the admin chose, or isn't empty;
    - the bucket's creation date changed or can't be read.

    Some differences stop the run instead, and nothing more is deleted:
    - a stack record that vanished or changed since it was read under the lock;
    - a journal that changed during its conditional removal;
    - a conditional lock release that finds the lock taken over, or gone.

- **The gate's rules are ADR 0014's, and only those.** A rule that ADR 0014 doesn't make needs a new decision. For each call:
  - **The destroy** (ADR 0014, "Destroy last, and only without doubt", and fix rounds 4–5). Under the deploy lock, in this order, the waits first:
    1. The fence reads back.
    2. The whole inventory is reconciled again, and the Requests it leaves out of the export are the same.
    3. The lock is still this run's.
    4. Each table is still the one the run planned with.
    5. The Requests version is unchanged, by its consistent GetItem and its paginated history Scan.
    6. Last, after every AWS read, the export reads back as written. This is this run's export or, with the config table gone, the earlier run's, unless the admin chose `--export-lost` and typed `destroy without export`.

    If no export was ever recorded and the config table was never made (a first deploy that failed early), there is nothing to read back. The destroy then goes on without the lost-export prompt, as today.

    Nothing runs between that last read and the apply. `Teardown.destroy` checks before `applying` that the plan made again for the destroy may delete no more than the plan shown. Each resource is bound to its full identity, as ADR 0014 defines it for each resource kind: the `aws` partition, the stack's account, and the stack's region for regional kinds (IAM has none).
  - **Cancel and DeleteTags** (ADR 0014, "Delete or leave alive", and fix rounds 4–5), in this order, after every other read of the call (for a new Handover baseline, after its group lookup and its write too):
    1. the `pending` entry is recorded, with its conditional write;
    2. the lock is read again and is this run's;
    3. last, the reservation is read again: it carries this stack's `alertx:stack` tag now, and a Handover's hasn't ended (a Handover that ends is a mismatch).

    A refused call isn't sent, so its `pending` entry is cleared. A DeleteTags removes only AleRTX's tags, as that last read shows them: every `alertx:*` tag, and `ManagedBy` only when its value is `AleRTX`, deleted with that value.
  - **Version deletes** (ADR 0014, "The bucket, once AWS shows the stack gone", and fix rounds 5–6):
    - only after `terraform state list`, run under the lock, is empty and no module resource exists;
    - only versions listed while the run held the lock, deleted by version ID; a listed version that is already gone counts as deleted;
    - only in a bucket whose versioning is Enabled.

    Each ordinary batch under the stack's prefix checks the lock first. Then the coordination objects go last, in this order: the lock, the journal, and the stack record. The lock and the journal each go first by a conditional delete of the key, on the ETag this run wrote (S3 checks it as it deletes, on the current version), and then by version ID: their listed versions and the delete marker that delete left. A journal that changed stops the run. The ETag binds the delete to the bytes, not the writer: a byte-identical copy of this run's journal, written during a suspension, would go too; a real successor writes its own lock nonce into its journal (`owner`), so its bytes, and its ETag, differ. These deletes come after the release, so they name only versions this run listed or wrote.

    A version named only by `null` names whatever is written there next, even once versioning is Enabled again. AWS checks a delete's condition only on a key's current version ("Conditional delete evaluations only apply to the current version of the object"), so no condition binds a batch to the `null` this run listed. A listed `null` version, an object's or a delete marker's, is never sent in a batch. It stays, and is reported with its inspect command and its version-qualified delete command, to run after you verify it's yours. The record and the bucket stay with it.

    Just before each batch, after the lock check, the bucket's versioning is read again. If it isn't Enabled, that batch and the rest of the stack's versions are kept and reported with their commands, the record's too, and the journal's: only the lock's versions go. That answer carries through every later batch and the bucket decision, even if versioning reads Enabled again by then, and with nothing left to report too: a downgrade seen always keeps the bucket. What earlier batches deleted stands, and the versions kept are those this run listed and hasn't deleted: the journal's conditional delete came first, so a downgrade between its batches is never read as another teardown's journal. A declined plan's journal goes the same way, while the run holds the lock: the lock read before its conditional delete and before each batch. A decline stopped there says the stack is set back, as it reads back, and that what is left of the journal is kept.

    In a bucket whose versioning isn't Enabled, only the lock and the journal are deleted, each conditional on the ETag this run wrote. Every other version is kept and reported with its command.
  - **DeleteBucket** (ADR 0014, fix rounds 5–6). **Checked when cleanup starts,** and the gate keeps the result:
    - the stack record read in the bucket under the lock says `bucket_created`;
    - it still names the same deployment.

    A record without `deployment_id` proves no identity, so its bucket is kept and named. Without a record, only the lock and the journal go, and every other version this run listed is reported with its command. A cleanup that stops names each version it listed and didn't delete, with its inspect command only: it may be another teardown's or deploy's now. Each command's arguments are quoted for the shell.

    **Fresh just before the call,** after the lock is released:
    - the bucket is empty;
    - its creation date (`ListBuckets`) is the one read under the lock.

    In that order, the creation date last. A later date, or one that can't be read (a service error, a transport error with no answer, or an answer without the date), keeps the bucket and names it.

    A run that stops during cleanup names what is left of the stack's prefix with its inspect command, and suggests no deletion: it may be another teardown's or deploy's. A kept version is named with its inspect and delete commands, to run after you verify it's yours.
  - **Fence and restore writes** (ADR 0014, fix round 4): the lock is read again before each write and is this run's. A restore after a decline also needs what ADR 0014's "An approval on every run" requires: no destroy can have started.

- **An evidence snapshot**, the run's observations under its lock, holds only the facts these rules read. Reservation evidence as a whole (plan display, exclusions, disclosure, reconciliation) stays where it is for now. Card 2 of the architecture review consolidates it later, and reuses this snapshot.

- **Teardown's clock and its AWS reads become injected**, so the gate's tests can script them.

- **A fault matrix is the gate's acceptance test.** It covers every evidence read between proof and a destructive call, on fresh and resumed runs. For each read, a row changes one fact just before or just after the read.
  - **When a later read can still see the change,** the row asserts that the call is refused: no destructive call ran on stale evidence. Calls that finished correctly before the fault may stand, and a fresh run recovers from what is left.
  - **When no read can see the change any more,** the row asserts the containment or recovery that ADR 0014 documents. Examples are the inventory drifting while the later reads run (see “Drift after the last read” in [the teardown threat model](../safety.md#teardown-threat-model)), the in-flight call of a superseded worker (settled from its `pending` entry), and DeleteBucket after the last creation-date read (the bucket kept and named by the next run). Closing these windows would need an atomic AWS primitive that doesn't exist.

  Reverting any fix from ADR 0014's rounds 4–6 makes at least one row fail. A read added to a window without a row fails a test.

- **ADR 0014 wins.** This ADR summarises ADR 0014's rules for each call. Where the two differ, or this summary differs from what today's teardown tests pin, ADR 0014 and those tests win. The ticket that finds the difference corrects this ADR.

## Consequences

- Teardown can now refuse where 2.0.0 carried on, but only where ADR 0014 already required the check. Each such refusal is listed in the PR that adds it and in the v2.1.0 release notes.
- The teardown journal's format may change. A journal from an earlier version gets the existing "finish with the version that started it" refusal. No cross-version compatibility is kept.
- All of today's teardown tests stay through this refactor. A later change may remove a test only once a matrix row provably covers it, one test at a time, with a mutation as evidence.
