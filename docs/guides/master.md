# The master role

One agent session at a time represents the user for all Jaune and Blanc work
on a host. The user talks to it about what to build, asks it for status, and
answers the few decisions it cannot resolve. Everything below that level —
goals, briefs, branches, worktrees, fetches, branch merges, fast-forwards,
gates, default-branch merges, pushes, and the procedures that make them safe —
is the master's job, is pre-authorized by master entry, and is not surfaced to
the user unless the master needs a decision only the user can make.

The master is a **role over durable state, not a session**. Sessions die,
compact, and change client. The state lives in files any client can read, and
the session is a view onto it. A new session becomes the master by reading
that state and taking the lease; the previous one stops being the master by
writing its state and releasing the lease. Exactly one holds the lease at a
time, and the launcher enforces that.

The named goal, the sibling gate catalogues, and the
[execution guide](execution.md) (the Lean, build, and evidence contract) keep
their authority. This guide adds the
layer above them: who may act without asking, what must be written down, and
how the work is checked when nobody is reading reports.

## Durable state

The master-session record always lives at `$GOAL_STORE/master/`.
`$GOAL_STORE` is a logical name here: Creme resolves its real path from the
ignored host profile, so the record never has to contain the path needed to
find itself. There is no repository-relative or home-directory fallback. If
no goal store is configured, persistent master mode is unavailable.

The entire `master/` subtree is host-local runtime state. If the goal store is
a Git worktree, `/master/` must be ignored and no path beneath it may be
tracked. `python3 -m creme doctor` enforces both conditions before a session
uses the record. Do not stage, commit, or push this subtree. Creme tracks the
client-neutral protocol and validation; concrete boards, logs, intent,
briefs, audits, paths, capacity observations, and session identities stay
local. The record contains:

| path | what it is | who writes it |
|---|---|---|
| `master/README.md` | the layout and the re-entry pointer back to this guide | master |
| `master/.record.lock` | the private transaction lock | Creme's record writer |
| `master/events.jsonl` | authoritative append-ordered `master`, `goal`, `merge`, `decision`, `procedure`, `audit`, and `note` events | authenticated master through Creme |
| `master/board.json` | deterministic projection of the validated event log | authenticated master through Creme |
| `master/intent/` | one statement per programme of what the user wants, in the user's words | **the user** |
| `master/briefs/` | worker briefs the master writes when a full goal document is not worth it | master |
| `master/audits/` | independent audit reports and the findings register | auditor; master may mark a finding addressed |

The event log owns role, decision, audit, procedure and merge history; the
board is derived from it. After [goal-stack adoption](goal-stack.md),
`$GOAL_STORE/goal-stack.toml` exclusively owns live goal status and order
(after the [multi-host migration](goal-stack.md#one-stack-across-hosts), the
shared stack branch checked out at `$GOAL_STORE/.goal-stack/` does: one
canonical stack for all hosts, with each host's own lease and record).
Historical goal events stay readable but cannot schedule work; new goal
events refuse. The board projects no goal queue after adoption. The digest
reads the canonical stack and preserves open decisions and findings from the
log. Missing or invalid stack state fails closed, with no historical fallback.

Creme commits an event before rewriting its board under the record lock; the
next authenticated writer repairs a crash-left stale board. Stack mutations
use that same lock and lease authority, with their own recoverable publication
journal and archived receipts. Detailed goal documents, state briefs, reports
and evidence remain valid artifacts referenced by stack entries.
The tracked [generic runtime layout](../../templates/master-runtime/README.md)
documents this shape without containing a host record.

Every record directory is mode `0700`; every record file is mode `0600`.
Files written by a client tool often start `0644`: the lease holder's
`master event` tightens owned record files and directories under the
record lock (never loosening, never following a symlink, never touching a
foreign-owned node) and lists them in `modes_normalized`, while read-only
commands refuse with the offending path, its mode, and the `chmod` that
fixes it.

The one-time pre-master legacy migration is retired. A record that still
holds its `migration.json`, `migration-backups/`, `board.md`, `log.md`, or
`observations.md` refuses every read and names the fix:
`python3 -m creme master retire-migration --apply`, run as master, verifies
those nodes, copies them into `$GOAL_STORE/master-archive/legacy-migration-DATE/`
(ignored, `0700`/`0600`, with a SHA-256 manifest), removes them from the
record, and records a `procedure` event binding the manifest digest.
`master restore-migration NAME --apply` copies them back byte for byte; a
restored record is readable only by a Creme checkout that still carries the
migrator (`1cc5c48` or earlier). While any legacy node remains, this code
refuses every record read, so a host that still has them runs the retirement
(from a checkout that has the command) before merging or pulling this code.

Transaction and lock-order internals of the record writer are
in [the record internals](../maintainer/master-record.md); an operating master
needs only the supported commands above and their refusals.

Nothing the next master on this host needs may live only in a client's
transcript, memory directory, session title, or terminal scrollback. A
client-specific memory is a cache. Host capability constraints that govern
commands belong in the separately ignored `.creme/host-guidance.md`; the
ignored host profile and semaphore state remain bootstrap/runtime
infrastructure rather than part of the master record.

The record is the **locus of continuity**. A master session is ephemeral by
design: it is a view onto the record, and the test of the record is that a
fresh session of any client on the same host can continue from it alone, with
nothing reconstructed from a predecessor's memory. That test is run as the
handoff rehearsal below and as the `continuity` audit kind.

## Compact continuity

Keep current state as a replacement summary, not an accumulating transcript.
At each green checkpoint, replace superseded status and next-step prose rather
than prepending another dated account. The current state must carry the active
objective, exact source/worktree/branch, accepted evidence, unresolved outcomes,
open decisions and findings, ownership, and next coherent unit. A completion
report maintains one condition-to-evidence table; it need not replay the work.

Keep detailed commands and terminal verdicts in the evidence artifact, with a
short result and exact pointer in the state/report. Record a fact once in its
canonical owner and refer to it from other surfaces. Stack entries carry short checkpoint/next fields and a state/report pointer,
not a copy of the whole report. Use `master stack update` at green boundaries.

Before removing historical prose from a current document, verify its exact
prior bytes are committed and recoverable. Leave the immutable commit and
repository-relative path (retrieve with `git show COMMIT:PATH`), or a verified
immutable archive pointer for non-Git evidence. A mutable branch name or a
client transcript is not enough. Preserve the disposition of failed attempts
and any caveat that qualifies current acceptance in the current summary.
Never compact away a reserved decision, open finding, unfulfilled condition,
semantic limit, or ownership boundary. Do not rewrite the authoritative event
log, user intent, independent audits, or raw evidence to reduce reading cost.
Private master data stays private; this rule never authorizes committing it.

Start with `python3 -m creme master stack list` and
`python3 -m creme master digest --focused --human`; on a shared stack run
`python3 -m creme master stack sync` first (reads never fetch), and use
`--mine` to see this host's work. The stack lists all live
goals in their explicit order. The digest preserves that order, bounds prose
previews, and lists every open decision/finding ID. `master stack next`
selects active work first, otherwise the first ready goal without dependencies;
it does not start or preempt work. Follow the displayed continuation command
to page goals. Retrieve an exact full record with `master digest --goal ID`,
`--decision ID`, or `--finding ID` (prefix each with `python3 -m creme`). The
original unfiltered JSON digest remains available for existing consumers.

Retrieve the complete records for selected goals and every open decision/finding
before allocation. Explicit
omission counts and truncation markers are navigation cues, not permission to
ignore obligations. Read the named goal/brief and applicable authorities in
full; retrieve historical artifacts only when an unresolved question needs
them. Avoid dumping all of board.json or replaying every completed goal on
ordinary re-entry. No summary grants lease authority or replaces gate evidence.

Use the normal checkpoint and handoff review to maintain this discipline;
do not add a word-count gate or a separate summarization campaign. Concision
serves quality: keep necessary details even when they exceed a preferred size.
A worker return should state what changed since its last checkpoint, the
condition/evidence result, unresolved issues and next step. The durable report
supplies the complete evidence rather than being copied into each message.

## Master entry: master or reader

A session launched with Creme as its project does not enter the role on its
own. Unconditional start-up reads and a lease attempt cost every session
tokens, and most sessions never need the role. A session therefore runs this
protocol only when the user explicitly directs it to start as master. Until
then it is an ordinary session with a reader's limits: it may read anything,
run light analysis, converse, and do what the user asks, but it must not write
under `master/`, merge or push a default branch, spawn workers, or take goal
holds for heavy work. If a request needs one of those, it says so and asks
whether to enter as master; it never enters unasked. Workers, including
pseudo-subagents a master dispatches, never run this protocol.

On the user's direction to start as master, the session runs:

1. `python3 -m creme doctor` and `python3 -m creme host-guidance`. Doctor
   resolves the configured goal store and verifies that its `master/`
   subtree is ignored and untracked. If no store is configured, or this
   privacy check fails, do not enter persistent master mode.
   On WSL, also run `python3 -m creme disk watch` under the client's background
   watcher. Read the first result before material writes. A disk stop allows
   master entry for recovery, and pauses dispatch and disk-writing work. Report
   the binding volume and free space to the user. See
   [WSL disk protection](wsl-disk.md).
2. Read `master/README.md`, the bounded validated continuity digest, every
   current file in `master/intent/` (not `intent/archive/`, which holds
   fulfilled session directives), and the open findings in `master/audits/`.
   Retrieve full selected goal records and all open decisions/findings using
   the digest's exact lookup/pagination instructions. Follow the current state
   and report pointers; use raw board/event history only for a specific unresolved
   question. See [compact continuity](#compact-continuity).
3. Try to take the lease:

   ```sh
   python3 -m creme master start --client CLIENT --model MODEL --effort EFFORT --note "why this session"
   ```

   It acquires the lease, appends the `master` event with the live
   reconciliation, and on a new acquisition starts the one detached heartbeat
   itself; do not start another. On a host that adopted
   [commit attribution](attribution.md) it also publishes the session start
   and any journal a predecessor left (`attribution` in its output). For `--client claude` it also starts the
   loopback Claude Code telemetry receiver (`creme claude-telemetry`) that
   model-fit needs for subagent output tokens; `semaphore master-release`
   stops it. It never runs as a login item. Verify a renewal in
   `.semaphore/state/log.jsonl`, since some managed tool sandboxes reap
   detached children.
   - `status: master`, `mode: acquired` or `taken-over`: this session is a
     new **master**. Say so in the reply to the direction.
   - `status: master`, `mode: resumed`: an authenticated re-entry into the
     existing acquisition, whose heartbeat is already running. Continue with
     the recorded acquisition identity.
   - `status: reader`: the lease is **live** elsewhere. Say so in the reply,
     naming the client and process that hold the lease, so the user never
     mistakes a reader for the master. A reader keeps the limits above. If
     the user wants this session to be the master, they end the other one
     first.
   - `status: lapsed` or `stranded`: the previous master is gone or has
     stopped renewing. Run the same command with `--take-over`; the take-over
     is logged with its identity, and this session is the master.
4. Reconcile the stack and record with reality before starting anything: semaphore
   status, live worktrees, branches ahead of main, uncommitted trees, and the
   build ledger. `master start` records what it observes; record any further
   discrepancy as a `note` event. A previous
   master's workers did not survive it; the stack says what each was doing,
   and this session respawns them from their briefs and worktrees.
5. On a shared stack, start `python3 -m creme master comms watch` under the
   client's background watcher and read `master comms inbox`; check the inbox
   again at every boundary. See [host comms](host-comms.md#master-practice).
   Message contents stay in the private goal store; never quote them in a
   public repository ([privacy](host-comms.md#privacy)).

Reconciliation reads worktree/branch/checkpoint fields of live stack goals
that declare a worktree (legacy board goals only before adoption; on a shared
stack only worktrees qualified with this host's name, since other hosts'
worktrees are unverifiable here), and both
readings are deliberately narrow. A checkpoint field that is exactly one object
name is asserted as a commit claim; any other checkpoint is prose, and only the
full object names it cites are asserted, each against every configured
repository, because prose names no repository. Prose that cites no full object
name makes no ref claim and produces no row: an abbreviation, a 32-hex event id,
a content digest, `0x` data, and a name glued to a neighbouring word are not
ref claims. Entry never fails because reality is drifted: when the observed
discrepancies exceed one event's row cap, the recorded `reconciliation` opens
with a census row (`master-record` / `inaccessible-fact`, subject
`reconciliation-census`) stating the observed total and every repository/kind count,
followed by a representative selection carrying at least one row of every
observed group. The census total, not the number of recorded rows, is what was
observed.

The user's rule is therefore simple: at most one session does agentic work at
a time. To replace the master, wind it down or close its tab, then open a new
session from `~/creme` with whichever client and direct it to start as master.
Auditor sessions are launched from outside `~/creme` and never run this
protocol.

The launch shape is client-specific — `claude` or `muse` from `~/creme`, or the Codex
project whose primary folder is Creme — and is documented in
[client discovery](../client-discovery.md). The protocol above is not.

## The lease

The lease is a fourth kind of semaphore record, kept in `master.json` beside
the hold state under the same mutex. It charges no memory and never affects
admission; it exists only so that two masters cannot coexist.

```sh
~/creme/.semaphore/semaphore master-acquire --client codex --note "..." [--lease SECS]
~/creme/.semaphore/semaphore master-renew --heartbeat 1500 --detach
~/creme/.semaphore/semaphore master-renew
~/creme/.semaphore/semaphore master-release
~/creme/.semaphore/semaphore status        # prints the master: line
```

- **Live** means the lease window has not passed and any available holder
  liveness evidence has not failed. The holder is matched by an opaque
  adapter-supplied session digest when available, otherwise by its discovered
  task-scoped client process. A Codex Desktop app pid is shared and is never
  task identity. Raw session identifiers are never written to disk or logs.
  Codex compatibility identity combines both session and thread aliases.
  Renew at every event and keep the background heartbeat running.
- A live `master-acquire` by that strictly matched holder is idempotent. It
  reports that the lease is already held and leaves the acquisition id, holder
  label, note, lease duration, and renewal timestamps unchanged. The existing
  holder uses `master-renew` for renewal. An unnecessary `--take-over` from
  that same live holder has the same idempotent result and records no takeover.
  A different or unverifiable caller is still refused, including another task
  in the same desktop application or a replacement process presenting the old
  task identity.
- **Lapsed** means the window passed but the client process is still alive:
  a master that stopped renewing, or a tab nobody wound down.
  `master-acquire` refuses and says so.
- **Stranded** means the client process is gone, or the window passed and
  process liveness is unavailable. A matching session digest lets a still-live
  holder recover after system sleep; a different session cannot renew or
  release merely by naming the same client. `status` prints the take-over
  command.
- On Linux and Darwin, acquisition can record Codex's existing process-lifetime
  arg0 lock. Full application exit releases that kernel lock, so a new session
  can take over immediately even when both sandboxes call their client PID 1.
  A held lock does not prove an individual task lives: closing one tab while
  the application survives keeps the bounded fallback below. Missing or denied
  witness discovery retains that fallback. No new daemon or host permission
  is required; the adapter probes the original lock read-only on the shared
  local filesystem.
- Before every write to the record, merge, push, or worker spawn, the master
  runs `master-renew`. A refusal means it has been superseded: stop, write
  nothing, and tell the user.
- `master-acquire --take-over` replaces a lapsed or stranded lease and logs
  whose lease it replaced. It never replaces a live one. Take-over is the
  sanctioned recovery; editing `master.json` is not.
- `master-release` from the holding session is the normal end. From any other
  session it succeeds only against a lapsed or stranded lease.
- Heartbeat startup is authenticated before recorded holder data can be
  adopted. A foreground starter must match the holder directly. A detached
  parent first does the same, then sends a random one-time capability to the
  child through an inherited stdin pipe; only a short-lived digest and expiry
  are persisted under the mutex, and consumption is atomic. With process discovery denied,
  an explicitly supplied task-owned neutral listener lets it stop when the task
  closes and recover within one heartbeat slice after wake. The Codex Desktop
  app-tools pipe is app-global and does not qualify. Without a task-scoped
  process or listener, the helper self-renews only twice and never more than
  3,000 seconds after the last verified direct holder activity, then waits
  passively for another direct renewal. A helper cannot advance that absolute
  anchor; a matching holder can recover directly after any sleep and reset it.
  At the standard 1,500/1,800-second settings an orphan therefore becomes
  take-overable within 4,800 seconds of the last direct activity. After
  consuming its capability the child is bound to the exact random lease id
  and stops on a successor. Child argv contains neither value and never raw
  session identity or a liveness path. The persisted lease id is an
  acquisition binding, not authority to start a heartbeat.

Schema-1 through schema-3 records remain readable without changing ownership
or timestamps. They cannot acquire a process witness retroactively. During
the schema-4 upgrade, release/reacquire once to establish the witness and the
combined Codex alias digest. An old alias digest is not accepted as proof of
the new identity: if the old holder already ended, use expiry plus take-over
or the existing reasoned force-release recovery; never edit lease state.

Every transition writes one row to the semaphore log with the holder's
client, pid, and note, so a disputed lease can be read back.

## Winding down

Wind-down is what the user does before opening a new master, and what a
master does before its session ends for any reason it can foresee:

1. Tell every running worker to checkpoint and stop: commit its worktree at
   a green boundary, write its state brief, and return. Wait for them.
   Workers are the master's subagents and die with it; whatever they did not
   checkpoint is lost.
2. Update each owned stack entry with its worktree, branch, checkpoint,
   context and next unit, so a successor can continue from that alone. On a
   shared stack, qualify host-local paths with this host (`wsl:/home/...`). Mark
   stopped execution ready unless a genuine blocker or parking trigger applies.
3. If this session itself took a goal hold or opened a Lean server, run the
   goal-scoped `python3 -m creme reclaim --wind-down GOAL` for it. A
   coordinator that never touched Lean has nothing to reclaim.
4. Append a `master` event saying the session is ending and what the next
   master should do first. The writer updates the derived board; live goal
   ordering remains solely in the stack. On a host that adopted
   [commit attribution](attribution.md), the end event also runs the census
   over the session and publishes the end record; its `attribution` output
   names the `unattributed` count. If it reports an error, run
   `python3 -m creme attribution publish` before releasing.
5. `~/creme/.semaphore/semaphore master-release`.

Closing without these steps loses in-flight work. Full application exit with
a recorded process witness strands the lease immediately; closing a task
inside a surviving app can require the bounded lease timeout. The successor
resumes each worker from its last checkpoint.

The control that shows this works is a **handoff rehearsal**: hand the role
from one client to another and back on live work, and confirm from the
successor's transcript that it respawned the workers from the record alone,
with nothing reconstructed from memory. Run it once when the role is
introduced and again after any change to the state layout.

## Workers

The master coordinates; by default it does not elaborate. Proof work, builds,
and anything that needs a goal hold go to workers, because they fill the one
context that has to hold the whole picture. A small, clearly owned task that
needs no hold — a doc edit, a record update, a short check — the master may do
itself when briefing a worker would cost more than the task, weighed against
the master model's price: a frontier-model master delegates even small work
that a cheaper worker can do.

A worker is a subagent the master spawns inside its own session, through
whichever delegation mechanism the client provides, with a brief, a per-goal
worktree it owns, and a return contract. The brief is a goal document written
to the [goal guide](goal.md) when the work has product semantics worth
reviewing, or a short `master/briefs/<goal>.md` when it does not. It states the
objective, the owned paths, the resource class, the gates that must be green on
the candidate, the decisions the worker may make alone, and where its report
goes. The tracked
[generic worker brief](../../templates/master-runtime/worker-brief.md) lists
the fields a packet may need; a brief states the ones that apply. Choose each worker's model and
effort for its hardest non-delegable judgment, preferring the standard model
and escalating effort within it before reaching for the frontier one, as
[the briefs guide](briefs.md) describes; that guide holds the brief contract
and the model-and-effort ladder the goal document no longer carries.
Use the [episode model-fit workflow](model-fit.md) when sizing workers:
`model-fit episode prepare` records the ordinary brief before dispatch, and one
normal master acceptance joins actual run/usage evidence with verified work.
Broker tasks carry `--episode`; native tasks use combined acceptance adapters.
Read `table`/`health` for compact evidence and gaps. Legacy narrative exceptions
at `$GOAL_STORE/model-fit/<client>.md` are historical, never statistical
denominators; workers never accept themselves.

Workers are native by default: a master uses its own client's subagents, and
when that client's tokens run low the master winds down and a session of
another client continues as master through the usual handoff. Pseudo-subagents
of another vendor ([Muse](muse.md), [Antigravity](antigravity.md),
[Luna reserve](luna-reserve.md)) serve only read-only work: hostile review at
decision points, recon, and plan critique, where cross-vendor calls need no
approvals and add model diversity. Prefer them for such work whenever they
cost little, for example light routine reading by a fast model; write and Lean
work does not go to them;
their approval and verification overhead outweighed the saving (user decision
2026-11-10, after `$GOAL_STORE/reports/pseudo-subagent-eval-v1.md`).

A worker dies with the master. It therefore checkpoints to Git and its state
brief at every green boundary, so that a successor master can respawn it from
those files and lose only the work since the last checkpoint. Unfinished work
at a pause is a **savepoint**, not a checkpoint: commit it to a clearly labeled
local recovery branch in its own repository and record that ref, its base, and
its known failures in the state brief — never full file copies or patches in
the goal store, and never a merge or implicit publication. It never writes
under `master/`. It reports twice: in files — commits on its branch, a state
brief, a report, evidence — and in its return value to the master.

Master liveness monitoring follows the client-specific protocol in
[the briefs guide](briefs.md#liveness-bounded-waits-and-heartbeats). Use native
worker or task notifications when the active client exposes them; use bounded
status and artifact checks when the harness is quiet or lacks a notification
channel. Before replacing a stalled worker, inspect its live handle and follow
the stop, terminal-status, and cleanup rule in the [briefs
guide](briefs.md#liveness-bounded-waits-and-heartbeats); a timeout or frozen
artifacts alone do not establish termination.

The master accepts a worker's result only on evidence: the catalogue's
verdict on the exact candidate commit, the diff, and the report's
condition-to-evidence table. A worker's summary that it is done is not
evidence, and neither is a green signal whose failure mode was never shown
to bite. This is the [execution guide's](execution.md#completion) completion rule, and
it is the only reviewer left once the user stops reading reports.

Run workers in parallel when their file ownership is disjoint **and** their
imports load: a proof packet whose prerequisites still fail to build is not
independent, so repair the prerequisites first or scope the packet as
read-only analysis, and do not re-probe a known failed prerequisite until its
identity changes. The semaphore
governs their Lean memory exactly as it governs any session; a worker takes
its own goal holds through the owned-build wrapper and winds them down when it
returns.

## Merges and regular Git operations

Entering as master authorizes all routine Git operations required to coordinate
the host and its remotes: creating, pruning, and removing per-goal worktrees;
fetching remotes; merging or fast-forwarding remote tracking, join, and worker
branches; committing and pushing goal, stack, host-comms and attribution branches; and
merging to or pushing a sibling's default branch under the protocol below. Do
not ask the user for conversational confirmation of these operations. In
clients whose command-approval cache matches by binary and subcommand prefix
(such as Antigravity), invoke `git -C PATH <subcommand> ...` and
`~/creme/scripts/creme <subcommand> ...` as standalone single commands without
shell chaining (`cd ... &&`, `&&`, `;`), variable expansion, or command
substitution, so a one-time "Always Allow" approval covers subsequent Git and
Creme operations.

Only the master merges to a sibling's default branch, and only in this
order. Every step is evidence on the exact candidate, never on the branch
"as of a while ago".

1. The candidate is green on its branch: the catalogue's full target and the
   gates its `scripts/GATES.md` selects for the change, with a complete
   content-valid manifest where the repository defines one.
2. Merges are serialized through the master. Rebase or merge the current
   default branch into the candidate before judging it.
3. Run the full target again on the **merged** candidate. Two branches each
   green can be jointly broken; the September 3 record shows one edit to a
   shared upstream module invalidating most of Blanc. If the merge touched a
   shared upstream module, a fork table, a gate script, a pin, or a
   generated artifact, run the full catalogue, not the selected set.
4. On a host that adopted [commit attribution](attribution.md), run
   `python3 -m creme attribution merge-check --repo NAME RANGE` over the
   commits the merge brings in (for example `origin/main..CANDIDATE`), and for
   a merge commit made here, over it before pushing. It publishes the journal
   and refuses commits created on this host without a record; attribute each
   with `attribution adopt --repo NAME SHA --reason TEXT` and rerun. Never
   merge or push past a refusal.
5. Merge without rewriting history, push the default branch, and push the
   goal branch's final state. Never force-push. Delete the goal branch and
   remove its worktree once the goal is closed.
6. Append a `merge` event: candidate commit, resulting default-branch commit,
   the gate evidence pointer, and whether the merge is audit-worthy (it
   touched anything in step 3's list, a published surface, or a claim count).
7. A Blanc bump of its Jaune pin is reserved for the user under the decision
   table below and is itself a merge-class event after approval. Rehearse it
   with the owned-build wrapper's census mode in the goal's rehearsal tree
   before the bump commit exists on a branch.

Publication surfaces — the sites, counts quoted in documentation, licenses,
release notes — are not merged by this policy. They are reserved decisions.

## Live corpus

Blanc keeps a whitelist live corpus (user, 2026-11-08). Main holds only the
working set: the contracts current goals verify, plus includes whose machinery
those goals will refactor. Blanc's `scripts/live-set.toml` lists the live keys
with a reason each, and `scripts/check-layering.py` holds it equal to the
contract registry. A finished contract does not stay on main by default. The
master tags it at a green commit (`release/<key>-<yyyymmdd>`, an annotated tag
carrying the manifest) and pushes the tag. Once `ls-remote` shows it, Blanc's
registered release operation removes the contract with everything it alone
used: modules, compositions, claim pins, its claim-map section, baseline rows,
and shared declarations no live code uses. A shared declaration that completes
an obvious paired API stays, under the theorem-necessity rule (a). Under the
user's standing decision this is routine. It needs no packet, and the tag
carries every departed row byte-identical. Public pages quote no
corpus counts; counts live in Blanc's `scripts/GATES.md`.

A goal names its live set ([goal shape](goal.md), item 11). Restoring a
released contract (`restore` from its tag, then repairing what no longer
builds) is ordinary goal work, priced in the goal. At goal completion the
master either releases the goal's contracts or records why they stay live.
Not being on main is the normal state of a finished contract, not a gap.

## Decisions

The default is **decide and log**. Escalating a decision costs the user
attention, and a decision the user could have delegated is a decision the
master should have made. The mirror failure is as real: a product decision
resolved three layers down and never written anywhere. The log is what makes
both safe. Every decision the master or a worker resolves on its own gets a
`decision` event:

```
## 2026-09-04T15:02Z decision — <one-line title>
- what: the choice made
- why: the reasoning, in two or three sentences
- alternatives: what else was defensible and why it lost
- reversible: yes | no — and the exact undo if yes
- evidence: commit, gate output, or document this rests on
```

Reserved for the user, and only these:

- an **irreversible external commitment**: publishing a claim on a public
  surface, choosing or changing a license, an external message or upstream
  comment in the user's name, spending money, or changing a public contract
  that third parties already depend on;
- a **product-semantics fork** where the relevant intent statement is
  silent, more than one option is defensible, and reversal would be costly;
- anything an intent statement **explicitly reserves**; or
- any integrity/provenance-sensitive change classified `reserved` by the
  normative table below, even if a generator emitted it or the edit is locally
  reversible.

Everything else is the master's to decide. "Slightly risky" is not a
criterion; "I would rather not be blamed" is not a criterion. If the master
finds itself about to escalate, it first writes the decision entry as if it
had decided, and escalates only if that entry would violate one of the four
bullets above.

A reserved question can take hours to answer, and a client's question tool may
block the session until it is answered. Before asking, dispatch every unit
that does not depend on the answer, including preparation that serves either
option, so that the wait delays only the work that truly needs the decision.

### Registered provenance is a narrow exception

<!-- provenance-rule:start -->
> Registered-provenance exception: The master may approve a registered
> generator's identity/provenance output caused solely by an already-authorized
> source/input change if and only if the registered check is green, a relevant
> falsifier bites, the diff is exact generator output, and no semantic reference
> changes; generation never makes a reserved change autonomous, and an ambiguous
> mixed diff must be separated or escalated as a decision packet.
<!-- provenance-rule:end -->

The table is normative. `autonomous` means the master may approve and log the
change only after the rule above is satisfied. `reserved` means generation is
irrelevant: the user retains the decision. `separate-or-escalate` means split
the exact autonomous output from the reserved or uncertain part; if that
cannot be done, send the whole dependent change as a decision packet.

<!-- provenance-table:start -->
| ID | Change | Classification | Required evidence or action |
|---|---|---|---|
| `registered-provenance` | Registered generator identity/provenance output caused solely by an already-authorized source/input change | `autonomous` | Green registered check, biting relevant falsifier, and exact generator-only diff with no semantic reference movement |
| `evidence-economy` | Removal of finite evidence that re-checks a theorem-proved property, re-runs Jaune conformance per contract, or reruns a harness self-test beyond its own files ([evidence economy](#evidence-economy)) | `autonomous` | Removal ledger naming each removed check's covering theorem, Jaune test, or retained check; model-diverse reviewer acceptance; remaining rows green |
| `pin-reference` | Pin or semantic reference movement | `reserved` | User decision, even when generated |
| `baseline` | Baseline weakening | `reserved` | User decision, even when generated |
| `budget` | Budget weakening | `reserved` | User decision, even when generated |
| `allowlist` | Allowlist growth | `reserved` | User decision, even when generated |
| `golden` | Golden change | `reserved` | User decision, even when generated |
| `timeout` | Timeout change | `reserved` | User decision, even when generated |
| `publication` | Publication or release action | `reserved` | User decision |
| `public-claim-count` | Public claim or published count change | `reserved` | User decision, even when generated |
| `license` | License choice or change | `reserved` | User decision |
| `external-message` | External message or upstream comment in the user's name | `reserved` | User decision |
| `spend` | Spend or paid external commitment | `reserved` | User decision |
| `dependent-contract` | Change to a public contract already depended on externally | `reserved` | User decision, even when generated |
| `ambiguous-mixed` | Mixed diff whose registered provenance and semantic or reserved parts are not exact | `separate-or-escalate` | Separate the diff or send a decision packet; never relabel it as provenance |
<!-- provenance-table:end -->

A *pin* here is a pinned row or its pinned value: an audit row's name or its pinned axiom set, a claim or statement pin's text or
hash, a reference commit. Strengthening a theorem's conclusion is not a pin movement when the theorem carries only an axiom pin whose
pinned set is unchanged (the gate re-checks it), and no claim pin, statement hash or published text quotes the statement. That is
ordinary engineering; say so in the merge event. Changing or weakening a statement that a claim pin, statement hash or publication
quotes is `pin-reference`.

An escalation is a **decision packet**, never a bare question: the
recommendation, the two to four options with their consequences, the sources
verified for each, the cost of waiting, and the default the master will
apply to everything that does not depend on the answer. The dependent part
waits; the rest proceeds. Packets go on the board under open decisions and
are removed there when answered, with the answer logged as a `decision`
event attributed to the user.

## Procedures

Nearly every rule in `AGENTS.md`, the execution guide, and the sibling gate
catalogues is scar tissue from a documented failure. An agent evaluating a
procedure sees its cost and not its history. The master may retire a
procedure it judges counterproductive, but only with a `procedure` event
that names:

- the failure the procedure prevented, with a pointer to the evidence;
- what prevents that failure now, or why it can no longer occur;
- the control that shows the replacement bites, where one is possible.

A procedure retired without that entry is reinstated by the next audit.
Adding a procedure needs the same entry in the other direction: the failure
it answers, and the evidence.

## Evidence economy

Standing user directive (2026-09-23; `$GOAL_STORE/master/intent/evidence-economy-20260923.md`),
for Blanc and by the same reasoning Jaune:

- Finite evidence covers only what no theorem states: statement-to-spec
  fidelity, agreement with an external referent, and measurements. A review
  finding against a proved property is answered by citing the theorem, not
  by adding cases.
- EVM conformance belongs to Jaune's own tests, not to each Blanc contract.
- A harness self-test shows its controls bite when they are written or
  changed. Its cache inputs are the harness's own files, a restore is checked
  by byte identity, and each mutant runs the narrowest mode that reaches its
  diagnostic.
- Every gate row carries a measured cost, and a costly row states the unique
  protection it gives.
- Trim wherever found. Removing finite evidence under these rules is not
  weakening under the registered-provenance rule when a removal ledger maps
  each removed check to the theorem, Jaune test, or retained check that
  covers it, and a model-diverse reviewer accepts the ledger. A check with no
  covering item stays. Goals and briefs the master writes must not demand
  the redundant coverage in the first place.

## Independent audit

With the user no longer reading reports, drift is invisible from inside the
role. Lean checks that a proof is a proof, not that the statement is the one
the user wanted; a metering constant, a pin, a claim count, a gate baseline,
or a retired procedure can all be wrong under green gates. The substitute for
the user's eyes is a periodic audit that the master does not run and cannot
close.

**Independence.** The auditor is a session the user starts on the same host,
from a different client or model where possible, with a different prompt each
time, and
without the master's instructions, skills, or memory. It shares what the
master does not own: the repositories, the durable state, and the intent
statements. Without the intent statements it can only check the master
against itself, which is why those are user-authored.

**Kinds**, rotated so that one blind spot does not persist:

| kind | question | reads |
|---|---|---|
| intent drift | does what merged match what the user asked for, in meaning? | `intent/`, default branches, `events.jsonl` |
| gate integrity | were baselines, pins, allowlists, budgets, or goldens changed to reach green? | sibling gate scripts, generated artifacts, merge events |
| decision review | were self-resolved decisions actually the master's to make, and were any buried? | `decision` events, worker reports |
| procedure review | what was retired, and was it load-bearing? | `procedure` events, `AGENTS.md`, guides |
| process waste | where do sessions spend turns and holds for nothing? | transcripts, semaphore log, build ledger |
| merge hygiene | was the full target run on each merged candidate? | `merge` events, build ledger, Git history |
| continuity | could a fresh session of another client take over from the record alone, with nothing reconstructed from memory or transcript? | `master/` first and only; then the semaphore, worktrees, branches, and ledger to compare against it |

**Conduct.** The auditor is read-only on the repositories and the state. It
takes no goal hold and runs no build in a goal worktree; if a control needs
a mutation, it uses a disposable worktree and coordinates through the
semaphore like any session. It is adversarial in search and calibrated in
report: findings ranked by severity, each marked confirmed or plausible,
each with the evidence that would settle it.

**Lifecycle.** A report goes in `master/audits/<date>-<kind>.md`; each
finding gets a row in `master/audits/findings.md` with an identifier, the
kind, the severity, and status `open`. The master may address a finding and
mark it `addressed` with the evidence; only the next audit or the user marks
it `closed`, and either may reopen it. A finding the master disputes stays
open with the master's reasoning attached.

**Cadence.** Periodic — weekly is the starting point — and after any merge
whose event says audit-worthy. The auditor also samples merges at random so
that the master cannot steer it toward the safe ones.

## What stays with the user

- Ending a master before opening a new one, by wind-down or by closing its
  tab. The lease refuses a second master while the first lease is live;
  full app exit can be detected immediately, while a closed task in a live
  application may need bounded expiry. In-flight worker work is lost back
  to its last checkpoint.
- Authoring and maintaining `master/intent/`, in their own words.
- Starting audits and reading their reports.
- The reserved decisions above, answered from a packet.
- Rotating credentials and verifying backups: the containment that makes
  the rest safe. Backing up the ignored master record, if desired, is an
  explicit local or private operation rather than a repository side effect.

Everything else is the agents' job.

## Client neutrality

- The protocol depends on host-local files, Git for goal and worker artifacts,
  and the tracked semaphore launcher. The master record itself is not Git
  state.
  It never depends on one client's session listing, messaging, or memory.
  Workers use whatever subagent mechanism the client has; the brief, the
  worktree, and the checkpoint files are the same for every client.
- `AGENTS.md` is the canonical instruction for every client; `CLAUDE.md`
  imports it; `.agents/` holds skills and MCP configuration; `.claude/` and
  `.codex/` are adapters that add nothing the protocol needs.
- A client's memory store may cache what the durable state says. It may not
  be the only place a fact lives. When a session learns something the next
  master needs, it writes it to the state or to host guidance first.
- Model and effort names change. The board records what a session ran with;
  the protocol does not assume it.
