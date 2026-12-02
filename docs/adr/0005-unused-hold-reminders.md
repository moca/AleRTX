# Unused-Hold reminders ride on the Hold check

← [README](../../README.md) · [Docs index](../README.md)

A Hold bills whether or not an instance runs in it (the v1 spec's unused-Hold reminder). Each Cycle already describes every active Hold (ADR 0004), so that same one describe also reads `TotalInstanceCount` and `AvailableInstanceCount`. No extra call is made. A Hold is **unused** when available equals total.

## Decisions

- **Grace.** It counts from the Hold's `created_at`, which is EC2's StartDate for a Hold a replay found (ADR 0004), or from the start of the Cycle that first read it unused again after a Cycle read it in use (`unused_since`). Once `unused_hold_grace_minutes` have passed, one "unused Hold" Alert is due. Another is due every `unused_hold_repeat_hours` after that, on a fixed schedule: grace end + n × repeat. The Cycle sends the latest due time it hasn't sent yet. The Hold records that time (`reminded_at`), so a later Cycle, or an overlapping invocation that loses the Lease or the conditional write, doesn't send it again, and a missed Cycle never earns a burst of reminders.
- **In use.** A read with available < total sets `in_use` and clears the reminder state, so no more reminders. The next unused read starts a new grace from that Cycle.
- **Which reads count.** Only a read that finds the Hold `active` and not past its end. A Hold past its end is cancelled and gets "Hold ended", not a reminder, in the same Cycle. A not-found or failed read changes nothing about the reminders.
- **Queue.** The reminder goes into the ordered `pending_alerts`, behind any earlier undelivered Alerts, and the Hold is still checked and ended on time (ADR 0004). The queue is bounded: a Hold owes at most one reminder. A newly due reminder replaces one for the same reservation that is still queued, in the queued one's place, so a long SNS outage cannot grow the Request item toward DynamoDB's 400 KB limit. A Hold's "Hold ended" drops any queued reminder for it: a reminder that SNS refuses delays nothing, and none is delivered after its Hold ended.
- **Every tracked Hold.** It applies to the Hold of a removed or skipped Request too (the user's decision on the v1 spec), from the Request as saved with the Hold, and with the grace and repeat as deployed now.
- **The Alert** gives the reservation ID, AZ ID (with its AZ name in the account, when it can be read), instance type, count, end (or open-ended), the billing line, and the cancel command: `aws ec2 cancel-capacity-reservation --region <region> --capacity-reservation-id <id>`.

## Consequences

- The Hold item gains `in_use`, `unused_since` and `reminded_at`. The describe adapter now returns the counts with the state (`Aws.capacity_reservation`).
- With a repeat shorter than the Probe frequency, at most one reminder goes out per Cycle.
