# WSL disk protection

WSL2 can see much more free space inside ext4 than the Windows volume holding
its VHDX. Measure both independently. The Windows volume is the growth budget
for a dynamic VHDX. Deleting ext4 files makes their blocks reusable by ext4.
Returning those bytes to Windows depends on the VHDX allocation and compaction.

## Monitor and stop

Configure `disk.host_mounts` to the drive in the WSL distribution's Lxss
`BasePath`. Keep the `min_free_gib` floor above credible bursts from concurrently
admitted work. Read `creme disk status` at master entry and before bulk writes.
With a 50 GiB floor the watcher reports a warning at 60 GiB.

- `creme disk watch` emits transitions and latches a stop on `LOW` or
  `UNKNOWN`. Run it as a client background watcher so the master can report
  a stop while unrelated light work is underway. The supplied systemd user service
  also watches while the WSL user manager is running.
- Owned Lake builds, WSL guarded Lean MCP, WSL cache copying and the
  registered contained workflow supervisor guard writes during execution. A
  disk stop retracts the owned process group and reports the disk reason.
- For a bulk Git fetch, worktree checkout, generator, capture, archive or
  other unmanaged command, use `creme disk run [--write-gib N] -- COMMAND`.
  Supply a conservative write estimate when you have one. Run the wrapper
  inside any required containment so the command belongs to the watched
  process group. Memory and network admission still apply.
- While stopped, report measured free space and the binding path. Disk
  inventory, read-only inspection and authorized space recovery remain
  available. The stop survives a later healthy sample. After the user has
  reviewed the stop and directs resumption, run `creme disk acknowledge`.
  A fresh healthy reading is required to clear the latch.

On a default-layout WSL host install
`scripts/systemd/creme-disk-watch.service` in the user service directory, then
enable and start it with `systemctl --user`. Check the first verdict in
`journalctl --user -u creme-disk-watch.service`.

Run `scripts/windows/wsl-disk-watch.ps1` as the Windows login owning the distro.
Its `Install` mode registers a least-privilege periodic sampler and an
interactive notifier. The sampler writes its latest result and pending
incident to the Windows user profile, on C: in the usual layout. If Windows
denies task registration, `InstallStartup` installs a Windows desktop logon
watcher instead. Its coverage begins at that user's Windows logon and lasts
while that session runs. Verify the backing drive and thresholds with
`-Mode Sample` and `-Mode Status`. Verify the popup in an interactive session.
Use the same floor for the Linux profile and the Windows install.

## Reclaim at the unit boundary

Use `creme disk inventory` to see allocated bytes for the managed worktrees,
captures and runtime directories. Disk listings measure Linux allocations.
The Windows volume reading remains the authority for physical backing space.

The master retires eligible worker worktrees as part of integrating the unit.
Before closing the unit:

1. Confirm the exact source checkpoint is reachable from the durable
   integration ref. Verify the unit wind-down and check for other consumers.
2. Move owed evidence to its registered location and verify its bytes and
   record pointers. Keep the accepted capture and any named comparison
   inputs through their last consumer. Retain verdicts and recipes for
   superseded regenerable captures.
3. Remove the clean worktree through Git. Inventory ignored data too. Keep
   unpublished edits, detached commits without a durable ref, unclassified
   data and active work. Reclaim registered disposable build and capture data
   when the retained evidence accounts for it.

This procedure applies to proof units, mutation controls and rehearsals.
Classify existing worktree and capture backlogs against the same criteria.
Status and watcher commands only inspect them.

## Give the distro a real ceiling

A warning reserve allows time to stop managed jobs. A fixed-size VHDX is the
storage boundary for bursts, unwrapped commands and writes already in flight.
Use a dedicated Windows volume with enough capacity for the full VHDX and an
independent Windows reserve. Choose the VHDX size after classifying stale data
and calculating the ext4 space needed for the normal working set, including
the Linux floor. On supported WSL versions a fresh distro can be provisioned
with the fixed-VHD and VHD-size install options. Verify the exact options on
the host before planning the migration.

Stage the migration on separate storage with a verified backup, a disposable
restore rehearsal, and space for both the rollback copy and the replacement.
Verify the new full VHDX allocation, real Windows free space, ext4 capacity,
repo and goal-store identities, and guard behavior before switching. Keep the
original distro recoverable until the new one has been verified. The host
owner schedules the offline step and owns the WSL shutdown and disk changes.
