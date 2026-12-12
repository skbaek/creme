# Master record internals

Maintainer reference for Creme's master-record writer. An operating master does
not need this to use the record; it is here for changing or debugging
`creme/master_runtime.py`, `creme/master_operations.py`, and
`creme/master_retire.py`. The operating contract is in
[the master guide](../guides/master.md#durable-state).

During one authorized publication, the writer may also create one empty
private `.record-transaction-v1.*` description and one matching
`*.record-tmp` file. The atomically created description binds the operation,
nonce, source-log digest, target-log digest, and target-board digest. Readers
wait for an active writer, validate a crash-left description against the
authoritative log, and render the resulting projection without changing any
byte. Only a renewed writer holding the record lock removes a verified
interrupted publication. A temporary-looking name without the exact
description and source/target relationship is unknown data and causes
refusal; neither description nor digest grants lease authority.

The writer first renews before waiting on private serialization. Once it
holds the record lock, it enters a semaphore-owned authority transaction that
authenticates and renews the same lease while retaining the public lease mutex
through recovery and publication. Release or succession therefore completes
before that transaction and makes it refuse without a core write, or waits
until the authorized transaction finishes. The cross-subsystem lock order is
always private record serialization followed by the semaphore mutex.

The pre-master legacy migrator (`creme/master_migrate.py`, last carried by
Creme `1cc5c48`) is retired. The layout refuses its retained root nodes with a
pointer to `master retire-migration`. Retirement takes the renewed lease and
the exclusive record lock, re-checks the migration's own seals (complete
report, backup manifest digest, every backup file, retained root files equal
to their originals), reads the structured record with only those nodes
admitted, copies them to a staging directory beside the archive, verifies the
staging copy against its canonical manifest, renames it into place, and only
then removes the nodes, `migration.json` last. A retry after a crash resumes
from the verified archive; the `procedure` event is appended once, keyed by
the manifest digest. Restore verifies the archive, copies with `O_EXCL`, and
leaves the archive in place.

The sections below were moved verbatim from the master guide on 2026-12-12;
the guide keeps only what an operating master acts on.

## Event and board publication order

Creme commits an event before rewriting its board under the record lock; the
next authenticated writer repairs a crash-left stale board. Stack mutations
use that same lock and lease authority, with their own recoverable publication
journal and archived receipts.

## Retired legacy migration: operating summary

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

## Reconciliation readings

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

## Lease internals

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
