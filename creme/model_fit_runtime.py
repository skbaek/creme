"""Durable episode dispatch, feedback inbox and within-client selection.

All public mutations share the episode store's SQLite transaction. Inbound
receipts are committed before application, then retried after dependencies arrive.
The database is private runtime evidence, not a vendor benchmark or a price table.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import model_fit_episodes as E
from .model_fit_efficiency import Budget, Candidate, Moments, choose, finite

RuntimeError = E.EpisodeError


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def open_runtime(directory: Path):
    runtime = Path(directory) / "runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    store = E.open_store(runtime / "episodes-v2.sqlite3")
    os.chmod(store.path, 0o600)
    return store


def _policy(store, policy_id):
    row = store.conn.execute("SELECT * FROM fit_policies WHERE policy_id=?", (policy_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"unknown policy {policy_id!r}")
    return dict(row), json.loads(row["config"])


def configure(store, policy_id: str, config: dict, mode: str = "shadow"):
    """Immutable population; material changes require another policy identity.

    No legacy samples are imported. A legacy default may be explicitly chosen
    as a provisional incumbent, never as measured evidence. This controller
    provides advisory reservations only: it refuses an 'enforced' cap claim.
    """
    if mode not in {"shadow", "active", "off"}:
        raise RuntimeError("mode must be shadow, active or off")
    if not policy_id or not config.get("context_version") or not config.get("harness_version"):
        raise RuntimeError("policy, context_version and harness_version are required")
    # Replaying an immutable configuration is valid even after its releases
    # leave the dispatch catalogue. New work resolves the successor in prepare.
    existing = store.conn.execute("SELECT config FROM fit_policies WHERE policy_id=?", (policy_id,)).fetchone()
    if existing and existing["config"] == encode(config):
        return _policy(store, policy_id)[0]
    if config.get("task_type") not in E.model_fit.TASK_TYPES:
        raise RuntimeError("unknown task type")
    candidates = config.get("candidates", [])
    options = []
    for c in candidates:
        family, effort = c["option"].split("/")
        ok, reason = E.check_capability(config["execution_client"], family, effort, c["route"])
        if not ok:
            raise RuntimeError(reason)
        if not c.get("release") or not c.get("recipe_version"):
            raise RuntimeError("candidate needs an observed catalogue release and fixed recipe")
        if family in E.CODEX_CURRENT_RELEASES and c["release"] != E.CODEX_CURRENT_RELEASES[family]:
            raise RuntimeError(f"{family} population requires {E.CODEX_CURRENT_RELEASES[family]}")
        if (config["execution_client"] == "claude-code"
                and c["release"] != E.CLAUDE_CODE_CURRENT_RELEASES.get(family)):
            raise RuntimeError(f"{c['release']!r} is not the current Claude Code {family} release "
                               f"{E.CLAUDE_CODE_CURRENT_RELEASES.get(family)!r}")
        candidate = Candidate(c["option"], c.get("token_bound"), c["prior_tokens"],
                              c.get("bound_assumption", "unavailable"))
        candidate.validate()
        if candidate.bound_assumption == "enforced":
            raise RuntimeError("this adapter has advisory reservations, no enforced episode cap")
        options.append(c["option"])
    if not options or len(options) != len(set(options)) or config.get("default") not in options:
        raise RuntimeError("distinct feasible candidates and an eligible default are required")
    if not 0 < finite(config.get("delta", .05), "delta") < 1:
        raise RuntimeError("delta must be in (0,1)")
    finite(config.get("seed_allowance", 0), "seed allowance")
    if not 0 <= finite(config.get("learning_fraction", .1), "learning fraction") <= .1:
        raise RuntimeError("learning fraction must be between zero and .1")
    with E._write_txn(store.conn):
        old = store.conn.execute("SELECT config FROM fit_policies WHERE policy_id=?", (policy_id,)).fetchone()
        if old:
            if old["config"] != encode(config):
                raise E.ConflictError("immutable population changed; use a new policy identity")
            return _policy(store, policy_id)[0]
        E._record_event(store.conn, f"policy:{policy_id}", "policy.configure",
                        {"policy_id": policy_id, "config": config, "mode": mode})
        store.conn.execute("INSERT INTO fit_policies VALUES (?,?,?,?,?)",
                           (policy_id, encode(config), mode, config["default"], E._now()))
    return _policy(store, policy_id)[0]


# Successor suffixes and their predecessor registry keys, per client.
SUCCESSORS = {"codex": ("-codex-6.3", "codex-predecessor:"),
              "claude-code": ("-claude-2026-11", "claude-predecessor:")}
MIGRATIONS = (("-codex-6.2", "codex-predecessor:"), *SUCCESSORS.values())


def _successor(store, policy_id):
    """Only follow durable links. A suffix alone does not identify a migration."""
    for suffix, key in MIGRATIONS:
        successor = policy_id + suffix
        row = store.conn.execute("SELECT value FROM meta WHERE key=?", (key + successor,)).fetchone()
        if row and row["value"] == policy_id:
            return successor
    return None


def _predecessor(store, policy_id):
    for suffix, key in MIGRATIONS:
        if policy_id.endswith(suffix):
            row = store.conn.execute("SELECT value FROM meta WHERE key=?", (key + policy_id,)).fetchone()
            if row and row["value"] + suffix == policy_id:
                return row["value"]
    return None


def _current_population(store, policy_id):
    """The population new work through ``policy_id`` dispatches to."""
    policy, config = _policy(store, policy_id)
    if config["execution_client"] == "claude-code":
        return _current_claude_population(store, policy, config)
    return _current_codex_population(store, policy, config)


def _claude_successor_candidates(policy_id, config):
    """Fable on its current release; Haiku beside Sonnet at Sonnet's efforts.

    Only a population naming a retired release changes. A population without
    Sonnet options (a feasible set declared without the cheap tiers) gets no
    Haiku. Fixed fields of each added Haiku option copy its Sonnet sibling.
    """
    candidates, changed = [], False
    for candidate in config["candidates"]:
        family = candidate["option"].split("/")[0]
        release = candidate["release"]
        current = E.CLAUDE_CODE_CURRENT_RELEASES.get(family)
        if release != current:
            if E.CLAUDE_CODE_RETIRED_RELEASES.get(release) != family or current is None:
                raise RuntimeError(f"unexpected release {release!r} for {family} in {policy_id}")
            candidate, changed = {**candidate, "release": current}, True
        candidates.append(candidate)
    if not changed:
        return config["candidates"]
    options = {c["option"] for c in candidates}
    if not any(o.startswith("haiku/") for o in options):
        sonnet = [c for c in candidates if c["option"].startswith("sonnet/")]
        haiku = [{**c, "option": "haiku/" + c["option"].split("/")[1],
                  "release": E.CLAUDE_CODE_CURRENT_RELEASES["haiku"]} for c in sonnet]
        if haiku:
            last = max(i for i, c in enumerate(candidates) if c["option"].startswith("sonnet/"))
            candidates[last + 1:last + 1] = haiku
    return candidates


def _register_successor(store, client, policy_id, policy, config, candidates):
    suffix, key = SUCCESSORS[client]
    successor = policy_id + suffix
    config = {**config, "candidates": candidates}
    current = configure(store, successor, config, policy["mode"])
    store.conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES (?,?)", (key + successor, policy_id))
    return current, config


def _current_claude_population(store, policy, config):
    policy_id = policy["policy_id"]
    candidates = _claude_successor_candidates(policy_id, config)
    if candidates == config["candidates"]:
        return policy, config
    return _register_successor(store, "claude-code", policy_id, policy, config, candidates)


def _current_codex_population(store, policy, config):
    policy_id = policy["policy_id"]
    if config["execution_client"] != "codex":
        return policy, config
    # Follow prior migrations first so old and intermediate IDs converge on
    # one current population, including any mode changes on the intermediate ID.
    while successor := _successor(store, policy_id):
        policy_id = successor
        policy, config = _policy(store, policy_id)
    candidates = []
    for candidate in config["candidates"]:
        family = candidate["option"].split("/")[0]
        release = candidate["release"]
        if family in E.CODEX_CURRENT_RELEASES and release != E.CODEX_CURRENT_RELEASES[family]:
            if not any(release == versions[family] for versions in E.CODEX_HISTORICAL_RELEASES):
                raise RuntimeError(f"unexpected release {release!r} for {family} in {policy_id}")
            candidate = {**candidate, "release": E.CODEX_CURRENT_RELEASES[family]}
        candidates.append(candidate)
    if candidates == config["candidates"]:
        return policy, config
    return _register_successor(store, "codex", policy_id, policy, config, candidates)


def _refresh(store, client):
    with E._write_txn(store.conn):
        rows = store.conn.execute(
            "SELECT policy_id FROM fit_policies WHERE json_extract(config,'$.execution_client')=? "
            "ORDER BY policy_id", (client,)).fetchall()
        successors = {}
        for row in rows:
            old = row["policy_id"]
            current, _ = _current_population(store, old)
            if old != current["policy_id"]:
                successors[old] = current["policy_id"]
    return {"status": "OK", "successors": successors}


def refresh_codex(store):
    """Create immutable successors for this host's existing Codex populations."""
    return _refresh(store, "codex")


def refresh_claude(store):
    """Create immutable successors for Claude Code populations naming a retired release."""
    return _refresh(store, "claude-code")


def set_mode(store, policy_id, mode, reason, event_id):
    if mode not in {"off", "shadow", "active"} or not reason:
        raise RuntimeError("mode and reason required")
    with E._write_txn(store.conn):
        current, _ = _current_population(store, policy_id)
        if E._record_event(store.conn, event_id, "policy.mode",
                            {"policy_id": policy_id, "mode": mode, "reason": reason}):
            store.conn.execute("UPDATE fit_policies SET mode=? WHERE policy_id=?", (mode, current["policy_id"]))
    return _policy(store, current["policy_id"])[0]


def context_descriptor(config):
    descriptor = {"version": config["context_version"]}
    if config.get("context_features"):
        descriptor["features"] = config["context_features"]
    return descriptor


def generation(config, candidate):
    return E.generation_key(candidate["release"], candidate["route"], candidate["recipe_version"],
                            E.material_descriptor(context_descriptor(config)),
                            config["harness_version"])


def generations(config, candidate):
    """The generation keys a candidate's episodes may carry.

    Antigravity runs were recorded until 2026-10-19 with the effort-suffixed
    model slug (`gemini-4-argon-high`) as their release, while every population
    names the family (`gemini-4-argon`); those episodes count under the family.
    """
    keys = [generation(config, candidate)]
    if candidate["route"] == "antigravity-run":
        effort = candidate["option"].rsplit("/", 1)[-1]
        keys.append(E.generation_key(candidate["release"] + "-" + effort, candidate["route"],
                                     candidate["recipe_version"],
                                     E.material_descriptor(context_descriptor(config)),
                                     config["harness_version"]))
    return keys


def statistics(store, config, candidate):
    """Aggregate only the joined prefix; never load the historical corpus into a prompt."""
    keys = generations(config, candidate)
    keys += keys[-1:] * (2 - len(keys))  # fixed arity for the IN list
    args = (config["execution_client"], config["task_type"], candidate["option"], *keys)
    # Native receipts can arrive in completion order. The episode's SQLite
    # rowid was fixed by prepare before any outcome; use that order, not the
    # order in which adapters happened to register their completed launches.
    # Until an actual identity arrives, an earlier pending proposal might
    # become any candidate via override, so conservatively block its context.
    family = candidate["option"].split("/")[0]
    catalogue_clause = ""
    catalogue_args = ()
    if family in E.CODEX_CURRENT_RELEASES:
        catalogue_clause = " AND " + E.CODEX_OPPORTUNITY_RELEASE + "=?"
        catalogue_args = (*E.codex_opportunity_args(family), candidate["release"])
    unknown_before = store.conn.execute("""SELECT MIN(e.rowid) FROM episodes e
        JOIN fit_opportunities o USING(episode_id) WHERE e.execution_client=?
        AND e.task_type=? AND e.context=? AND e.recipe_version=?
        AND e.owner_option IS NULL AND o.status='pending'""" + catalogue_clause,
        (config['execution_client'], config['task_type'], E._dump(context_descriptor(config)),
         candidate['recipe_version'], *catalogue_args)).fetchone()[0]
    cutoff = unknown_before if unknown_before is not None else 9223372036854775807
    rows = store.conn.execute("""WITH population AS (
        SELECT e.*, e.rowid AS dispatch_order, COALESCE((SELECT SUM(CAST(s.amount_tokens AS REAL)) FROM spend_ledger s
          WHERE s.episode_id=e.episode_id AND s.amount_tokens!='null'),0) AS cost,
          COALESCE((SELECT SUM(a.accepted_work) FROM acceptances a WHERE a.episode_id=e.episode_id
          AND NOT EXISTS (SELECT 1 FROM acceptances b WHERE b.correction_of=a.accept_id)),0) AS work
        FROM episodes e WHERE execution_client=? AND task_type=? AND owner_option=? AND owner_generation IN (?,?)
      ), prefix AS (SELECT * FROM population WHERE dispatch_order < MIN(?,COALESCE(
          (SELECT MIN(dispatch_order) FROM population WHERE status!='closed' OR usage_complete!=1), 9223372036854775807)))
      SELECT COUNT(*) AS n, COALESCE(SUM(work),0) AS work, COALESCE(SUM(cost),0) AS cost,
        COALESCE(SUM(work*work),0) AS w2, COALESCE(SUM(cost*cost),0) AS c2,
        COALESCE(MAX(cost),0) AS maxcost FROM prefix""", (*args, cutoff)).fetchone()
    n = rows["n"]
    return Moments(n, rows["work"], rows["cost"],
                   max(0, rows["w2"] - rows["work"]**2/n) if n else 0,
                   max(0, rows["c2"] - rows["cost"]**2/n) if n else 0, rows["maxcost"])


def _budget_scope(store, policy_id):
    # A migration chain shares one allowance and one opportunity clock.
    scope = [policy_id]
    while parent := _predecessor(store, scope[0]):
        scope.insert(0, parent)
    while child := _successor(store, scope[-1]):
        scope.append(child)
    return scope


def _budget(store, policy_id, config):
    # Aggregate on disk: normal dispatch never loads lifetime rows into memory.
    # Usage already mirrors into the spend ledger, so only that ledger counts.
    cte = """WITH population AS (
      SELECT ROW_NUMBER() OVER (ORDER BY o.rowid) AS position, o.policy_id, o.status, e.owner_option, e.status AS episode_status,
        json_extract(o.decision,'$.actual') AS selected,
        json_extract(o.decision,'$.actual_exploration') AS trial,
        json_extract(o.decision,'$.reservation') AS reservation,
        COALESCE((SELECT SUM(CAST(s.amount_tokens AS REAL)) FROM spend_ledger s
          WHERE s.episode_id=o.episode_id AND s.amount_tokens!='null'),0) AS cost,
        EXISTS(SELECT 1 FROM spend_ledger s WHERE s.episode_id=o.episode_id AND s.amount_tokens='null') AS unknown
      FROM fit_opportunities o LEFT JOIN episodes e ON e.episode_id=o.episode_id
      WHERE policy_id IN (SELECT value FROM json_each(?))
    ) """
    scope = (encode(_budget_scope(store, policy_id)),)
    row = store.conn.execute(cte + """SELECT
      COALESCE(SUM(CASE WHEN trial AND status!='cancelled' THEN cost ELSE 0 END),0) AS spent,
      COALESCE(SUM(CASE WHEN NOT trial OR status='cancelled' THEN cost ELSE 0 END),0) AS normal,
      COALESCE(SUM(CASE WHEN trial AND status!='cancelled' AND episode_status!='closed'
                       THEN MAX(0,reservation-cost) ELSE 0 END),0) AS reserved,
      COALESCE(SUM(CASE WHEN trial AND status!='cancelled' AND episode_status!='closed' THEN 1 ELSE 0 END),0) AS concurrent,
      COALESCE(MAX(CASE WHEN trial AND status!='cancelled' THEN position ELSE 0 END),0) AS last,
      COALESCE(SUM(CASE WHEN trial AND status!='cancelled' THEN 1 ELSE 0 END),0) AS count,
      COALESCE(MAX(CASE WHEN trial AND status!='cancelled' THEN unknown ELSE 0 END),0) AS unknown
      FROM population""", scope).fetchone()
    counts = store.conn.execute(cte + """SELECT COALESCE(owner_option,selected) AS option,
      SUM(CASE WHEN owner_option IS NOT NULL THEN 1 ELSE 0 END) AS launched,
      SUM(CASE WHEN owner_option IS NULL AND status='pending' THEN 1 ELSE 0 END) AS pending
      FROM population WHERE policy_id=? GROUP BY option""", (*scope, policy_id)).fetchall()
    trials = {r['option']: r['launched'] for r in counts}
    pending = {r['option']: r['pending'] for r in counts}
    allowance = config.get('seed_allowance',0) + config.get('learning_fraction',.1)*row['normal']
    return (Budget(allowance,row['spent'],row['reserved'],row['concurrent'],1,bool(row['unknown'])),
            row['last'],row['count'],trials,pending)


def prepare(store, episode_id, policy_id, milestones, master_client, opportunity_ref, features=None):
    """One idempotent genuine ordinary-work opportunity, before any model outcome."""
    if not opportunity_ref:
        raise RuntimeError("ordinary-work reference required; recommendation queries are not opportunities")
    request = dict(episode_id=episode_id, policy_id=policy_id, milestones=milestones,
                   master_client=master_client, opportunity_ref=opportunity_ref, features=features or {})
    with E._write_txn(store.conn):
        prior = store.conn.execute("SELECT * FROM fit_opportunities WHERE episode_id=?", (episode_id,)).fetchone()
        if prior:
            previous_request = json.loads(prior["request"])
            previous_request.setdefault("features", {})
            if request["policy_id"] == prior["policy_id"]:
                request["policy_id"] = previous_request["policy_id"]
            elif request["policy_id"] != previous_request["policy_id"]:
                current, _ = _current_population(store, request["policy_id"])
                if current["policy_id"] == prior["policy_id"]:
                    request["policy_id"] = previous_request["policy_id"]
            if encode(previous_request) != encode(request):
                raise E.ConflictError("opportunity id reused with changed task")
            return json.loads(prior["decision"])
        policy, config = _current_population(store, policy_id)
        policy_id = policy["policy_id"]
        if (features or {}) != config.get("context_features", {}):
            raise RuntimeError("task features differ from this fixed context; choose another policy population")
        seq = store.conn.execute("SELECT COUNT(*)+1 FROM fit_opportunities "
                                 "WHERE policy_id IN (SELECT value FROM json_each(?))",
                                 (encode(_budget_scope(store, policy_id)),)).fetchone()[0]
        candidates = [Candidate(c["option"], c.get("token_bound"), c["prior_tokens"],
                                 c.get("bound_assumption", "unavailable")) for c in config["candidates"]]
        moments = {c["option"]: statistics(store, config, c) for c in config["candidates"]}
        budget, last, count, trials, pending = _budget(store, policy_id, config)
        decision = choose(candidates, moments, policy["incumbent"], opportunity=seq,
                           last_exploration=last, exploration_count=count, trials=trials,
                           pending=pending, budget=budget, delta=config.get("delta", .05))
        d = asdict(decision)
        # JSON has no infinity; keep the diagnostic explicit and standard.
        for interval in d["intervals"].values():
            if math.isinf(interval["upper"]):
                interval["upper"] = None
        actual = decision.selected if policy["mode"] == "active" else config["default"]
        d.update(actual=actual, actual_exploration=decision.exploration and policy["mode"] == "active",
                 mode=policy["mode"], opportunity=seq, policy_id=policy_id, episode_id=episode_id,
                 budget=asdict(budget), selection_probability=1.0,
                 eligible_options=[c["option"] for c in config["candidates"]])
        candidate = next(c for c in config["candidates"] if c["option"] == actual)
        d["release"] = candidate["release"]
        if config["execution_client"] == "codex":
            d["codex_releases"] = dict(E.CODEX_CURRENT_RELEASES)
        E.create_episode(store, episode_id, config["execution_client"], config["task_type"],
                          milestones, candidate["recipe_version"], master_client,
                          context=context_descriptor(config), route=candidate["route"])
        E.propose(store, episode_id, episode_id, actual, candidate["prior_tokens"])
        if d["actual_exploration"]:
            E.reserve(store, episode_id, episode_id, decision.reservation, "expected allowance only")
        store.conn.execute("INSERT INTO fit_opportunities VALUES (?,?,?,?,?,?,?)",
                           (episode_id, policy_id, seq, encode(request), encode(d), "pending", ""))
        if policy["mode"] == "active":
            store.conn.execute("UPDATE fit_policies SET incumbent=? WHERE policy_id=?",
                               (decision.incumbent, policy_id))
    reconcile(store)
    return d


def _context(store, episode_id):
    row = store.conn.execute("SELECT * FROM fit_opportunities WHERE episode_id=?", (episode_id,)).fetchone()
    if not row:
        raise RuntimeError(f"opportunity {episode_id!r} has not arrived")
    _, config = _policy(store, row["policy_id"])
    return dict(row), config, json.loads(row["decision"])


def _launch(store, receipt, *, native_usage=None):
    episode = receipt["episode_id"]
    row, config, decision = _context(store, episode)
    if row["status"] == "cancelled":
        raise RuntimeError("cancelled before launch; explicitly reconcile the cancellation first")
    attempt = receipt.get("attempt_index", 1)
    if type(attempt) is not int or attempt < 1:
        raise RuntimeError("attempt_index must be a positive predeclared attempt position")
    if attempt > 1 and not store.conn.execute("SELECT 1 FROM events WHERE event_id=?",
            (f"runtime-attempt:{episode}:{attempt-1}",)).fetchone():
        raise RuntimeError("earlier attempt identity has not arrived; retain fallback feedback pending")
    E._record_event(store.conn, f"runtime-attempt:{episode}:{attempt}", "runtime.attempt",
                    {"episode_id": episode, "attempt_index": attempt, "run_id": receipt["run_id"]})
    actual = receipt["option"]
    if actual != decision["actual"] and not receipt.get("override_reason"):
        raise RuntimeError("actual launch differs from proposal: override reason required")
    family, effort = actual.split("/")
    # Actual release and route come from the adapter receipt, never the proposal.
    E.register_launch(store, receipt["run_id"], episode, family, effort, receipt["route"],
                      receipt["harness_version"], [c["option"] for c in config["candidates"]],
                      receipt.get("capability_exclusions"), receipt.get("override_reason", ""), receipt["release"],
                      native_usage=native_usage)
    store.conn.execute("UPDATE fit_opportunities SET status='launched' WHERE episode_id=?", (episode,))


def _receipt(store, receipt):
    """Normalized native/broker receipt: actual launch plus usage and terminal."""
    native_usage = None
    if receipt.get("usage_complete") and receipt.get("usage_evidence"):
        native_usage = [s["usage"] for s in receipt.get("segments", [])]
    _launch(store, receipt, native_usage=native_usage)
    run, episode = receipt["run_id"], receipt["episode_id"]
    for segment in receipt.get("segments", []):
        if segment.get("resolves_missing"):
            E.resolve_missing_usage(store, segment["id"], episode, run,
                                    segment["usage"], segment.get("evidence", ""))
        else:
            E.record_usage(store, segment["id"], episode, segment["usage"], run_id=run)
    if receipt.get("terminal"):
        E.record_attempt(store, receipt["receipt_id"] + ":terminal", run, receipt["terminal"],
                         receipt.get("detail", ""))
    if receipt.get("usage_complete"):
        if not receipt.get("usage_evidence"):
            raise RuntimeError("complete usage must cite adapter evidence")
        E.mark_run_usage_final(store, run, event_id=receipt["receipt_id"] + ":usage-final")
    else:
        store.conn.execute("UPDATE launches SET usage_final_count=NULL WHERE run_id=?", (run,))
        E._reopen(store.conn, episode)


def _accept(store, receipt):
    episode = receipt["episode_id"]
    _context(store, episode)
    # Combined native adapter: the normal acceptance imports the actual run.
    for run in receipt.get("runs", []):
        _receipt(store, {**run, "episode_id": episode})
    for segment in receipt.get("master_segments", []):
        E.record_master_segment(store, segment["id"], segment["client"], segment["usage"])
        E.allocate_shared(store, segment["id"] + ":" + episode, episode, segment["id"],
                           segment["weight"], "verification")
    credits = receipt.get("milestones", [])
    declared = json.loads(E.get_episode(store, episode)["work_credits"])
    amounts = {E._credit_name(c): c["credit"] for c in declared}
    if any(m not in amounts for m in credits):
        raise RuntimeError("acceptance credits undeclared work")
    if not receipt.get("verification_ref"):
        raise RuntimeError("master acceptance needs its verification reference")
    E.record_acceptance(store, receipt["receipt_id"], episode, receipt["verdict"],
                        sum(amounts[m] for m in credits), receipt["verifier"], receipt["worker_ref"],
                        correction_of=receipt.get("correction_of"), milestones=credits,
                        verification_ref=receipt["verification_ref"])


def submit(store, receipt):
    """Durably retain even out-of-order feedback; same id + changed payload refuses."""
    key = receipt.get("receipt_id")
    if not key or receipt.get("kind") not in {"launch", "run", "accept"}:
        raise RuntimeError("receipt_id and kind launch/run/accept required")
    payload = encode(receipt)
    with E._write_txn(store.conn):
        prior = store.conn.execute("SELECT * FROM fit_inbox WHERE receipt_id=?", (key,)).fetchone()
        if prior and prior["payload"] != payload:
            raise E.ConflictError("receipt id reused with different bytes")
        if not prior:
            if receipt.get("supersedes"):
                old = store.conn.execute("SELECT * FROM fit_inbox WHERE receipt_id=?", (receipt["supersedes"],)).fetchone()
                if not old or old["status"] != "pending":
                    raise RuntimeError("only an unapplied pending receipt may be superseded")
                old_payload = json.loads(old["payload"])
                if any(old_payload.get(k) != receipt.get(k) for k in ("episode_id", "kind")):
                    raise RuntimeError("inbox correction must stay in its episode and kind")
            if receipt.get("episode_id"):
                E._reopen(store.conn, receipt["episode_id"])
            store.conn.execute("INSERT INTO fit_inbox VALUES (?,?, 'pending','',?,'')", (key, payload, E._now()))
    reconcile(store)
    return dict(store.conn.execute("SELECT receipt_id,status,error FROM fit_inbox WHERE receipt_id=?", (key,)).fetchone())


def reconcile(store, limit=100):
    """Retry durable delayed receipts; atomically apply each or preserve its error.

    A blocked row never blocks unrelated rows. Reconciliation is bounded per
    pass, and the health view reports the remainder. No receipt is evicted.
    """
    if type(limit) is not int or limit < 1 or limit > 10000:
        raise RuntimeError("reconciliation limit must be in 1..10000")
    rows = store.conn.execute("SELECT * FROM fit_inbox WHERE status='pending' ORDER BY attempted_at,created_at,receipt_id LIMIT ?",
                              (limit,)).fetchall()
    for row in rows:
        receipt = json.loads(row["payload"])
        try:
            with E._write_txn(store.conn):
                {"launch": _launch, "run": _receipt, "accept": _accept}[receipt["kind"]](store, receipt)
                if receipt.get("supersedes"):
                    old = store.conn.execute("SELECT status FROM fit_inbox WHERE receipt_id=?", (receipt["supersedes"],)).fetchone()
                    if not old or old["status"] != "pending":
                        raise RuntimeError("pending receipt was already replaced; correction cannot fork")
                    store.conn.execute("UPDATE fit_inbox SET status='superseded' WHERE receipt_id=?", (receipt["supersedes"],))
                    E._record_event(store.conn, "inbox-correction:" + row["receipt_id"], "inbox.supersede",
                                    {"receipt_id": row["receipt_id"], "supersedes": receipt["supersedes"]})
                store.conn.execute("UPDATE fit_inbox SET status='applied',error='' WHERE receipt_id=?", (row["receipt_id"],))
        except (E.EpisodeError, KeyError, TypeError, ValueError) as exc:
            with E._write_txn(store.conn):
                store.conn.execute("UPDATE fit_inbox SET error=?,attempted_at=? WHERE receipt_id=?", (str(exc), E._now(), row["receipt_id"]))
    # Acceptance may precede final worker usage. Its one master action persists;
    # later adapter evidence closes the join automatically, without reacceptance.
    accepted = store.conn.execute("""SELECT e.episode_id FROM episodes e JOIN fit_opportunities o USING(episode_id)
       WHERE e.status!='closed' AND EXISTS (SELECT 1 FROM acceptances a WHERE a.episode_id=e.episode_id)
       ORDER BY o.reconciled_at,e.created_at,e.episode_id LIMIT ?""", (limit,)).fetchall()
    for row in accepted:
        episode = row["episode_id"]
        with E._write_txn(store.conn):
            store.conn.execute("UPDATE fit_opportunities SET reconciled_at=? WHERE episode_id=?", (E._now(), episode))
        _try_close(store, episode)
    return health(store, limit)


def _try_close(store, episode):
    """Close one accepted episode if its evidence is complete; return the refusal, if any."""
    if store.conn.execute("SELECT 1 FROM fit_inbox WHERE status='pending' AND json_extract(payload,'$.episode_id')=?",
                           (episode,)).fetchone():
        return "a receipt for this episode is still pending"
    try:
        with E._write_txn(store.conn):
            if not store.conn.execute("SELECT 1 FROM launches WHERE episode_id=?", (episode,)).fetchone():
                return "no run receipt"
            revision = store.conn.execute("SELECT COUNT(*) FROM fit_inbox WHERE json_extract(payload,'$.episode_id')=?", (episode,)).fetchone()[0]
            E.finalize_episode(store, episode, "master-acceptance-reconciler", "joined normal master acceptance",
                               event_id=f"runtime-close:{episode}:{revision}")
            if store.conn.execute("SELECT 1 FROM reservations WHERE reservation_id=? AND status='open'", (episode,)).fetchone():
                E.release_reservation(store, episode, "consumed")
    except E.EpisodeError as exc:
        return str(exc)  # Compact health exposes the incomplete join, never a fake zero.
    return None


def cancel(store, episode_id, reason):
    """Cancel a never-launched proposal; actual attempts must retain their spend."""
    if not reason:
        raise RuntimeError("cancellation reason required")
    with E._write_txn(store.conn):
        _context(store, episode_id)
        if store.conn.execute("SELECT 1 FROM launches WHERE episode_id=?", (episode_id,)).fetchone():
            raise RuntimeError("launched episode needs terminal and acceptance, not proposal cancellation")
        if E._record_event(store.conn, "cancel:" + episode_id, "opportunity.cancel", {"episode_id": episode_id, "reason": reason}):
            store.conn.execute("UPDATE fit_opportunities SET status='cancelled' WHERE episode_id=?", (episode_id,))
            if store.conn.execute("SELECT 1 FROM reservations WHERE reservation_id=?", (episode_id,)).fetchone():
                E.release_reservation(store, episode_id, "cancelled")
    return {"episode_id": episode_id, "status": "cancelled"}


def closure(store, episode_id):
    """Whether an episode closed, and if not, the evidence it still lacks.

    An acceptance alone never scores a run: the selector counts only closed
    episodes, which also need the worker's launch and final usage. Report the
    gap at acceptance time so a missing run receipt is visible, not silent.
    """
    episode = E.get_episode(store, episode_id)
    if episode["status"] != "closed" and store.conn.execute(
            "SELECT 1 FROM acceptances WHERE episode_id=?", (episode_id,)).fetchone():
        refusal = _try_close(store, episode_id)  # do not wait for the bounded reconciler pass
        episode = E.get_episode(store, episode_id)
    else:
        refusal = None
    if episode["status"] == "closed":
        return {"episode_status": "closed"}
    missing = []
    launches = store.conn.execute("SELECT run_id, usage_final_count FROM launches WHERE episode_id=?",
                                  (episode_id,)).fetchall()
    if not launches:
        missing.append("no run receipt: pass the worker's run (claude_code_sources, antigravity_runs, "
                       "codex_sources) or launch it with --episode so its broker or wrapper records it")
    elif any(row["usage_final_count"] is None for row in launches):
        missing.append("run usage not final")
    if int(episode["verification_required"]) and not E._verification_known(store.conn, episode_id):
        missing.append("no verification cost: pass the master's verification window "
                       "(claude_code_master_windows, codex_master_windows or master_segments)")
    if not store.conn.execute("SELECT 1 FROM acceptances WHERE episode_id=?", (episode_id,)).fetchone():
        missing.append("no acceptance")
    return {"episode_status": episode["status"], "missing": missing or [refusal or "see model-fit episode health"]}


def health(store, limit=100):
    integrity = store.conn.execute("PRAGMA quick_check").fetchone()[0]
    pending = [dict(r) for r in store.conn.execute(
        "SELECT receipt_id,error FROM fit_inbox WHERE status='pending' ORDER BY created_at LIMIT ?", (limit,))]
    return {"integrity": integrity, "episodes": store.conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0],
            "closed": store.conn.execute("SELECT COUNT(*) FROM episodes WHERE status='closed'").fetchone()[0],
            "inbox_pending": store.conn.execute("SELECT COUNT(*) FROM fit_inbox WHERE status='pending'").fetchone()[0],
            "pending": pending, "joins": E.reconcile(store, limit),
            "policies": [dict(r) for r in store.conn.execute("SELECT policy_id,mode,incumbent FROM fit_policies")],
            "capabilities": {
                "codex-native": "combined actual-source and master-window acceptance",
                "muse-broker": "automatic parent usage; auxiliary costs incomplete",
                "luna-reserve-broker": "automatic identity/terminal; cumulative usage needs windows",
                "other-routes": "normalized receipts; automatic extraction unavailable"},
            "legacy": "preserved separately; no statistical import"}


def table(store, policy_id):
    row, config = _policy(store, policy_id)
    budget, last, count, trials, pending = _budget(store, policy_id, config)
    return {"policy_id": policy_id, "mode": row["mode"], "incumbent": row["incumbent"],
            "budget": asdict(budget), "last_exploration": last, "explorations": count,
            "candidates": [{"option": c["option"], "moments": asdict(statistics(store, config, c)),
                            "launched": trials.get(c["option"], 0), "pending": pending.get(c["option"], 0)}
                           for c in config["candidates"]]}
