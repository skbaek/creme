# Choosing a worker's model and effort

The master chooses each worker's model and effort by judgment. Three things
inform that judgment: one shared table of the models that exist now, the
master's own record of how its recent dispatches went, and the short
assessment it keeps for itself. The sizing rules are in
[the briefs guide](briefs.md#sizing-a-worker).

## Live models

`config/live-models.json` is the one list of models to use, for every agent
on every host; `python3 -m creme fit models` prints it. A row is one model in
one harness, with the efforts that model takes there, since they differ (in
Antigravity only Neon and Hydrogen take `xhigh`). When a release replaces
another, change its row in an ordinary Creme commit and put the old name in
`replaces`, so a dispatch that names the old model is told the new one. Delete
the row of a model a client no longer offers. If a client refuses a model or
an effort the table lists, the table is wrong: correct it in the same session.

## Each agent keeps its own record

An agent is the client that holds the master lease: `claude`, `codex` or
`antigravity`. Each has two files in the goal store:

- `model-fit/journal/<agent>-<host>.jsonl`: one line per dispatch that
  returned in the last 30 days. Older lines are dropped on every write.
- `model-fit/assessments/<agent>.md`: what the agent currently believes, in at
  most 8 KB.

Both are written only through `python3 -m creme fit`, which takes the agent
from the master lease. Never edit another agent's files, and never copy its
judgments into yours. The same model is a different thing in a different use:
Hydrogen as Antigravity's native subagent and Hydrogen as Claude's
pseudo-subagent for an independent review are assessed separately, each by the
agent that used it. `fit show --agent NAME` reads another agent's record; it
is not evidence for your own choices.

## Choosing

Run `python3 -m creme fit show` before the first dispatch of a session, and
`fit show --task KIND` when a choice is not obvious. It prints your
assessment, then what each setting did per task kind in the window (count,
verdicts, median cost, the latest note), then the live settings you have not
tried. Treat all of it as a prior. What you know about the brief in front of
you outweighs it.

## Logging

When a worker returns and you have judged its work, record it:

```sh
python3 -m creme fit log --model opus --effort high --task proof-repair \
    --verdict clean [--tokens N] [--minutes N] [--felt fitting] [--goal ID] \
    [--trial] [--harness antigravity] [--note "..."]
```

- Task kinds: `recon`, `design`, `proof`, `proof-repair`, `code`,
  `mechanical`, `docs`, `review`.
- Verdicts: `clean` (accepted as returned), `repaired` (accepted after small
  fixes by you or one follow-up), `redone` (dispatched again or done by you),
  `failed` (nothing usable). Anything but `clean` needs a note saying what
  went wrong. Log a dispatch once, after any follow-up on its work has been
  judged: work that needed a follow-up is `repaired` or `redone`, and the
  follow-up is not a separate clean entry.
- `--tokens` and `--minutes` are what the harness reported for the worker.
  Leave them out when it reported nothing.
- `--felt` is the worker's own word for the setting (`easy`, `fitting`,
  `strained`), when you asked for it in the brief. A clean result does not say
  whether a cheaper setting would have done; this does.
- `--harness` names the harness a pseudo-subagent ran in. Without it the entry
  is a native subagent of your own client.

## Exploring

The record only improves if some dispatches leave the usual setting. When a
task is low-stakes and cheap to verify, take one step from your usual setting
toward something untried or cheaper (one effort rung, or one tier) and log it
with `--trial`. After a `redone` or `failed` result, go one step up for the
next similar task. A model newly in the live table gets a trial on the first
suitable task. Never run a trial on the critical path of a landing.

## The assessment

Write it with `python3 -m creme fit assess --from FILE`, which replaces the
whole file. A useful shape is one row per task kind (usual setting, what to
try next, where a setting failed) and a line or two per model. Rewrite it when
the journal changes your mind, and at wind-down if it did. Individual
dispatches are forgotten after 30 days, so a lesson worth keeping longer must
be stated in the assessment.

Both files are committed with ordinary goal-store commits. Journals are per
host, so two hosts never conflict; pull before rewriting the assessment.

The episode runtime this replaces (`creme model-fit`, 2026-09-30 to
2026-12-13) is described in `docs/archive/model-fit.md`. Its code has been
removed; its records under the goal store's `model-fit/` stay as history, and
nothing new is recorded there.
