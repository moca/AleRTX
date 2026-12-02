# Limit new Probes to each Request's local search schedule

← [README](../../README.md) · [Docs index](../README.md)

A Request may have several weekly slots in its IANA time zone. Evaluate them at Cycle start so all candidates see the same instant, and assign an overnight slot to the day it begins.

Outside a slot, use the same pending-work path as a waiting Request with multiple Candidates. A closed window prevents new Creates and growth while allowing replay, shrink-back, deadlines and reminders to run every Cycle. A schedule never ends a Hold because the Hold already has its own end rule.
