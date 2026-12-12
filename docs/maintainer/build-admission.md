# Build admission and ledger internals

Maintainer reference for Creme's semaphore, owned-build wrapper, and build
ledger (`creme/semaphore.py`, `creme/build_ownership.py`). An agent running a
build or gate does not need this: the tools enforce it, and the operating
contract is [the execution guide](../guides/execution.md). Moved here verbatim
from that guide on 2026-09-23 (goal `creme-execution-guide-cut-20260923`).

Observed behaviour as of that date: in the first Phase B gate catalogue after
launch-and-watch merged (Creme 9a39ebe), every gate row took its own soft hold
at a 3–8 GiB need and was admitted at about 79% free, one row took an
exclusive hard hold, one `--wait` build was admitted after 0 s at a 3.56 GiB
need, and fresh builds took no hold. No `LIGHT_ONLY`, `WAIT_TIMEOUT`, drain,
or retraction occurred; the only retraction rows in the live log that day came
from unit tests.

## Launch and watch: what "currently fit" means

Admission refuses only the obviously infeasible; a watchdog answers the rest
while the build runs (decision launch-and-watch-admission-20260923).

```
need      = the unit's best peak evidence, no margin:
            own measured peak -> recorded floors -> an unproven default
it fits when   need + needs already admitted <= available - 2 GiB floor
NEVER_FITS when need > physical RAM - 2 GiB floor
at most one unproven unit (a default, not evidence) runs at a time
```

"Available" is the platform adapter's figure. On macOS it is
`memory_pressure`'s free percentage, which counts memory the compressor could
reclaim as available and barely moves while a build allocates. Concurrent
admitted needs are counted in full even though part of them is already out of
"available" (conservative). There is no multiplier, no estimate margin, and no
reserve: on this 24 GiB host a measured 14.8 GiB build is admitted whenever
16.8 GiB is available.

While Lake runs, the owned-build wrapper samples the host about once a
second, at two levels. At the **drain** level — the swap/compressor pressure
cause, or available memory below the floor — it reclaims the goal's own
language-server workers idle for two minutes or more, in the background, and
nothing more; admission already refuses new heavy work there. Only a
**retraction** signal stops a build: the kernel's VM pressure level at warning
or worse (`kern.memorystatus_vm_pressure_level` >= 2, macOS) held for 10 s,
swap in use rising by 1 GiB within 10 s, or on Linux `MemAvailable` below the
floor or PSI memory "full" avg10 at 10% or more. On macOS the live retraction
signals are therefore the kernel level and swap growth; the free percentage
never gets there first. A build that has already exited is never retracted.
If a retraction signal persists three seconds, the youngest
unproven admitted build retracts — its process group is terminated through
the normal interruption path — and if it persists, older builds follow,
youngest first, five seconds apart. A retracted build exits **75** with JSON
`"status": "RETRACTED"`, a `hint`, and a ledger row (`outcome: retracted`)
whose observed peak floors the retry: the in-flight modules' own peaks when
the sampler saw them, otherwise the whole run's peak as a floor for any stale
set that still contains every unfinished module, so a plain `--wait` retry is
never priced as before. `--walk` builds batches of same-height stale modules
(at most `max_build_threads x walk_batch_factor` per unit, each an ordinary owned
build priced on its own stale set; a module priced only by a failed-attempt floor
or left unfinished by a retraction is a unit of its own). A batch that is refused
with a walk trigger or retracted is halved down to one module; a single module is
re-queued once at that peak and the walk stops if it retracts again. Holds taken with `adaptive-acquire`
(language-server loops, gate runners) are admitted by the same arithmetic and
keep the renewal verdicts of the execution guide; they are never retracted.

Before it blocks, a `--wait` prints its own arithmetic, says where the need
came from, and says what would fit if this one does not:

```
fit: need 10.2 GiB + admitted 4.0 GiB + floor 2.0 GiB = 16.2 GiB; 15.4 GiB available now (64% free) -> does not fit now
fit: at this instant a need of at most 9.4 GiB would fit; a larger one is queued in arrival order but passed over by every request that fits
fit: need 10.2 GiB is derived, not explicit (derived: broader rebuild: …)
```

## Status-line attribution

`IDLE_HOLD` counts a holder idle when no `lake` or `lean` process has worked
for two minutes, among the holder's own children or inside the goal's
worktrees. A process is `lake` or `lean` by its
executable — the basename, or an elan toolchain path — never because the word
`lean` occurs in its name: a macOS daemon called `CleanupPreparePathService`
once suppressed the signal host-wide for a whole window. When a `lake`/`lean`
process cannot be placed, the line says `ATTRIBUTION_UNAVAILABLE`, no hold is
called idle, and one `attribution` row in `.semaphore/state/log.jsonl` names
the process and the cause, with an `ATTRIBUTION_RESTORED` row when it clears;
the same cause is logged once, not once per `status`.

Ownership is the goal worktree. Under the master model every worker session
is a subagent of one client process, so a client pid names everyone on the
host and therefore no one. `IDLE_HOLD` places a process by its working
directory under the goal's `.worktrees/GOAL` (and its `-control`,
`-mutation`, `-rehearsal` trees); `IDLE_WORKERS` names each idle worker's
owner as `goal GOAL` by the same rule; and a `LIGHT_ONLY` refusal for headroom
names that memory and its owner. Reclaim your own with
`python3 -m creme reclaim --idle-workers MIN --goal GOAL`, which signals only
workers working inside that goal's worktrees and reports every other one
with the command its owner should run; without `--goal` a worker inside any
goal worktree is reported, never signalled.

## Pressure signals

Pressure is not only the free percentage. On macOS nearly exhausted swap or a
saturated compressor (`memory_pressure_cause`, see the capability contract)
refuses new heavy work, drains renewals, and turns the build watchdog red even
when the aggregate probe reads healthy; refusals and `status` say
`swap/compressor pressure` with the numbers.
Separately, `status`, `renew`, and headroom refusals list every `lean --worker`
or `lean --server` whose physical footprint (compressed pages included, not
RSS) is 8 GiB or more as `HEAVY_LEAN_WORKER`, with its pid, owning goal (from
its working directory, else its document URI), and whether a hold covers it;
at most one `worker_pressure` row per five minutes goes to the semaphore log.
This is a report only: nothing is signalled. A language server is never
admitted by the semaphore, so a heavy worker named there is its owner's to
checkpoint and wind down.

On limited hosts, adaptive admission uses one hard heavy operation at a time
and asks for frequent checkpoints. Missing full telemetry is not a pressure
signal, and the aggregate headroom probe is intentionally independent of
process discovery. Missing headroom forces serialization rather than an
optimistic soft hold. Never edit semaphore state or use a bare process kill.

## Wind-down transaction

Wind-down resolves the goal's real Jaune/Blanc `.worktrees/GOAL` roots from the
validated host layout and holds the semaphore mutex across its full
transaction. Other labels may remain: the adapter samples the current working
directory of every same-client Lean candidate and signals only processes inside
the caller's resolved goal worktrees. Processes in another goal worktree remain
foreign and their holds are untouched. If any same-client candidate's working
directory is uninspectable, no process is signalled. Wind-down performs
ordinary reclamation, never hard-pressure reclamation; verifies with a fresh
goal-scoped dry-run that no owned or protected Lean roots remain; and only then
removes the caller's soft or hard hold. A missing or ambiguous worktree scope,
unavailable scan, protected root, survivor, failed verification, or semaphore
state-write failure leaves the matching hold intact. The operation is
idempotent when the goal already has no hold and its scoped process scan is
clear.

## Wrapper options, cache, and sizing

`--threads N` (1 to 64) sets `LEAN_NUM_THREADS` for that owned invocation and
always wins. Omitted, the build chooses at probe time (`choose_build_threads`):
the largest count in `[2, ceiling]` whose priced need, with that many concurrent
`lean` peaks (`_model_peak` takes the larger of the ledger's observed
concurrency and the thread count), fits `largest_fitting_need` (available
memory less the floor and the other labels' admitted needs, read-only from the
semaphore). The ceiling is `admission.max_build_threads` in the host profile;
0, the default, is half the logical cores (at least 2), since the host may admit
two heavy builds. The choice is never below 2, never above the number of stale
modules, and never widened when the need is an unproven default or the host
cannot report headroom; the answer is always a count that was priced and fit.
Pricing at several thread counts is cheap because the estimator's evidence scan
is: the 30-day ledger is parsed once per process and only appended rows after
that (`read_recent_ledger`, which keeps no restored-module lists, most of a
row's bytes), and the repository scope of an old row's removed worktree is
asked of Git once per repository root, not once per row (`_legacy_repository_identity`).
On the 2026-09 ledger this took one estimate from about 4.7 s to 0.2 s cold and
0.06 s warm, with the same needs, and it was most of the roughly 6 s each
one-module walk unit spent outside Lake. The chosen count enters the input identity (evidence is keyed on threads), and
is recorded as `threads` and `threads_source` in the ledger row. A one-thread
choice does not
change target interpretation, admission, sizing, measurement, or release, and
does not by itself prove that only one compiler process ran. Wrapper options
belong before `--`; every token after it remains a Lake target. The Linux
contained-build broker keeps its separate restricted interface and does not
gain this option.

Creme supplies `LAKE_CACHE_DIR` as the canonical checkout's
`.creme/lake-cache/` for owned builds, probes, and guarded MCP processes,
overriding inherited shell or toolchain defaults. Linked Creme worktrees use
that same ignored directory. Jaune and Blanc share it: Lake addresses artifacts
by content hash and output mappings by scope and input hash. Repository names
alone do not select a cached artifact. No shell startup file or host-wide
user-manager setting is required. Host containment wrappers that launch gates
must explicitly pass this same absolute setting into the contained process;
they cannot rely on the calling shell's environment surviving containment.

Existing caches are not migrated automatically. Copy or move them only at a
quiet checkpoint using the host's reviewed migration procedure, preserving
hard links where relevant, then verify the selected cache before retiring the
old location. Changes to Creme's runtime invalidate a pinned contained-build
broker; review and regenerate its capability bundle before using that broker.

Without `--contention` and `--memory-gib` the wrapper derives both from
evidence about the *modules that are stale right now*, not from the name of
the target list. The probe resolves the targets to their
roots, names every module in the stale closure, and the ledger supplies each
module's own measured `lean` peak — recorded per module on every build row
from now on, and read from an older narrow row's largest `lean` process
before that — on the same repository, configuration/execution context, and
exact module input identity. A
broad row without per-module peaks measures no single module: its peak is its
breadth. The build's peak is then the Lake overhead plus the peaks that can
elaborate at the same time, which the import order decides (two modules in
one chain never overlap). That modelled peak is the need, charged as it is.
So `-- Blanc` with one stale root module is
priced from that module, whatever a 376-module rebuild of `-- Blanc` peaked
at an hour earlier, and a two-target list inherits its members' rows.

A module without an exact measurement is priced by a recorded floor when one
exists — its peak on a drifted or other-toolchain row, or a failed or
retracted attempt — and the result is still evidence (`floor evidence`). Only
when some stale module has no peak evidence at all is the need a default, and
the build **unproven**: a large set is bounded by the tightest broader
successful rebuild that included its members; otherwise a small set of short
modules takes the narrow default (`narrow_default_gib`, 4 GiB) and a set with
a heavy member or above the narrow count takes the profile default. The
estimate's `source` names the rule and the row, and `need_gib`/`unproven` are
in the JSON and the ledger row.

## Build-measurement identity

The host-local build ledger is performance evidence, not a verdict manifest.
Its newer measured rows can reuse an exact module cost across linked worktrees
of one Git repository only when they share a complete input identity: the
repository's Git common directory, the toolchain executables Elan actually
resolved (including an effective `ELAN_TOOLCHAIN` override), the selected
toolchain file and manifest, Lake
configuration, clean Git-pinned dependency checkout revisions, effective
`LEAN_`/`LAKE_` and allocator settings, thread count, and the module's transitive local
source closure. The source collector reads each header and its imports from
the same bytes; an unsupported header form, missing known-local source, dirty
or differently checked-out dependency, missing configuration, or unknown
thread setting leaves the identity unknown. It does not infer an identity from
a `.trace` input hash or an old artifact.

The wrapper snapshots those inputs when it sizes a real stale closure and
checks them again after admission before launching Lake. A change there
returns `SOURCE_CHANGED_REPROBE` and releases the hold, so a new source is not
run under an old estimate. A change during the build records a non-exact row;
only a successful elaborating row with usable samples can be exact evidence.
A fresh/no-elaboration build still takes no hold.

Older rows are never migrated or retrospectively asserted exact. When Git can
still prove a removed linked worktree belonged to the same repository, legacy
peaks and durations may remain conservative fallback floors; otherwise they
are excluded from cross-worktree selection. Fallback can keep a known costly
module expensive, but it never overrides a newer exact cohort. New exact reuse begins only with newly recorded applicable
measurements. A whole-build aggregate floors a module only when its row ran on
the current toolchain; another toolchain's direct module peak remains a floor
only until the current toolchain has measured that module. A failed build
floors a failed module by its own recorded peak, or by the run's whole peak
only when it was the run's sole failed module.

A legacy row is labelled a `legacy own-singleton aggregate` only when the
selector revalidates its Git repository, toolchain and manifest and the row
itself records the same thread count, sensitive execution, one
target/root/rebuilt module, one concurrent Lean process, and a complete usable
sample. It remains a floor, never exact evidence.

This is a same-host, same-user performance boundary. The guarded resolver
checks one coherent Lean/Lake sysroot and the exact identity stores only a
digest of its resolved paths; it assumes the host's managed toolchain store is
immutable for the duration of a run. The ledger is not cross-host evidence.

Build artifacts and verdicts may be reused by identity rather than location
when the identity covers every verdict-relevant input, the object is immutable
once written, and reuse remains within one host, user, and toolchain. Symlinks
to mutable state and remote or cross-host stores do not satisfy that trust
boundary. The build ledger uses Lake input hashes only to measure duplicate
elaboration; it is performance state and never gate evidence.

The sections below were moved verbatim from the execution guide on 2026-12-12.

## Compiler thread choice

Compiler threads are chosen for you: at probe time the build prices
its stale set at each thread count from 2 up to the profile's
`admission.max_build_threads` (automatic: half the logical cores) with the
ordinary estimator, which sums that many of the largest module peaks, and runs
the most threads whose priced need still fits what admission would grant right
now (`need + admitted needs <= available - floor`). It never runs fewer than 2
threads, never more than the evidence prices (an unproven default is not
widened), and the ledger row and JSON summary record `threads` and
`threads_source`. `--threads N` overrides the choice (`--threads 1` lowers
compiler threads without changing admission).

## Walk batching and retry order

`--walk` builds the closure in one invocation if admitted, otherwise a
sequence of owned units, imports first,
then the targets. A `--wait` for the whole closure that runs out
(`WAIT_TIMEOUT`) falls back to the walk too, so a closure that never fits is
not waited on for the full wait and then refused. The stale set is grouped
into waves of equal import height (modules of one wave never import each
other), and each unit builds one batch of at most
`max_build_threads x admission.walk_batch_factor` (default 4) modules of one
wave, so Lake builds them in parallel within the unit's threads. Every unit is
an ordinary owned build with its own probe, estimate, hold, watchdog, and
ledger row, priced by the ordinary estimator on exactly its own stale set (the
JSON summary's `priced_stale_modules` per unit shows it); no estimate is
lowered for a batch. A module whose price is only a failed-attempt floor, or
that a retracted attempt left unfinished, is built alone, so a floor never
inflates a sibling batch. A batch is first asked for without waiting; if it is
refused `LIGHT_ONLY`, `NEVER_FITS`, or `WAIT_TIMEOUT`, or the watchdog retracts
it, it is split in half and each half retried, down to one module, which waits
for admission and is re-queued once at its observed peak if retracted, exactly
as a single-module unit always was. A refusal about another session's hold is
waited out for the whole batch. The walk stops at the first unit that fails, is
refused (single module), or retracts twice, naming the modules left unbuilt
(siblings of a failed batch that Lake finished are built and restore instantly
on the next run).

## Language-server worker watchdog

`python3 -m creme lean-mcp` runs the MCP server as its child, on the same
stdio, and watches the `lean --worker` processes in that child's process tree.
Those workers are the only processes it signals. Other sessions' workers, the
`lean --server` and `lake serve` above them, and everything outside the tree
are never touched. Each signal rechecks ancestry, command, and process start
identity; unavailable identity grants no signalling authority. Linux and
Darwin provide this capability; unsupported hosts remain in limited mode.
It samples once per second and stops owned workers (SIGTERM, then SIGKILL
one second later) in these cases:

- **Ceiling.** The worker's footprint (the larger of RSS and the physical
  footprint, which counts the compressed pages RSS omits) passes the
  ceiling. The ceiling is `lsp_watchdog.worker_ceiling_gib` in the host
  profile (an integer, 2–1024). By default it is two thirds of physical
  memory, which is 16 GiB on a 24 GiB host.
- **Aggregate ceiling.** The sum of owned workers' footprints passes the
  host's aggregate emergency limit: physical RAM minus the 2 GiB admission
  floor, bounded by the configured containment limit when present. The
  largest verified owned worker is stopped even if host pressure telemetry
  is unavailable. Foreign workers never enter the sum or the target set.
- **Pressure.** The owned-build watchdog's critical signal holds for three
  seconds: kernel pressure at warning or worse for 10 s, or swap growing by
  1 GiB within 10 s; Linux also uses `MemAvailable` below the admission floor
  and sustained memory PSI. The worker stopped is the largest verified owned
  worker with positive memory usage. No 8 GiB exclusion applies: several
  smaller workers can exhaust host memory together. The stop records aggregate
  owned memory. After a pressure stop, the watchdog waits 30 s before judging
  another worker. A healthy sample resets the pressure grace; unavailable
  telemetry pauses it and cannot prove either recovery or sustained pressure.

A stop writes an `lsp_worker` row to the build ledger (`exit` is the negated
signal, `peak_rss_mib` the footprint that decided it). It also writes one
`creme lean-mcp: stopped …` line to the server's stderr.

## Contained workflow service

Moved verbatim from [the contained-workflow guide](../guides/contained-workflow.md#ownership-and-limits)
on 2026-12-13.

The systemd service owns the same private lock used by contained builds. It
holds that lock through preflight, exclusive adaptive admission, command exit,
and release. A lost outer client cannot release it. The command inherits the
lock descriptor to preserve exclusion if its supervisor disappears. Systemd
uses control-group termination and the profile's pinned emergency memory limit
(8 GiB by default), zero Blanc swap
or 1 GiB Jaune swap, and the existing Lean slice and OOM group policy.

Before changing the old
record it verifies the exact `creme-contained-workflow.service` cgroup, acquires
the shared broker lock inherited by recipe children, and validates the complete
record against the pinned recipe set. Recovery is limited to `ADMITTING`,
`RUNNING`, and `RELEASE_FAILED` records whose unit is exact and whose owner is a
unique `workflow-` label followed by 32 lowercase hexadecimal digits.

The complete previous record and exact release
response are atomically preserved in a separate owner-derived file under the
broker's private state directory before `workflow-last.json` changes. This
makes a retry idempotent if interruption occurs after release, and keeps the
unknown prior outcome inspectable after the new job overwrites the last-record
slot.
