# Goal-stack internals

Maintainer reference for Creme's goal stack (`creme/goal_stack.py`,
`creme/goal_stack_store.py`, `creme/goal_stack_git.py`). An operating master
does not need this: the stack commands enforce it, and the operating contract
is [the goal-stack guide](../guides/goal-stack.md). The sections below were
moved verbatim from that guide on 2026-12-13.

## Write transaction

Writes first publish a bounded `.goal-stack-pending.json` journal, then the
immutable `archive/goal-stack/transitions/REVISION.json` receipt, then
atomically replace the manifest, and finally remove the journal.

Shared record reads use read-only lock descriptors.

## Shared stack branch

Pushing it never pushes the default branch, so a host whose default branch
carries private history still shares the stack. One commit is one revision
with its receipt.

A rejected push (another host won the race) drops the never-published local
commit and re-prepares by the same rule.
