---
status: accepted
---

# A hold Request ends for good at its first Hold

← [README](../../README.md) · [Docs index](../README.md)

v1 had two kinds of hold Request. A standalone one probed again once its Hold ended (ADR 0004). A hold list finished at its first Hold and never probed again (ADR 0008). In v2 every Request runs on the Candidates path, even with one Candidate, so a one-Candidate hold Request finished at its first Hold, as a list did. The change that did so reported this as a difference from v1, and the owner decided it (Q18 = A, 2026-11-26).

Every hold Request ends for good at its first Hold, full or partial, however many Candidates it has. It is not probed again after the Hold ends: not when AleRTX cancels it at its end, not when AWS expires it, not when it is cancelled outside AleRTX or found gone, and not after the Request is edited. To hold again, the admin adds the Request again.

The owner's reason: cancelling an ODCR leaves its instances running. AleRTX exists to get capacity for a project, not to keep re-acquiring it. A Request that took a Hold again by itself would buy capacity that nobody asked for a second time.

## Consequences

The Hold and Hold ended Alerts say “Adding the Request again starts a new search.” Removing a Request leaves its Hold on its original terms. Each settings add takes its committed document version as its identity. Edits preserve it. The new search has separate Candidate and shared state while Recovery finishes the removed Request’s pending work (ADR 0008).

Notify Requests continue probing after each Alert and Cooldown.
