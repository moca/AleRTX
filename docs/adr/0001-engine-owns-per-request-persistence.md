# The cycle engine persists each Request's state and sends its Alerts itself

← [README](../../README.md) · [Docs index](../README.md)

The v1 spec described the cycle engine as a pure function: configuration, stored state and the time in, Probes, Alerts and state changes out, with the caller saving and publishing. We changed that. `run_cycle(config, now, aws, store, notifier)` takes the state store and the notifier as ports and writes to the store in the middle of a Request, because some writes must come before the AWS call they protect. The Probe intent (client token and Create parameters) is saved in the Lease claim before Create, so that a reservation created just before a crash can be found again with the same Create. The reservation ID is saved as a Pending release before Cancel, so that a failed release is retried instead of forgotten. A pure engine returning state changes at the end could do neither.

A pinned Request (one listed AZ ID) saves its intent in the Lease claim once it passes the quota check. An any-AZ Request, or one that lists two or more AZ IDs (probed like any-AZ, over only its listed AZ IDs that offer the type, in its listed order), claims the Lease first, then saves a separate intent with the selected AZ and a new client token before each Create. After a definite miss the engine retires that intent. A Cycle interrupted between attempts restarts the sorted offerings. If it finds a saved intent, it settles that exact request first. A no-capacity replay in one AZ cannot earn a Request-wide GONE Alert. For a configured any-AZ Request two empty client-token lookups a Probe frequency apart retire that intent and let the next Cycle try the offerings again.

## Consequences

- The Alerts in `CycleResult` have already been published, and their pending state has been cleared. Callers (the handler, and later the per-Request isolation) must not publish them again; the result is a report, not a to-do list.
- The engine still imports no boto: the store and notifier are reached only through the `StateStore` and `Notifier` protocols, so tests can wire the real DynamoDB and SNS adapters against the emulator.
