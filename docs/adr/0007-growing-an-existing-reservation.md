---
status: superseded by ADR-0011
---

# Growing an existing capacity reservation

← [README](../../README.md) · [Docs index](../README.md)

## Decision

A grow Watch names one EC2 reservation in its region. Describe verifies the owner, active state, type and AZ (one the Watch lists). A Watch of any or several AZ IDs adopts the reservation’s AZ. The Probe reserves the vCPUs for its Addition, tags the reservation `alertx:grown-by=AleRTX`, and reads the count again. The higher of the two counts is the original. Before Modify, the Probe saves the original and the Addition, which together determine its absolute target. Every Modify supplies only the reservation ID and count.

ADR 0006’s floor prevents an uncertain Modify from being followed by a lower grow target. An owner can edit an existing ODCR, so replay also requires the count to equal the saved original. The target confirms growth. A lower-than-original count confirmed one Probe frequency later retires the unconfirmed attempt and clears its tag. Recovery at the original count also waits for confirmation and leaves the marker for the owner. Other ambiguous counts keep the marker and earn an Alert with the counts and a reconciliation command. Recovery after Watch removal or expiry, or once the Watch’s current list no longer has the reservation’s AZ, cannot initiate or resend a grow.

Notify releases its Addition immediately. A Hold tracks its Addition until its own optional end, even after the Watch is removed. The wizard offers duration, deadline and open-ended, defaulting to open-ended for a grow. Usage reminders compare available instances with the Addition. The reservation keeps its own matching and end settings.

Before shrinking, AleRTX saves both the observed count and the absolute target `max(original, observed − added)`. A read at or below the saved target verifies release. A read equal to the saved source permits resending that target. A different count above target leaves the release outstanding for the owner to check. A definite refusal permits a fresh calculation. As in ADR 0006, a refused resend keeps the saved source and target because the earlier Modify may have succeeded. Verified release clears the tag. Two reads at or below the original one Probe frequency apart can retire a grown Hold or verified intent without a shrink. Its Alert explains the assumption and the marker stays until the owner removes it.

## Consequences

The marker blocks another grow on the same ODCR and lets teardown find outstanding Additions. Configured ARNs permit Modify independently of the marker. A second grant permits Modify on marked reservations in this account across regions after Watch removal. CreateTags is limited to configured ARNs, and both tag operations are limited to the grow key. Denial leaves work tracked with the exact shrink command. Reconciliation Alerts share the unused-Hold repeat interval.

EC2 has no conditional count update. An edit between Describe and Modify, or one that restores the exact pre-shrink count, can be indistinguishable from an unapplied write. A legacy pending shrink without a saved source count can settle by observation and otherwise requires owner reconciliation.
