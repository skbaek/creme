# Worker briefs, model, and effort

A worker is a subagent the master spawns inside its own session, with a brief,
a per-goal worktree it owns, and a return contract. The brief is either a full
goal document written to [the goal guide](goal.md), when the work has product
semantics worth reviewing, or a short `master/briefs/<goal>.md` when it does
not. This guide covers the brief itself and the sizing decision that goes with
it; [the master guide](master.md#workers) covers how workers are run.

## What a brief states

- the **objective**, in one paragraph, and the honest boundary of the claim;
- the **owned paths** — the files this worker may change, disjoint from every
  other running worker;
- the **resource class** and any hold the work is expected to take;
- the **gates** that must be green on the exact candidate, by their entry in
  the owning repository's `scripts/GATES.md`;
- for Blanc work, [the Blanc task map](blanc-task-map.md) among the sources
  to read first: the siblings track no instruction file of their own;
- for Lean work, the **build plan**:
  - which narrow targets blocking builds may name;
  - when batched shared edits get a speculative background `--walk`;
  - what the worker does while a build runs;
  - where the whole tree is built, normally only for the landing candidate.

  See [builds and throughput](execution.md#builds-and-throughput).
- the **decisions the worker may make alone**, and what it must return
  unresolved;
- where its **report and state brief** go, and what its return value must
  contain.

A brief is not a substitute for a goal document when the work fixes product
semantics. If writing the brief requires inventing an answer the user has not
given, write or amend a goal instead.

### Name the hold the gates themselves take

A brief that names a gate must also say whether the worker may hold the
semaphore *around* it. A repository's gate runner may take its own inner hold,
and an outer hold the master or worker took under a different label does not
satisfy it: admission is keyed on exact label equality, so the inner request
arrives as a distinct competitor and is refused. The gate runner then reports a
prerequisite failure having verified nothing, and a long host-exclusive slot is
spent at row zero.

State in the brief which of these applies — that the worker takes no outer hold
and lets the runner coordinate itself, that the outer hold uses the label the
runner will ask for, or that the runner is told to inherit the caller's hold
through whatever mechanism the repository provides. Read the owning
repository's `scripts/GATES.md` for which label its runner derives and which
mechanism it offers; the guide does not restate a repository's catalogue.

### Liveness: bounded waits and heartbeats

A long gate or build runs as one tracked command, with output going to a log
file from the first attempt — never detached behind a `sleep N; check` loop or
`nohup`. A timeout is not completion and never authorizes restarting a process
that may still be live. When a worker appears stalled, inspect its actual live
command or task handle; frozen artifacts and an unanswered status pulse do not
establish that it ended. Stop a genuinely stalled owned worker through
supported controls, then confirm terminal status and cleanup before assigning
replacement ownership.

Use the notifications the client's harness exposes (Claude Code's background
tasks and failed-task returns, Codex's worker-completion delivery) instead of
polling, and bounded status checks only where it exposes none. Briefs carry no
poll caps or heartbeat files. A worker left with nothing useful to do while a
background command runs returns an interim result and is resumed by message. A
Codex brief opens with one compaction-safe line naming the brief's own
absolute path and the worktree's `STATE-BRIEF.md`, to re-read after every
compaction.

## Sizing a worker

Choose each worker's model and effort for the **hardest non-delegable judgment**
in its brief, not for the total volume of mechanical work. Volume is what more
workers are for; only judgment justifies a higher rung.

**Use episode evidence before dispatch.** Follow [model fit](model-fit.md):
classify the task, declare independently useful milestones and its recovery
recipe in the normal brief, then run `model-fit episode prepare` for the chosen
execution client. Launch the returned actual setting and use one normal master
acceptance to join run evidence, total episode costs and verified milestones.
Until a supported efficiency advantage is established, the explicit cold default
is provisional. Legacy exception rows at `$GOAL_STORE/model-fit/<client>.md`
remain available for qualitative drill-down; they are not all-run calibration data.

Sizing is a dispatch decision made against the client's currently available
offerings, not a property of the goal. Recheck the installed client's models
and selectors at launch. A renamed or retired model may be replaced by its
closest current equivalent, with the substitution and the effective effort
recorded in the board and the state brief. Never fall back silently to a
client default. A goal may fix a configuration as a reserved decision; then it
binds. A **Recommended lead configuration** section in an older goal document
is advisory: it records the author's sizing judgment at authoring time.

**The default is the standard model; escalate effort before model.** Two tiers
matter, whatever a client calls them: the standard model for everyday work and
review (Claude Code: Opus; Codex: Sol, with Terra or Luna for efficient bounded
work whose route and falsifier are already clear), and the frontier model for
the hardest judgment that cannot be packetized (Claude Code: Fable; Codex:
Astra). When a standard-model worker thrashes or does not converge, raise
effort within the same model one rung at a time (`medium` → `high` → `xhigh`)
before moving to the frontier model, and justify a frontier dispatch in one
line in the master log. After the hard boundary becomes mechanical,
de-escalate the effort rather than the model and re-dispatch the remainder to
smaller workers. This is a cost-of-power rule, not a capability ranking, and
not a reason to under-size a genuinely frontier judgment.

`max` is for one coupled chain that cannot be safely packetized; compare it
against `xhigh`, since more effort can add latency without a measured gain. An
orchestration mode (Codex Ultra, Claude Code `ultracode`) is not a higher
effort: the master already owns decomposition, so choose one only when its
automatic delegation is itself wanted.

Model diversity is a separate reason to choose a model. An independent review
of work produced by one model is more useful from another, and the audit and
reviewer roles should be dispatched accordingly.

## Client mechanics

- **Claude Code.** A subagent profile fixes the effort and the Agent tool's
  `model` parameter chooses the model, so the profiles are one per role and
  effort (`worker-high`, `reader-xhigh`, `reviewer-max`). Pass `model`
  explicitly: an omitted one inherits a default, which is a dispatch nobody
  chose. Current releases: Fable 5.2 (`claude-fable-5-2`), Opus 5.5
  (`claude-opus-5-5`), Sonnet 5.5 (`claude-sonnet-5-5`) and Haiku 5.5
  (`claude-haiku-5-5`); model-fit refuses any other Claude release.
- **Codex.** The native spawn tool selects model and reasoning effort
  directly, so a role comes from the brief; check the live tool schema before
  dispatch. With `collaboration.spawn_agent`, an explicit override requires
  `fork_turns="none"` or a finite history count, and a full-history fork
  inherits the parent's settings. A `fork_turns="none"` brief does not carry
  the parent's conversation: before assigning a worker an operation likely to
  need sandbox escalation, check what task authorization its context will
  retain, and if that cannot be preserved, have the master launch that unit
  itself from the outset. This is a dispatch choice before any denial, not a
  route around one. Current releases: 6.2 Sol (`gpt-6.2-sol`), 6.3 Astra
  (`gpt-6.3-astra`), 6.1 Terra (`gpt-6.1-terra`) and Luna (`gpt-6-luna`).
- A reader or reviewer brief restricts the work; that alone does not establish
  a harness-enforced read-only sandbox.
- A pseudo-subagent of another vendor is a read-only reviewer or scout, never
  a rung on this ladder and never a fallback when a client is busy or out of
  quota; see [the master guide](master.md#workers) and
  [the Luna reserve guide](luna-reserve.md).

These names are a snapshot; recheck them at launch.
