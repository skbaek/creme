# Commit attribution internals

Maintainer reference for Creme's commit attribution (`creme/attribution.py`,
`creme/attribution_hook.py`, `creme/git_urls.py`). An operating session does
not need this: the tools enforce it, and the operating contract is
[the attribution guide](../guides/attribution.md). The sections below were
moved verbatim from that guide on 2026-12-13.

## URL comparison and residual gaps

URLs are compared in a canonical form (`creme/git_urls.py`: scheme, user,
port, brackets, trailing dots and `www.` dropped from the host;
percent-decoding, dot segments, case folding, duplicate and trailing slashes
and `.git` handled in the path; local paths through `realpath`). Residual: SSH
host aliases from `~/.ssh/config` and literal IP addresses for a public host
are not resolved; closing that would need the goal store's origin pinned in
the host profile. A rewrite rule written to the goal store's config in the
milliseconds between resolution and the push is not caught before the push;
the after-push confirmation reports it.

## Capture

Four local hooks in each repository's Git common directory (shared by every
worktree) run `creme/attribution_hook.py` after the commit exists:
`post-commit`, `post-merge` (only when a merge commit was made, not a
fast-forward or squash), `post-rewrite` (amend and rebase, with the old SHA)
and `post-applypatch` (`git am`). The hook never changes the commit, never
uses the network and always exits 0. Errors go to the host-local `hook.log`;
the census catches what was missed. The hook imports only the standard
library and runs on Python 3.9 and later, under the interpreter recorded at
install time (falling back to `python3`).

Each record is one write-once JSON file in
`<git-common-dir>/creme-attribution/journal/` (directories `0700`, files
`0600`): host (from the host profile), client and `acquisition_digest` of the
lease in `.semaphore/state/master.json` (the same digest master events carry,
so records join `master/events.jsonl`; `none` without a lease), repository,
SHA, parents, patch-id (non-merge commits; null if it cannot be computed in
time), goal label (`.worktrees/GOAL` and its `-control`, `-mutation` and
`-rehearsal` trees give `GOAL`, the host's sanctioned disposable-tree names,
so a goal ID ending in those words is ambiguous host-wide already; a
primary checkout gives its branch, or `detached`, which includes rebase
picks made in a primary checkout, since Git detaches HEAD during a rebase),
commit and record times,
hook, and for `post-rewrite` the rewritten SHA. The lease is read
from the semaphore directory recorded at install time unless the committer
sets `CREME_SEMAPHORE_DIR`, the operator's explicit override for every
Creme command. Raw session identifiers are never written. Commits in the
ledger's own worktree are not recorded, and one bad `post-rewrite` target
never loses the others.

Measured on Git 2.50 (Apple Git-155), which hooks fire:

| Operation | Hooks that fire | Recorded |
|---|---|---|
| `commit` | `post-commit` | yes |
| `commit --amend` | `post-commit`, `post-rewrite amend` | both SHAs |
| `merge` making a merge commit | `post-merge 0` | yes |
| `merge` fast-forward (`--ff-only` too) | `post-merge 0` | no (no commit) |
| `merge --squash` then `commit` | `post-merge 1`, then `post-commit` | the commit |
| `cherry-pick`, `revert` | `post-commit` | yes |
| `rebase`, `rebase -i` | `post-commit` per pick, `post-rewrite rebase` (squash adds `post-rewrite amend`) | yes |
| `am` | `post-applypatch` | yes |
| plumbing (`commit-tree`, `update-ref`) | none | census only if a reflog marks it |

## Publication

Publication commits new files and pushes without force; a rejected push
fetches, rebases the never-published commit and retries a bounded number of
times. The journal is the source of truth until the origin holds a record:
which records are already published is read from the fetched origin, never
the local tree; a local ledger commit the origin lacks (a push that timed
out or was killed) is discarded and rebuilt from the journal; any exception
from the push drops the new commit; and a journal or session file moves to
`published/` only after the fetched origin holds it.

Session start and end records are written to the host-local journal first,
so every publication sends any session record a failed one left. Publication
authenticates through the master lease as host comms writes do.

## Census persistence

Every census and merge check persists the creations it sees under `census/`
in the journal area and unions them with later scans, so a creation stays
known after its worktree or branch is removed.
