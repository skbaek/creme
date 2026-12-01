# Host profile

The tracked schema is `config/host-profile.schema.json`; the tracked example is
`config/host-profile.example.json`. The live profile is
`.creme/host-profile.json` and is ignored.

```sh
python3 -m creme init                 # preview
python3 -m creme init --write         # first reviewed write
python3 -m creme validate-profile
python3 -m creme doctor
python3 -m creme doctor --heavy-workers 1 --task-memory-gib 2
```

The profile records only static facts: OS, architecture, logical cores, and
physical memory. A fingerprint makes stale profiles deterministic. Current
free memory, swap, disk availability, process RSS, and pressure are dynamic
samples and are rejected as durable facts.

Validation results are:

- `MISSING`: use conservative behavior and warn;
- `INVALID`: refuse the profile and identify the structural error;
- `STALE`: refuse its policy until regenerated and reviewed;
- `LIMITED`: shape is valid but the adapter cannot verify freshness;
- `VALID`: shape and current static fingerprint agree.

Policy keys are `task_memory_gib`, `heavy_workers`, and `light_workers`.
Explicit CLI values win over host overrides, then recorded policy, then OS
defaults, then shared conservative defaults. Profile generation is local; do
not commit a live profile or use one machine's values as public baselines.
Adaptive admission uses `task_memory_gib` as the default declared peak and
`heavy_workers` as a ceiling, then admits a unit when its need plus the needs
already admitted fits live aggregate headroom less a fixed floor. An agent may
provide a larger conservative `--memory-gib` estimate for one operation; that dynamic
intent is stored with the private hold, not persisted as a host fact.

`workspace.root` identifies the parent of the sibling checkouts.
`workspace.goal_store` may name a private goal location or remain null. No
Creme runtime path requires that store to exist.

Optional `containment.memory_max_gib` selects the Linux contained build and
workflow emergency cap. It is an integer from 1 to 1024 and must leave at least
2 GiB of recorded physical memory outside the cap. Omitted, the existing 8 GiB
cap remains. A reviewed 16 GiB host may choose `{"containment":
{"memory_max_gib": 12}}`; a larger host can select a larger feasible value.
This is an emergency kernel ceiling, separate from an admission estimate.
Current available memory and pressure still govern execution.

The cap is pinned into generated brokers at bundle review, and each contained
execution verifies both its service cap and its parent Lean slice cap. Changing
the ignored profile requires reviewing and regenerating the complete capability
bundle and setting the Lean slice to the same cap. Callers cannot override it.
Blanc retains zero service swap; Jaune retains 1 GiB. When LSP pressure telemetry
is unavailable, its aggregate emergency fallback uses physical memory less
2 GiB, bounded by this configured cap when present.

## Disk headroom

The optional `disk` object guards free space before work that writes large
trees. Omitted, it means `host_mounts: []` and `min_free_gib: 50`.

```json
"disk": { "host_mounts": ["/mnt/d"], "min_free_gib": 50 }
```

- `host_mounts` lists absolute, normalized mount points of host drives that
  back the Linux filesystem, at most 16. Each is measured with `statvfs`
  beside the Creme root's own filesystem.
- `min_free_gib` is an integer from 1 to 10000 (the floor in GiB).
- Unknown keys are refused. A configured mount that is not a mount point, or
  cannot be read, makes the verdict `UNKNOWN`, which enforcement refuses.

The reader is `creme/disk_headroom.py`: the verdict is the minimum free space
over all paths. `cache-copy --execute` refuses a copy whose full source size
would leave the binding path below the floor (preview reports the projection
without refusing). An owned `lake-build` refuses before admission when the
verdict is `LOW` or `UNKNOWN`; `--probe` is exempt because it writes nothing.
`doctor` reports every path as `disk headroom: OK|WARN|FAIL`. On WSL, an empty
`host_mounts` is `UNKNOWN`. A low or unavailable backing-volume reading latches
a stop for the managed write paths. Read [WSL disk protection](guides/wsl-disk.md)
for monitoring, acknowledgement, and storage lifecycle.

On WSL2, `/` reports the distro's virtual disk, while the ext4 VHDX grows
inside a Windows drive. Set `host_mounts` to the `/mnt/<drive>` of the drive
named by the distro's `BasePath`, read from the Lxss registry key:

```sh
# Lxss key for this distro; BasePath is e.g. D:\WSL\<distro>
reg.exe query 'HKCU\Software\Microsoft\Windows\CurrentVersion\Lxss' /s /v BasePath
```

The drive letter `D` maps to `/mnt/d`. Confirm with `findmnt /mnt/d` before
adding it. Use `min_free_gib` to set a floor above the largest copy you intend
to make, since each lane worktree's `.lake` seed is a full copy on ext4.

## Local host guidance

Machine-specific operational findings that do not fit the static JSON profile
live in the optional ignored `.creme/host-guidance.md` file. This includes a
reproduced resource hazard, measured bounds, and the local wrapper that safely
runs an otherwise authoritative repository command. It must not contain
credentials, transient pressure snapshots presented as durable facts, or
changes to a sibling repository's pass criteria.

Every Creme-root agent run checks this file through:

```sh
python3 -m creme doctor
python3 -m creme host-guidance
```

`MISSING` is supported on a host with no local findings. A symlink,
non-regular file, invalid UTF-8, NUL-containing, empty, or oversized guidance
file fails the doctor check. The 64-KiB ceiling keeps this safety layer
reviewable. `AGENTS.md` requires agents to read valid local guidance before
host-intensive work.
