#!/usr/bin/env python3
"""plan-swarm: ADR-first planning swarm on Orca with autonomous decision-maker.

The coordinator (the user's session) aligns on the user's need, drafts an ADR,
and gets one upfront draft approval. Exploration rounds then run autonomously
with zero mid-exploration interruptions: explorer sessions verify facts against
the codebase, a challenger finds open decisions and simpler alternatives, and
an independent decision-maker (prompted by script from GitLab work items,
primary findings, and decision history) settles open decisions with explicit
tradeoffs and non-selected options. Once converged, the user gets one full
design review document (`design-review.md` + ADR) to accept or bulk-override
in a single sitting. The result is an accepted ADR, committed decision context
doc, and an imple-swarm plan.

Reuses imple-swarm's launcher, work-item fetcher, and prompt helpers, so the
imple-swarm skill must be installed next to this one.

  config init|show|argv ROLE      per-role harness config
  doctor                          check Orca, harness CLIs, skills, imple-swarm
  delivery-scan                   where this repo delivers work (default branch,
                                  release trains, written conventions)
  init --epic SLUG --target B --deliver M
                                  epic branch + worktree off the target, Orca Run
  init --epic SLUG --from-research-swarm R
                                  continue on research R's branch, worktree and
                                  delivery; its report seeds the ADR
  work-item add|fetch|show        attach and fetch GitLab issues, MRs, project ID, epics
  researches                      accepted research-swarm reports for this repo
  adr-new --epic SLUG --title T   create docs/adr/NNNN-<slug>.md from the template
  approve-draft --epic SLUG       the user approved the draft; autonomous rounds start
  explore --epic SLUG             launch one explorer per area of the next round
  finding --epic --round --area   record an explorer's findings (explorer calls)
  challenge --epic SLUG           launch the challenger for the current round
  challenge-record --epic --round record the challenger's report (challenger calls)
  decide --epic SLUG              launch ONE decision-maker batch at a time (≤8 items,
                                  queued sequentially so later batches see earlier DEC-n;
                                  any accepts_loss item auto-spins out to a 1-item audit)
  sub-explore --epic --batch      emit read-only explorer subagents (decision-maker calls)
  sub-explorer-finding ...        record a sub-explorer's findings JSON (explorer calls)
  sub-explore-status ...          show sub-explorer status for a decision batch
  decision-record --epic --batch  validate and record decision-maker JSON batch
  decisions --epic SLUG           list or inspect recorded DEC-<n> decisions
  ack-loss --epic --id --note     record explicit user confirmation on an accepts_loss decision
  override --epic --id DEC-N      record a human bulk-review override on a decision
  better-review --epic SLUG       launch fresh root-cause audit on converged ADR + code
  better-record --epic --file     validate and record better-reviewer JSON audit
  review-doc --epic SLUG          generate the full bulk design review document
  round-status --epic SLUG        what each session of the round reported
  attention --epic SLUG           sessions running long, explorers coming back
                                  empty, rounds that stop converging
  steer --epic --area A|--challenger --file F
                                  your direction to a struggling session
  close-round --epic SLUG         count what is new, decide converged or not
  accept --epic SLUG              the user accepted the ADR (commits ADR + review doc)
  handoff --epic SLUG             validate the imple-swarm plan, print how to run it
  cleanup --epic SLUG             release every session of this planning run
  status --epic SLUG              one screen summary
"""
import argparse
import concurrent.futures as cf
import contextlib
import datetime as dt
import fcntl
import importlib.util
import json
import os
import re
import shlex
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
NAME = "plan-swarm"
LAUNCH_ROLES = ("explorer", "challenger", "decision-maker", "better-reviewer")
FINDING_KINDS = ("confirms", "contradicts", "new_fact", "unknown", "alternative", "risk")
NEW_KINDS = set(FINDING_KINDS) - {"confirms"}
PLAN_DECISION_KINDS = ("open_decision", "alternative", "contradiction", "risk", "design_issue")
CONFIDENCE_LEVELS = ("high", "medium", "low")

DEFAULT_CONFIG = {
    "_doc": "plan-swarm role config; same keys as imple-swarm.json. harness: "
            "claude | codex | agy | pi. surface: chat | terminal (mode applies to "
            "terminal). The coordinator is the session you run the skill in "
            "(or open with `start`).",
    "defaults": {"harness": "claude", "model": "opus", "effort": "high",
                 "surface": "chat", "mode": "yolo", "start_args": []},
    "roles": {
        "coordinator": {"harness": "claude", "model": "opus", "effort": "high"},
        "explorer": {"harness": "claude", "model": "opus", "effort": "medium"},
        "challenger": {"harness": "agy", "model": "gemini-4-neon", "effort": "high"},
        "decision-maker": {"harness": "claude", "model": "opus", "effort": "high"},
        "better-reviewer": {"harness": "agy", "model": "gemini-4-neon", "effort": "high"},
    },
    "limits": {"max_rounds": 4, "max_parallel_explorers": 4,
               "max_decision_explorers": 4,
               "max_decisions_per_batch": 8,
               "auto_trust_swarm_folders": True,
               # `attention` flags a session that has not reported after this long
               "expected_explorer_min": 20, "expected_challenger_min": 20,
               "expected_decision_maker_min": 20,
               "expected_better_reviewer_min": 20},
}


def load_imple_swarm():
    cands = [os.environ.get("IMPLE_SWARM_DIR"), SKILL_DIR.parent / "imple-swarm"]
    for c in cands:
        if c and (Path(c) / "scripts" / "swarm.py").exists():
            path = Path(c) / "scripts" / "swarm.py"
            spec = importlib.util.spec_from_file_location("imple_swarm", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    sys.exit("plan-swarm: the imple-swarm skill must be installed next to this "
             f"one ({SKILL_DIR.parent / 'imple-swarm'}), or set IMPLE_SWARM_DIR")


sw = load_imple_swarm()
sw.use_profile(NAME, LAUNCH_ROLES, DEFAULT_CONFIG, SKILL_DIR / "references" / "roles",
               Path(__file__).resolve())
die, read_json, write_json, now, git = sw.die, sw.read_json, sw.write_json, sw.now, sw.git


# ---------------------------------------------------------------- state

def epic_json(epic):
    return read_json(sw.state_dir(epic) / "epic.json")


def update_epic(epic, **upd):
    e = epic_json(epic)
    e.update(upd)
    write_json(sw.state_dir(epic) / "epic.json", e)
    return e


def round_dir(epic, r):
    return sw.state_dir(epic) / "rounds" / str(r)


def current_round(epic):
    rd = sw.state_dir(epic) / "rounds"
    nums = [int(p.name) for p in rd.iterdir() if p.name.isdigit()] if rd.exists() else []
    return max(nums) if nums else 0


def adr_path(epic):
    e = epic_json(epic)
    if not e.get("adr"):
        die("no ADR yet; run `adr-new` first")
    return Path(e["workspace"]) / e["adr"]


def adr_status(text):
    m = re.search(r"^\s*-?\s*\**Status\**:?\**\s*:?\s*([A-Za-z]+)", text, re.M | re.I)
    return m.group(1).capitalize() if m else None


# ---------------------------------------------------------------- setup

RESEARCH_STATE = Path(os.environ.get(
    "RESEARCH_SWARM_STATE_DIR",
    Path.home() / ".local" / "state" / "molin-orca-plugins" / "research-swarm"))


def cmd_researches(a):
    """Accepted research-swarm reports for this repo."""
    repo = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    rows = 0
    for p in sorted(RESEARCH_STATE.glob("*/epic.json")) if RESEARCH_STATE.exists() else []:
        r = read_json(p)
        if r.get("phase") != "accepted" or (not a.all and r.get("repo") != repo):
            continue
        rows += 1
        print(f"{r['epic']:<24} {r.get('title', ''):<40} report {r.get('report')} · "
              f"branch {r.get('branch')} -> {(r.get('delivery') or {}).get('target', '?')}")
    if not rows:
        print("no accepted research-swarm reports" + ("" if a.all else " for this repo"))


def cmd_init(a):
    if not a.from_research_swarm:
        return sw.cmd_init(a)
    d = sw.state_dir(a.epic, must_exist=False)
    if (d / "epic.json").exists():
        print(f"exists: {d}")
        return
    r = read_json(RESEARCH_STATE / a.from_research_swarm / "epic.json")
    if r.get("phase") != "accepted":
        die(f"research {a.from_research_swarm} is {r.get('phase')}; its report must "
            "be accepted first")
    dl, ws = r["delivery"], r["workspace"]
    if not a.dry_run and git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws) != dl["epic_branch"]:
        die(f"research worktree {ws} is not on {dl['epic_branch']}")
    res = sw.orca(["orchestration", "run-create", "--objective",
                   f"plan-swarm {a.epic}: {a.title or r.get('title') or a.epic}"], a.dry_run)
    write_json(d / "epic.json", {
        "epic": a.epic, "title": a.title or r.get("title") or a.epic, "created": now(),
        "workspace": ws, "repo": r.get("repo"), "branch": dl["epic_branch"],
        "base_commit": git("rev-parse", "HEAD", cwd=ws) or dl.get("base_commit"),
        "delivery": dl, "research": r.get("report"),
        "research_source": f"research-swarm:{a.from_research_swarm}",
        "run": sw.extract_id(res, "run", a.dry_run, "<run-id>"),
        "config": sw.load_config()})
    (d / "briefs").mkdir(parents=True, exist_ok=True)
    (d / "decisions").mkdir(parents=True, exist_ok=True)
    sw.ensure_context(a.epic, a.title, RESEARCH_STATE / a.from_research_swarm / "context.md")
    if any(getattr(a, k, None) for k in ("work_item", "gitlab_project",
                                          "gitlab_issue", "gitlab_mr", "gitlab_epic")):
        wi = sw._load_local("work_items")
        try:
            refs = wi.build_refs(
                urls=a.work_item or (), project=a.gitlab_project,
                group=a.gitlab_group, issues=a.gitlab_issue or (),
                mrs=a.gitlab_mr or (), epics=a.gitlab_epic or (),
                host=a.gitlab_host, cwd=ws if not a.dry_run else os.getcwd())
            store, errs = wi.sync_work_items(
                d / "work-items.json", refs,
                fetch=not (a.dry_run or getattr(a, "no_fetch_work_items", False)),
                allow_partial=True)
            print(f"work items: {len(store['refs'])} registered, {len(store['items'])} fetched"
                  + (f" ({len(errs)} error(s))" if errs else ""), file=sys.stderr)
        except Exception as e:
            print(f"warning: could not register work items: {e}", file=sys.stderr)
    print(d)
    print(f"continuing on research branch {dl['epic_branch']} in {ws}; delivers to "
          f"{dl['target']} by {dl['method']}. Research report: {r.get('report')}")

def cmd_doctor(a):
    print(f"ok   imple-swarm launcher {Path(sw.__file__).resolve()}")
    sw.cmd_doctor(a)


def cmd_adr_new(a):
    e = epic_json(a.epic)
    if e.get("adr"):
        die(f"this epic already has {e['adr']}")
    ws = Path(e["workspace"])
    rel = sw.find_adr_dir(ws)
    d = ws / rel
    d.mkdir(parents=True, exist_ok=True)
    nums = [int(m.group(1)) for p in d.iterdir()
            if (m := re.match(r"(\d{3,4})-", p.name))]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", a.title.lower()).strip("-")[:60]
    path = d / f"{num:04d}-{slug}.md"
    tmpl = (SKILL_DIR / "references" / "adr-template.md").read_text()
    path.write_text(tmpl.replace("{{NUMBER}}", f"{num:04d}")
                    .replace("{{TITLE}}", a.title)
                    .replace("{{DATE}}", now()[:10])
                    .replace("{{EPIC}}", a.epic))
    update_epic(a.epic, adr=str(path.relative_to(ws)), phase="drafting")
    print(path)
    ctx = sw.ensure_context(a.epic, a.title)
    print(f"{ctx} (fill in what the user already told you before `approve-draft`)")


def cmd_approve_draft(a):
    e = epic_json(a.epic)
    sw.require_context(a.epic, "exploration starts")
    text = adr_path(a.epic).read_text()
    snap = sw.state_dir(a.epic) / "adr-r0.md"
    snap.write_text(text)
    update_epic(a.epic, phase="exploring", draft_approved=now())
    print(f"draft approved; snapshot {snap}. Write the areas for round 1, then `explore`.")


# ---------------------------------------------------------------- rounds

def validate_areas(areas):
    errs = []
    if not isinstance(areas, list) or not areas:
        return ["areas must be a non-empty list"]
    ids = set()
    for i, ar in enumerate(areas):
        aid = ar.get("id")
        if not aid or not re.fullmatch(r"[A-Za-z0-9._-]+", aid):
            errs.append(f"area #{i}: id {aid!r} invalid")
        elif aid in ids:
            errs.append(f"duplicate area id {aid}")
        ids.add(aid)
        if not ar.get("title"):
            errs.append(f"area {aid}: title missing")
        if not (ar.get("claims") or ar.get("questions")):
            errs.append(f"area {aid}: needs claims to verify or questions to answer")
    return errs


def explorer_assignment(epic, r, area):
    e = epic_json(epic)
    prev = [str(p) for p in sorted((sw.state_dir(epic) / "rounds").glob("*/findings-*.json"))
            if int(p.parent.name) < r]
    return (f"Round **{r}**, area `{area['id']}`: {area['title']}\n\n"
            f"Workspace: `{e['workspace']}` (branch `{e['branch']}`)\n\n"
            f"ADR under review: `{adr_path(epic)}`\n\n" + sw.context_lines(epic, "the ADR's Decision log")
            + (f"Research report behind it: `{e['research']}`. Its findings were "
               "established with evidence; rely on them, and re-check one only if "
               "the code you read contradicts it.\n\n" if e.get("research") else "")
            + 
            f"Your area:\n\n```json\n{json.dumps(area, indent=2)}\n```\n\n"
            "Findings from earlier rounds (already folded into the ADR; do not "
            "report them again unless they turned out wrong):\n"
            + ("\n".join(f"- {p}" for p in prev) or "- none") + "\n")


def run_parallel(jobs, limit):
    """jobs: list of (label, fn). Returns {label: result or error string}."""
    out = {}
    with cf.ThreadPoolExecutor(max_workers=max(1, limit)) as ex:
        futs = {ex.submit(fn): label for label, fn in jobs}
        for f in cf.as_completed(futs):
            label = futs[f]
            try:
                out[label] = f.result()
            except SystemExit as e:
                out[label] = f"FAILED: {e}"
            except Exception as e:  # report, do not hide
                out[label] = f"FAILED: {type(e).__name__}: {e}"
    return out


def cmd_explore(a):
    e = epic_json(a.epic)
    if e.get("phase") != "exploring":
        die(f"epic is {e.get('phase')}; explore needs an approved draft "
            "(`approve-draft`) and the previous round closed")
    r = current_round(a.epic)
    if r and not (round_dir(a.epic, r) / "summary.json").exists():
        die(f"round {r} is not closed yet; run `close-round` first")
    r += 1
    limits = sw.load_config()["limits"]
    if r > limits["max_rounds"]:
        die(f"max_rounds ({limits['max_rounds']}) reached; ask the user whether to "
            "accept the ADR as is or allow more rounds (limits.max_rounds)")
    areas = read_json(a.areas)
    errs = validate_areas(areas)
    if errs:
        die("; ".join(errs))
    rd = round_dir(a.epic, r)
    rd.mkdir(parents=True, exist_ok=True)
    write_json(rd / "areas.json", areas)
    (rd / "adr-before.md").write_text(adr_path(a.epic).read_text())

    def job(area):
        brief = sw.write_brief(a.epic, f"explore-r{r}-{area['id']}", sw.render(
            "explorer", a.epic, area["id"], explorer_assignment(a.epic, r, area)))
        return sw.start_role("explorer", a.epic, f"{a.epic}/r{r}/{area['id']}: explore",
                             f"path:{e['workspace']}", a.dry_run, spec_file=brief)

    res = run_parallel([(ar["id"], (lambda ar=ar: job(ar))) for ar in areas],
                       limits["max_parallel_explorers"])
    for aid, out in sorted(res.items()):
        print(f"{aid}: " + (out if isinstance(out, str) else
                            f"dispatch {out.get('dispatch')} ({out.get('mode') or 'dry-run'})"))
    if any(isinstance(v, str) for v in res.values()):
        sys.exit(1)


def cmd_finding(a):
    rd = round_dir(a.epic, a.round)
    areas = {ar["id"] for ar in read_json(rd / "areas.json")}
    if a.area not in areas:
        die(f"area {a.area} is not in round {a.round}")
    rec = read_json(a.file)
    items = rec.get("findings")
    errs = []
    if not isinstance(items, list):
        errs.append("findings must be a list")
    else:
        for i, f in enumerate(items):
            if f.get("kind") not in FINDING_KINDS:
                errs.append(f"finding #{i}: kind must be one of {FINDING_KINDS}")
            if f.get("impact") not in ("decision", "detail"):
                errs.append(f"finding #{i}: impact must be decision or detail")
            if not f.get("statement"):
                errs.append(f"finding #{i}: statement missing")
            if not f.get("evidence"):
                errs.append(f"finding #{i}: evidence missing (path:line, command "
                            "output, doc link)")
    if not rec.get("summary"):
        errs.append("summary missing")
    if errs:
        die("; ".join(errs))
    rec.update(area=a.area, round=a.round, recorded=now())
    write_json(rd / f"findings-{a.area}.json", rec)
    new = [f for f in items if f["kind"] in NEW_KINDS and f["impact"] == "decision"]
    print(f"recorded {len(items)} finding(s), {len(new)} new and decision-relevant")


def round_state(epic, r):
    rd = round_dir(epic, r)
    areas = [ar["id"] for ar in read_json(rd / "areas.json")]
    done = {ar: (rd / f"findings-{ar}.json").exists() for ar in areas}
    chall = rd / "challenge.json"
    return rd, areas, done, (read_json(chall) if chall.exists() else None)


def cmd_challenge(a):
    e = epic_json(a.epic)
    r = current_round(a.epic)
    if not r:
        die("no round yet")
    rd, areas, done, chall = round_state(a.epic, r)
    missing = [ar for ar, ok in done.items() if not ok]
    if missing:
        die(f"round {r}: explorers still owe findings for {', '.join(missing)}")
    if chall:
        die(f"round {r} already has a challenge report")
    assignment = (f"Round **{r}**.\n\nWorkspace: `{e['workspace']}`\n\n"
                  f"ADR: `{adr_path(a.epic)}`\n\n" + sw.context_lines(a.epic, "the ADR's Decision log") +
                  "This round's findings:\n"
                  + "\n".join(f"- {rd / f'findings-{ar}.json'}" for ar in areas)
                  + "\n\nEarlier challenge reports:\n"
                  + ("\n".join(f"- {p}" for p in sorted(
                      (sw.state_dir(a.epic) / "rounds").glob("*/challenge.json"))) or "- none")
                  + "\n")
    brief = sw.write_brief(a.epic, f"challenge-r{r}",
                           sw.render("challenger", a.epic, None, assignment))
    out = sw.start_role("challenger", a.epic, f"{a.epic}/r{r}: challenge",
                        f"path:{e['workspace']}", a.dry_run, spec_file=brief)
    print(json.dumps({k: out.get(k) for k in ("command", "dispatch", "mode")}, indent=2))


def cmd_challenge_record(a):
    rd = round_dir(a.epic, a.round)
    rec = read_json(a.file)
    errs = []
    if rec.get("verdict") not in ("converged", "not_converged"):
        errs.append("verdict must be converged or not_converged")
    for key in ("open_decisions", "alternatives"):
        if not isinstance(rec.get(key), list):
            errs.append(f"{key} must be a list")
    for i, d in enumerate(rec.get("open_decisions") or []):
        if not (d.get("not_settled_by") or "").strip():
            errs.append(f"open decision #{i} ({d.get('topic', '?')}): not_settled_by "
                        "missing: name the closest context entry or Decision log row "
                        "and why it does not answer this (or 'nothing close')")
    if rec.get("verdict") == "converged" and rec.get("open_decisions"):
        errs.append("converged cannot carry open_decisions")
    if not rec.get("summary"):
        errs.append("summary missing")
    if errs:
        die("; ".join(errs))
    rec.update(round=a.round, recorded=now(),
               challenger=sw.role_settings(sw.load_config(), "challenger"))
    write_json(rd / "challenge.json", rec)
    print(f"round {a.round} challenge: {rec['verdict']}, "
          f"{len(rec['open_decisions'])} open decision(s), "
          f"{len(rec['alternatives'])} alternative(s)")


def round_counts(epic, r):
    rd, areas, done, chall = round_state(epic, r)
    findings = [f for ar in areas if done[ar]
                for f in read_json(rd / f"findings-{ar}.json")["findings"]]
    new = [f for f in findings if f["kind"] in NEW_KINDS and f["impact"] == "decision"]
    return {"round": r, "areas": len(areas), "reported": sum(done.values()),
            "findings": len(findings), "new_decision_findings": len(new),
            "by_kind": {k: sum(1 for f in findings if f["kind"] == k) for k in FINDING_KINDS},
            "challenge": chall["verdict"] if chall else None,
            "open_decisions": len(chall["open_decisions"]) if chall else None,
            "alternatives": len(chall["alternatives"]) if chall else None}


def round_batches(epic, r):
    """Return batch IDs launched for round `r` (supports sharded & loss-isolated batches)."""
    rd = round_dir(epic, r)
    bp = rd / "batches.json"
    if bp.exists():
        return read_json(bp).get("batches") or []
    if (batch_dir(epic, f"R{r}") / "request.json").exists():
        return [f"R{r}"]
    return []


def cmd_round_status(a):
    r = a.round or current_round(a.epic)
    if not r:
        print("no exploration round yet")
        return
    rd, areas, done, chall = round_state(a.epic, r)
    for ar in areas:
        print(f"  {ar:<16} {'reported' if done[ar] else 'waiting'}")
    print(f"  {'challenger':<16} {chall['verdict'] if chall else 'not started / waiting'}")
    for bid in round_batches(a.epic, r):
        breq = batch_dir(a.epic, bid) / "request.json"
        if breq.exists():
            b = read_json(breq)
            tag = (" [1-item loss audit]" if b.get("mode") in ("loss_audit", "round_loss")
                   else "")
            spun = b.get("spun_out_loss_batches") or []
            spun_str = (f" -> spun out {', '.join(spun)}" if spun else "")
            print(f"  {('decide:' + bid):<16} {b.get('status', 'open')}{tag}"
                  + (f" ({len(b.get('decision_ids') or [])} decision(s))"
                     if b.get("decision_ids") is not None and b.get("status") == "decided"
                     else "")
                  + spun_str)
    print(json.dumps(round_counts(a.epic, r), indent=2))


# ---------------------------------------------------------------- decision-maker & bulk review

def decisions_dir(epic):
    return sw.state_dir(epic) / "decisions"


def batch_dir(epic, bid):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", bid or ""):
        die(f"bad batch id {bid!r}")
    return decisions_dir(epic) / "batches" / bid


@contextlib.contextmanager
def decision_lock(epic):
    """Serialize DEC-<n> allocation and index/report updates across parallel batches."""
    dd = decisions_dir(epic)
    dd.mkdir(parents=True, exist_ok=True)
    with open(dd / ".lock", "w") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_decisions(epic):
    """Load every DEC-<n>.json in numeric order (canonical state including overrides)."""
    dd = decisions_dir(epic)
    if not dd.exists():
        return []
    files = sorted(dd.glob("DEC-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return [read_json(p) for p in files]


def superseded_by_map(items):
    """Return {old_dec_id: [new_dec_ids]} across all decisions."""
    out = {}
    for x in items:
        for old in x.get("supersedes") or []:
            out.setdefault(old, []).append(x["decision_id"])
    return out


def unacked_plan_loss_decisions(epic):
    """Active (not superseded, not user-overridden) decisions that accept data
    loss without explicit user acknowledgement."""
    items = load_decisions(epic)
    sup_map = superseded_by_map(items)
    return [x for x in items
            if x.get("accepts_loss")
            and x["decision_id"] not in sup_map
            and x.get("decided_by") != "user"
            and not x.get("loss_acknowledged")]


def better_review_dir(epic):
    return sw.state_dir(epic) / "better-review"


def save_decision_index(epic):
    """Rewrite decisions/index.jsonl from canonical DEC-*.json files so
    overrides are always reflected in Decision History and handoffs."""
    dd = decisions_dir(epic)
    dd.mkdir(parents=True, exist_ok=True)
    items = load_decisions(epic)
    lines = []
    for x in items:
        lines.append(json.dumps({
            "decision_id": x["decision_id"],
            "batch_id": x.get("batch_id"),
            "round": x.get("round"),
            "kind": x.get("kind"),
            "topic": x.get("topic"),
            "adr_section": x.get("adr_section"),
            "question": x.get("question"),
            "chosen_option": x.get("chosen_option"),
            "option_source": x.get("option_source", "provided"),
            "supersedes": x.get("supersedes") or [],
            "accepts_loss": bool(x.get("accepts_loss", False)),
            "loss_audit": x.get("loss_audit"),
            "loss_acknowledged": x.get("loss_acknowledged"),
            "loss_ack_note": x.get("loss_ack_note"),
            "decision": x.get("decision"),
            "answer": x.get("decision"),
            "rationale": x.get("rationale"),
            "tradeoffs": x.get("tradeoffs"),
            "non_selected_options": x.get("non_selected_options") or [],
            "facts": x.get("facts") or [],
            "confidence": x.get("confidence"),
            "reversibility": x.get("reversibility"),
            "decided_by": x.get("decided_by", "decision-maker"),
            "override_note": x.get("override_note"),
            "recorded": x.get("recorded"),
            "file": str(dd / f"{x['decision_id']}.json"),
        }))
    (dd / "index.jsonl").write_text("\n".join(lines) + ("\n" if lines else ""))


def next_decision_num(epic):
    items = load_decisions(epic)
    nums = [int(x["decision_id"].split("-")[1]) for x in items
            if re.fullmatch(r"DEC-\d+", x.get("decision_id") or "")]
    return (max(nums) + 1) if nums else 1


def next_adhoc_batch_id(epic):
    bd = decisions_dir(epic) / "batches"
    nums = []
    if bd.exists():
        for p in bd.iterdir():
            if p.is_dir() and re.fullmatch(r"A\d+", p.name):
                nums.append(int(p.name[1:]))
    return f"A{(max(nums) + 1) if nums else 1}"


def render_plan_history_md(epic):
    items = load_decisions(epic)
    if not items:
        return "_No prior decisions recorded for this planning run yet._\n"
    sup_map = superseded_by_map(items)
    lines = []
    for d in items:
        by = d.get("decided_by", "decision-maker")
        tag = " **[OVERRIDDEN BY USER]**" if by == "user" else ""
        if d.get("accepts_loss"):
            tag += " **[ACCEPTS LOSS]**"
        if d["decision_id"] in sup_map:
            tag += f" _(superseded by {', '.join(sup_map[d['decision_id']])})_"
        src = d.get("option_source")
        src_str = f" (`{src}`)" if src else ""
        sup_str = (f" · Supersedes: `{', '.join(d['supersedes'])}`"
                   if d.get("supersedes") else "")
        lines += [
            f"### {d['decision_id']}: {d.get('topic')} [{d.get('kind')}]{tag}",
            f"- Batch: `{d.get('batch_id', '-')}` · Round: `{d.get('round') or '-'}` · "
            f"ADR section: `{d.get('adr_section') or '-'}` · Decided by: `{by}`{sup_str}",
            f"- Question: {d.get('question')}",
            f"- Selected option: `{d.get('chosen_option')}`{src_str}",
            f"- Decision: {d.get('decision')}",
            f"- Tradeoffs & rationale: {d.get('tradeoffs') or d.get('rationale')}",
        ]
        if d.get("override_note"):
            lines.append(f"- User override note: \"{d['override_note']}\"")
        non_sel = [o.get("option") for o in (d.get("non_selected_options") or [])
                   if isinstance(o, dict) and o.get("option")]
        if non_sel:
            lines.append("- Non-selected options: " + ", ".join(f"`{o}`" for o in non_sel))
        lines.append("")
    return "\n".join(lines)


def assemble_plan_decision_prompt(epic, batch_id, req):
    """Deterministically assemble a fact-only prompt for plan-swarm's
    decision-maker: work items, explorer tools, decision history, and round
    findings + challenger open decisions/alternatives (zero coordinator chat)."""
    d = sw.state_dir(epic)
    e = epic_json(epic)
    wi = sw._load_local("work_items")
    wi_store = wi.load_store(d / "work-items.json")
    max_exp = sw.load_config()["limits"].get("max_decision_explorers", 4)
    swarm_cmd = f"python3 {shlex.quote(str(Path(__file__).resolve()))}"
    bdir = batch_dir(epic, batch_id)

    role_tmpl = (SKILL_DIR / "references" / "roles" / "decision-maker.md").read_text()
    for k, v in {
        "{{SWARM}}": swarm_cmd,
        "{{STATE}}": str(d),
        "{{EPIC}}": epic,
        "{{BATCH_ID}}": batch_id,
        "{{ROUND}}": str(req.get("round") or "-"),
        "{{MAX_EXPLORERS}}": str(max_exp),
    }.items():
        role_tmpl = role_tmpl.replace(k, v)

    repo_lines = [
        f"- **Planning run**: `{epic}` — {e.get('title') or epic}",
        f"- **Workspace**: `{e['workspace']}` · branch `{e['branch']}`",
        f"- **ADR under design**: `{adr_path(epic)}`",
    ]
    if e.get("research"):
        repo_lines.append(f"- **Research report**: `{e['research']}` (verified evidence)")
    ctx = sw.context_path(epic)
    if ctx.exists():
        repo_lines.append(
            f"- **Direct user statements (`context.md`)**: `{ctx}` "
            "(read direct user `C<n>` constraints as highest-priority facts)")

    tools_md = f"""You have three deterministic CLI tools via `{swarm_cmd}`:

### 1. Emit targeted read-only `explorer` subagents (when findings lack a fact)

Spawn up to **{max_exp}** parallel read-only `explorer` subagents if any open
decision needs additional codebase or environment verification:

1. Write `{bdir}/areas.json`:
```json
[
  {{
    "id": "area-slug",
    "title": "Short area title",
    "questions": ["Specific factual question to verify in code/history/docs"],
    "paths": ["optional/path/hints"]
  }}
]
```
2. Launch explorers in `{e['workspace']}`:
```sh
{swarm_cmd} sub-explore --epic {epic} --batch {batch_id} --areas {bdir}/areas.json
```
3. **End your turn.** Orca wakes you directly when they finish; findings are
   written to `{bdir}/explorers/findings-<area>.json`. Check status with:
```sh
{swarm_cmd} sub-explore-status --epic {epic} --batch {batch_id}
```

### 2. Fetch additional GitLab work items

```sh
{swarm_cmd} work-item add --epic {epic} --url <gitlab-issue-mr-or-epic-url>
{swarm_cmd} work-item show --epic {epic}
```

### 3. Record your JSON decision batch

Write `{bdir}/draft-decisions.json` (exact schema above), then validate and record:
```sh
{swarm_cmd} decision-record --epic {epic} --batch {batch_id} --file {bdir}/draft-decisions.json
```
Once recorded, send `worker_done` and stop."""

    sec4 = [f"- **Batch ID**: `{batch_id}`",
            f"- **Mode**: `{req['mode']}`"
            + (f" (round {req['round']})" if req.get("round") else "")
            + (" · **Isolated 1-decision session**" if req.get("loss_isolated") else ""), ""]
    if req.get("mode") == "loss_audit":
        sec4 += [
            "### ⚠️ Dedicated 1-Decision Loss-Audit Session (Spun Out From Batch)",
            "",
            "An earlier multi-decision batch tentatively proposed `\"accepts_loss\": true` "
            "on this item. Data loss can NEVER be accepted quietly inside a multi-decision "
            "batch, so this single decision was isolated into its own session:",
            "1. Open the actual struct, row, schema, wire message, and interface "
            "definitions (`path:line`, spawning `sub-explore` if needed) and inspect "
            "**every field, status enum, target quantity, counter, and protocol signal**.",
            "2. Ask: **which existing field or invariant eliminates this loss or replaces "
            "the heuristic?** Whenever one exists, synthesize and select that lossless "
            "option (`\"accepts_loss\": false`, `\"option_source\": \"synthesized\"`).",
            "3. Only if **no** field or mechanism in the codebase can prevent the loss, "
            "set `\"accepts_loss\": true` and populate `\"loss_audit.fields_checked\"` "
            "with every field you inspected (`path:line`), so it is shown directly to the user.",
            "",
            "#### Tentative loss-accepting proposal to audit & challenge",
            "",
            "```json",
            json.dumps(req.get("loss_candidate") or {}, indent=2),
            "```",
            "",
        ]
        if req.get("round_findings"):
            sec4 += [
                "#### Round explorer decision-relevant findings",
                "",
                "```json",
                json.dumps(req.get("round_findings") or [], indent=2),
                "```",
                "",
            ]
        if req.get("finding_files"):
            sec4 += ["Full explorer finding files:"] + [
                f"- `{p}`" for p in req["finding_files"]] + [""]
    elif req.get("mode") == "round_loss" or req.get("risk_of_loss"):
        sec4 += [
            "### ⚠️ Dedicated Loss-Sensitive Session (1 decision only)",
            "",
            "This item carries **data-loss / dropped-update / corruption risk** and was "
            "isolated into its own 1-decision session so it gets your full attention.",
            "- **Do NOT treat the candidate `options` below as a closed menu.**",
            "- First read **every** field, status enum, target quantity, counter, and "
            "signal on the relevant structs/rows/messages (`path:line`, using `sub-explore` "
            "if not already quoted in evidence), and ask: *which existing field or "
            "invariant tells us the exact completion or validity condition?*",
            "- Only set `\"accepts_loss\": true` as a last resort when no field or "
            "mechanism in the codebase can avoid the loss, and populate "
            "`\"loss_audit.fields_checked\"` with every field inspected.",
            "",
        ]
    if req["mode"] in ("round", "round_loss"):
        sec4 += [
            "### Challenger open decisions & alternatives for this batch "
            "(options are candidate framings — synthesize a better option if codebase facts allow)",
            "",
            "```json",
            json.dumps(req.get("challenge") or {}, indent=2),
            "```",
            "",
            "### Round explorer decision-relevant findings",
            "",
            "```json",
            json.dumps(req.get("round_findings") or [], indent=2),
            "```",
            "",
        ]
        if req.get("finding_files"):
            sec4 += ["Full explorer finding files:"] + [
                f"- `{p}`" for p in req["finding_files"]] + [""]
    elif req["mode"] == "better_review":
        sec4 += [
            "### Root-Cause Audit Finding to Evaluate (1 decision only)",
            "",
            "A fresh `better-reviewer` read only the converged ADR and repository code "
            "and flagged the following potential root-cause upgrade. Verify its "
            "`path:line` evidence against the actual repo and `context.md`: if valid, "
            "adopt it (setting `\"supersedes\": [\"DEC-k\"]` if it replaces an earlier "
            "decision); if the current ADR is actually better on primary facts, reject "
            "the proposal with concrete evidence.",
            "",
            "```json",
            json.dumps(req.get("better_finding") or {}, indent=2),
            "```",
            "",
        ]
    else:
        sec4 += ["### Question to decide", "", req.get("question", ""), ""]
        if req.get("options"):
            sec4 += [
                "### Candidate options (NOT a closed menu — synthesize a better option if codebase facts eliminate the root cause)",
                "",
            ] + [f"- `{o}`" for o in req["options"]] + [""]
    if req.get("evidence"):
        sec4 += ["### Raw evidence attached", "", req["evidence"].strip(), ""]

    return "\n".join([
        role_tmpl.rstrip(), "", "---", "",
        "# Assembled Fact Packet (generated by script)", "",
        "## 1. Work Items & Primary Repository Sources", "",
        "### Repository anchors", "", *repo_lines, "",
        "### GitLab work items", "",
        wi.render_work_items_md(wi_store).rstrip(), "",
        "## 2. Tools You Can Use", "", tools_md.rstrip(), "",
        "## 3. Decision History", "",
        render_plan_history_md(epic).rstrip(), "",
        "## 4. Items to Decide", "",
        "\n".join(sec4).rstrip(), "",
    ])


def _next_free_batch_id(epic, base_id, force=False):
    bdir = batch_dir(epic, base_id)
    if not (bdir / "request.json").exists():
        return base_id
    if not force:
        prev = read_json(bdir / "request.json")
        if prev.get("status") == "decided":
            die(f"batch {base_id} is already decided; pass --force to run another batch")
        return base_id
    k = 2
    while (batch_dir(epic, f"{base_id}-{k}") / "request.json").exists():
        k += 1
    return f"{base_id}-{k}"


def _launch_single_queued_batch(epic, e, batch_id, prompt_only, dry_run,
                                queued_after=()):
    """Assemble prompt FRESH at launch time (so Decision History includes all
    decisions from earlier batches!) and launch ONLY this one batch."""
    bdir = batch_dir(epic, batch_id)
    req = read_json(bdir / "request.json")
    prompt_text = assemble_plan_decision_prompt(epic, batch_id, req)
    prompt_path = bdir / "prompt.md"
    prompt_path.write_text(prompt_text)
    brief = sw.write_brief(epic, f"decision-{batch_id}", prompt_text)

    if prompt_only:
        print(json.dumps({
            "batch_id": batch_id, "mode": req["mode"],
            "loss_isolated": req.get("loss_isolated"),
            "prompt": str(prompt_path), "request": str(bdir / "request.json"),
            "queued_after": list(queued_after),
        }, indent=2))
        return

    req["status"] = "open"
    req["launched_at"] = now()
    req["prompt"] = str(prompt_path)
    write_json(bdir / "request.json", req)
    out = sw.start_role("decision-maker", epic, f"{epic}/d/{batch_id}: decide",
                        f"path:{e['workspace']}", dry_run, spec_file=brief)
    if not dry_run:
        req.update(dispatch=out.get("dispatch"), task=out.get("task"),
                   decision_maker=out.get("harness"))
        write_json(bdir / "request.json", req)
    print(json.dumps({
        "batch_id": batch_id, "mode": req["mode"],
        "loss_isolated": req.get("loss_isolated"),
        "prompt": str(prompt_path), "launch": out,
        "queued_after": list(queued_after),
    }, indent=2))


def _better_review_batches(epic):
    bd = decisions_dir(epic) / "batches"
    if not bd.exists():
        return []
    out = []
    for rp in sorted(bd.glob("BR*/request.json")):
        req = read_json(rp)
        if req.get("mode") == "better_review":
            out.append(rp.parent.name)
    return out


def cmd_decide(a):
    """Launch at most ONE decision-maker session at a time so Orca never fans out
    parallel decision-makers that cannot see each other's decisions:
    - round mode (default): chunks open items by limits.max_decisions_per_batch
      (default 8), queues them sequentially, and launches the next queued batch
      with fresh Decision History (including any lazy loss_audit spin-outs)
    - --from-better-review: queues 1 session per finding, launching 1 at a time
    - --question: ad-hoc 1-decision session"""
    d = sw.state_dir(a.epic)
    e = epic_json(a.epic)
    wi = sw._load_local("work_items")

    # Optional work-item sync
    store_path = d / "work-items.json"
    extra_refs = []
    if any(getattr(a, k, None) for k in ("work_item", "gitlab_project",
                                          "gitlab_issue", "gitlab_mr", "gitlab_epic")):
        try:
            extra_refs = wi.build_refs(
                urls=a.work_item or (), project=a.gitlab_project,
                group=a.gitlab_group, issues=a.gitlab_issue or (),
                mrs=a.gitlab_mr or (), epics=a.gitlab_epic or (),
                host=a.gitlab_host, cwd=e["workspace"])
        except Exception as exc:
            die(str(exc))
    if extra_refs or a.refresh_work_items:
        try:
            _, errs = wi.sync_work_items(
                store_path, extra_refs, fetch=not a.dry_run, allow_partial=True)
            for k, v in errs.items():
                print(f"warning: work-item fetch failed for {k}: {v}", file=sys.stderr)
        except Exception as exc:
            print(f"warning: {exc}", file=sys.stderr)

    evidence = Path(a.evidence_file).read_text() if a.evidence_file else ""
    if a.question and a.from_better_review:
        die("pass either --question or --from-better-review, not both")

    if a.question:
        batch_id = next_adhoc_batch_id(a.epic)
        bdir = batch_dir(a.epic, batch_id)
        bdir.mkdir(parents=True, exist_ok=True)
        write_json(bdir / "request.json", {
            "batch_id": batch_id, "epic": a.epic, "mode": "adhoc", "round": a.round,
            "question": a.question,
            "options": sw.parse_options(a.options, a.option),
            "risk_of_loss": bool(a.risk_of_loss),
            "loss_isolated": True, "expected_items": 1,
            "evidence": evidence, "worktree": e["workspace"],
            "status": "queued", "created": now(),
        })
        _launch_single_queued_batch(a.epic, e, batch_id, a.prompt_only, a.dry_run)
        return

    if a.from_better_review:
        br_path = better_review_dir(a.epic) / "report.json"
        if not br_path.exists():
            die(f"no better-review report yet; run `better-review --epic {a.epic}` first")
        existing_br = _better_review_batches(a.epic)
        for bid in existing_br:
            st = read_json(batch_dir(a.epic, bid) / "request.json").get("status")
            if st == "open" and not a.force:
                die(f"better-review batch {bid} is currently running; wait for "
                    "worker_done before launching the next queued batch")
        queued_br = [bid for bid in existing_br
                     if read_json(batch_dir(a.epic, bid) / "request.json").get("status") == "queued"]
        if not queued_br:
            br = read_json(br_path)
            already_queued_fids = {
                read_json(batch_dir(a.epic, bid) / "request.json").get("better_finding_id")
                for bid in existing_br
            }
            pending = [f for f in (br.get("findings") or [])
                       if a.force or (not f.get("decision_id") and f.get("id") not in already_queued_fids)]
            if not pending:
                print("better-review has no unresolved findings")
                return
            for idx, bf in enumerate(pending, 1):
                base = re.sub(r"[^A-Za-z0-9._-]+", "", bf.get("id") or f"BR-{idx}")
                bid = _next_free_batch_id(a.epic, base, force=a.force)
                bdir = batch_dir(a.epic, bid)
                bdir.mkdir(parents=True, exist_ok=True)
                write_json(bdir / "request.json", {
                    "batch_id": bid, "epic": a.epic, "mode": "better_review",
                    "better_finding_id": bf.get("id"),
                    "better_finding": bf,
                    "risk_of_loss": bool(bf.get("eliminates_loss")),
                    "loss_isolated": True, "expected_items": 1,
                    "evidence": evidence, "worktree": e["workspace"],
                    "status": "queued", "created": now(),
                })
                queued_br.append(bid)
        _launch_single_queued_batch(
            a.epic, e, queued_br[0], a.prompt_only, a.dry_run,
            queued_after=queued_br[1:])
        return

    r = a.round or current_round(a.epic)
    if not r:
        die("no exploration round yet (or pass --question for an ad-hoc decision)")
    rd, areas, done, chall = round_state(a.epic, r)
    if not all(done.values()) or not chall:
        die(f"round {r} needs all explorer findings and `challenge` before `decide`")

    # If batches for this round are already queued/running (including lazy loss_audit
    # spin-outs), enforce 1-at-a-time execution and advance the queue.
    existing = round_batches(a.epic, r)
    if existing and not a.force:
        open_bids = [bid for bid in existing
                     if read_json(batch_dir(a.epic, bid) / "request.json").get("status") == "open"]
        if open_bids:
            die(f"batch {open_bids[0]} is currently running; only 1 decision-maker "
                "runs at a time — wait for worker_done before launching the next batch")
        queued_bids = [bid for bid in existing
                       if read_json(batch_dir(a.epic, bid) / "request.json").get("status") == "queued"]
        if queued_bids:
            _launch_single_queued_batch(
                a.epic, e, queued_bids[0], a.prompt_only, a.dry_run,
                queued_after=queued_bids[1:])
            return
        die(f"all decision batches for round {r} ({', '.join(existing)}) are already "
            "decided; fold decisions into the ADR and run `close-round`, or pass --force")

    finding_files = [str(rd / f"findings-{ar}.json") for ar in areas]
    round_findings = []
    for ar in areas:
        data = read_json(rd / f"findings-{ar}.json")
        for f in data.get("findings") or []:
            if f.get("kind") in NEW_KINDS and f.get("impact") == "decision":
                round_findings.append({"area": ar, **f})
    open_decs = chall.get("open_decisions") or []
    alts = chall.get("alternatives") or []
    if not (round_findings or open_decs or alts) and not a.force:
        print(f"round {r}: nothing open to decide (converged); run `close-round --open-questions 0`")
        return

    # Keep all items together up to max_decisions_per_batch (default 8) with NO
    # speculative R<r>-L<n> pre-splitting. Loss isolation happens lazily in
    # `decision-record` ONLY if decision-maker actually proposes accepts_loss=true.
    max_per_batch = max(1, int(sw.load_config()["limits"].get("max_decisions_per_batch", 8)))
    units = ([("open_decision", x) for x in open_decs]
             + [("alternative", x) for x in alts])
    findings_only = not units and bool(round_findings)
    if findings_only:
        units = [("finding", x) for x in round_findings]

    chunks = ([units[i:i + max_per_batch]
               for i in range(0, len(units), max_per_batch)]
              if units else [[]])

    new_bids = []
    single_unsharded = (len(chunks) == 1)
    for k, chunk in enumerate(chunks, 1):
        base_id = f"R{r}" if single_unsharded else f"R{r}-{k}"
        bid = _next_free_batch_id(a.epic, base_id, force=a.force)
        c_open = [x for kind, x in chunk if kind == "open_decision"]
        c_alts = [x for kind, x in chunk if kind == "alternative"]
        c_find = ([x for kind, x in chunk if kind == "finding"]
                  if findings_only else round_findings)
        item_count = len(chunk) if chunk else max(1, len(c_find))
        bdir = batch_dir(a.epic, bid)
        bdir.mkdir(parents=True, exist_ok=True)
        write_json(bdir / "request.json", {
            "batch_id": bid, "epic": a.epic, "mode": "round", "round": r,
            "loss_isolated": item_count == 1,
            "expected_items": item_count,
            "challenge": {
                "verdict": chall.get("verdict"), "summary": chall.get("summary"),
                "open_decisions": c_open, "alternatives": c_alts,
            },
            "round_findings": c_find,
            "finding_files": finding_files,
            "evidence": evidence, "worktree": e["workspace"],
            "status": "queued", "created": now(),
        })
        new_bids.append(bid)

    all_bids = list(dict.fromkeys(existing + new_bids))
    write_json(rd / "batches.json", {"round": r, "batches": all_bids, "updated": now()})
    _launch_single_queued_batch(
        a.epic, e, new_bids[0], a.prompt_only, a.dry_run,
        queued_after=new_bids[1:])


def cmd_sub_explore(a):
    """Launch targeted read-only explorer subagents for plan-swarm's
    decision-maker on its own sub-Run (so worker_done wakes decision-maker)."""
    e = epic_json(a.epic)
    bdir = batch_dir(a.epic, a.batch)
    req = read_json(bdir / "request.json")
    if req.get("status") != "open":
        die(f"batch {a.batch} is already {req.get('status')}; cannot spawn explorers")
    areas = read_json(a.areas)
    errs = sw.validate_explorer_areas(areas)
    if errs:
        die("; ".join(errs))
    max_exp = sw.load_config()["limits"].get("max_decision_explorers", 4)
    if len(areas) > max_exp:
        die(f"{len(areas)} explorer areas exceed limits.max_decision_explorers ({max_exp})")

    exp_dir = bdir / "explorers"
    exp_dir.mkdir(parents=True, exist_ok=True)
    write_json(exp_dir / f"areas-{dt.datetime.now():%Y%m%d-%H%M%S}.json", areas)

    exp_run = req.get("explorer_run")
    if not exp_run:
        res = sw.orca(["orchestration", "run-create", "--objective",
                       f"{NAME} {a.epic} {a.batch}: sub-explore"], a.dry_run)
        exp_run = sw.extract_id(res, "run", a.dry_run, f"<run:sub-{a.batch}>")
        if not a.dry_run:
            req["explorer_run"] = exp_run
            write_json(bdir / "request.json", req)

    worktree = a.worktree or e["workspace"]
    imple_explorer_tmpl = (Path(sw.__file__).resolve().parent.parent /
                           "references" / "roles" / "explorer.md").read_text()
    swarm_cmd = f"python3 {shlex.quote(str(Path(__file__).resolve()))}"

    def launch_one(area):
        aid = area["id"]
        assignment = (
            f"Decision batch `{a.batch}` of planning run `{a.epic}`, area `{aid}`: "
            f"{area['title']}\n\nWorktree: `{worktree}`\n\nADR: `{adr_path(a.epic)}`\n\n"
            f"Your area assignment:\n\n```json\n{json.dumps(area, indent=2)}\n```\n")
        text = f"{imple_explorer_tmpl.rstrip()}\n\n---\n\n# Your assignment\n\n{assignment.strip()}\n"
        for k, v in {
            "{{SWARM}}": swarm_cmd,
            "{{STATE}}": str(sw.state_dir(a.epic)),
            "{{EPIC}}": a.epic,
            "{{FEATURE}}": aid,
            "{{CALLER_ROLE}}": "decision-maker",
            "{{EXPLORE_SCOPE}}": a.batch,
            "{{EXPLORE_FLAG}}": f"--batch {a.batch}",
            "{{EXPLORE_DIR}}": str(exp_dir),
        }.items():
            text = text.replace(k, v)
        text = text.replace("explorer-finding --epic", "sub-explorer-finding --epic")
        brief = sw.write_brief(a.epic, f"sub-explore-{a.batch}-{aid}", text)
        out = sw.start_role("explorer", a.epic, f"{a.epic}/sub/{a.batch}/{aid}: explore",
                            f"path:{worktree}", a.dry_run, spec_file=brief, run_id=exp_run)
        return aid, out

    results = run_parallel([(ar["id"], (lambda ar=ar: launch_one(ar))) for ar in areas],
                           min(len(areas), max_exp))
    out_map = {}
    for aid, val in results.items():
        if isinstance(val, str):
            out_map[aid] = val
        else:
            _, rec = val
            out_map[aid] = rec
            if not a.dry_run:
                with open(exp_dir / "launches.jsonl", "a") as fh:
                    fh.write(json.dumps({"area": aid, **rec}) + "\n")
    print(json.dumps({"batch": a.batch, "explorer_run": exp_run, "launched": out_map}, indent=2))
    print("decision-maker: end your turn now; Orca wakes you when explorers report done",
          file=sys.stderr)


def cmd_sub_explorer_finding(a):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", a.area or ""):
        die(f"bad area id {a.area!r}")
    bdir = batch_dir(a.epic, a.batch)
    req = read_json(bdir / "request.json")
    if req.get("status") != "open":
        die(f"batch {a.batch} is already {req.get('status')}; findings not recorded")
    rec = read_json(a.file)
    errs = []
    if not rec.get("summary"):
        errs.append("summary is required")
    findings = rec.get("findings")
    if not isinstance(findings, list):
        errs.append("findings must be a list")
    else:
        for i, f in enumerate(findings):
            tag = f"findings[{i}]"
            if not isinstance(f, dict):
                errs.append(f"{tag}: must be an object")
                continue
            if f.get("kind") not in sw.EXPLORER_KINDS:
                errs.append(f"{tag}: kind must be one of {sw.EXPLORER_KINDS}")
            if not f.get("statement"):
                errs.append(f"{tag}: statement is required")
            ev = f.get("evidence")
            if f.get("kind") != "unknown" and (not isinstance(ev, list) or not ev):
                errs.append(f"{tag}: evidence must be a non-empty list of citations")
    if errs:
        die("; ".join(errs))
    exp_dir = bdir / "explorers"
    exp_dir.mkdir(parents=True, exist_ok=True)
    rec.update({"batch": a.batch, "area": a.area, "recorded": now()})
    out_path = exp_dir / f"findings-{a.area}.json"
    write_json(out_path, rec)
    print(f"recorded {out_path} ({len(findings)} finding(s))")
    print("explorer: findings recorded. Send worker_done now, then stop")


def cmd_sub_explore_status(a):
    bdir = batch_dir(a.epic, a.batch)
    exp_dir = bdir / "explorers"
    launched = sw.load_jsonl(exp_dir / "launches.jsonl")
    found = {p.stem[len("findings-"):]: p for p in sorted(exp_dir.glob("findings-*.json"))} \
        if exp_dir.exists() else {}
    areas = sorted({x.get("area") for x in launched if x.get("area")} | set(found.keys()))
    if not areas:
        print(f"{a.batch}: no sub-explorers launched")
        return
    for aid in areas:
        p = found.get(aid)
        if p:
            data = read_json(p)
            print(f"done     {aid:<20} {len(data.get('findings') or []):>2} finding(s)  {p}")
            print(f"         {data.get('summary', '')}")
        else:
            print(f"running  {aid:<20} waiting for findings")


def _next_loss_audit_batch_id(epic, r):
    prefix = f"R{r}-L" if r else "LA-"
    k = 1
    while (batch_dir(epic, f"{prefix}{k}") / "request.json").exists():
        k += 1
    return f"{prefix}{k}"


def cmd_decision_record(a):
    """Validate and record a plan-swarm decision-maker JSON batch (recorded once).
    If a multi-decision batch contains an `accepts_loss: true` proposal, records
    all lossless items immediately and spins ONLY the loss-proposing item out
    into a queued 1-decision `loss_audit` batch."""
    bdir = batch_dir(a.epic, a.batch)
    req = read_json(bdir / "request.json")
    if req.get("status") not in ("open", "queued"):
        die(f"not recorded: batch {a.batch} is already {req.get('status')}. "
            "Each batch is recorded once; send worker_done and stop")
    rec = read_json(a.file)
    errs = []
    if rec.get("batch_id") != a.batch:
        errs.append(f"batch_id must be {a.batch!r}, got {rec.get('batch_id')!r}")
    if not isinstance(rec.get("summary"), str) or not rec["summary"].strip():
        errs.append("summary must be a non-empty string")
    items = rec.get("decisions")
    is_single_session = False
    if not isinstance(items, list) or not items:
        errs.append("decisions must be a non-empty list")
    else:
        is_single_session = (len(items) == 1 and bool(req.get("loss_isolated", len(items) == 1)))
        for i, item in enumerate(items):
            tag = f"decisions[{i}]"
            if not isinstance(item, dict):
                errs.append(f"{tag}: must be an object")
                continue
            if item.get("kind") not in PLAN_DECISION_KINDS:
                errs.append(f"{tag}: kind must be one of {PLAN_DECISION_KINDS}")
            for fld in ("topic", "question", "chosen_option", "decision",
                        "rationale", "tradeoffs"):
                if not isinstance(item.get(fld), str) or not item[fld].strip():
                    errs.append(f"{tag}: {fld} must be a non-empty string")
            if item.get("option_source") not in sw.OPTION_SOURCES:
                errs.append(f"{tag}: option_source must be one of {sw.OPTION_SOURCES}")
            sup = item.get("supersedes")
            if sup is not None and (not isinstance(sup, list) or not all(
                    isinstance(x, str) and re.fullmatch(r"DEC-\d+", x) for x in sup)):
                errs.append(f"{tag}: supersedes must be a list of DEC-<n> strings")
            if not isinstance(item.get("accepts_loss"), bool):
                errs.append(f"{tag}: accepts_loss is required and must be a boolean")
            elif item.get("accepts_loss") is True and is_single_session:
                # Only in the dedicated 1-decision session can loss actually be
                # recorded, and it MUST carry the exhaustive fields_checked proof.
                errs += sw.validate_loss_audit(item, prefix=tag)
            if item.get("confidence") not in CONFIDENCE_LEVELS:
                errs.append(f"{tag}: confidence must be one of {CONFIDENCE_LEVELS}")
            non_sel = item.get("non_selected_options")
            if not isinstance(non_sel, list) or not non_sel:
                errs.append(f"{tag}: non_selected_options must be a non-empty list so "
                            "the user can see rejected alternatives and tradeoffs")
            else:
                for j, alt in enumerate(non_sel):
                    atag = f"{tag}.non_selected_options[{j}]"
                    if not isinstance(alt, dict):
                        errs.append(f"{atag}: must be an object")
                        continue
                    if not alt.get("option") or not alt.get("why_rejected"):
                        errs.append(f"{atag}: option and why_rejected are required")
                    if not isinstance(alt.get("pros"), list) or not isinstance(alt.get("cons"), list):
                        errs.append(f"{atag}: pros and cons must be lists")
            facts = item.get("facts")
            if not isinstance(facts, list) or not facts:
                errs.append(f"{tag}: facts must be a non-empty list of {{source, statement}}")
            else:
                for j, f in enumerate(facts):
                    if not isinstance(f, dict) or not f.get("source") or not f.get("statement"):
                        errs.append(f"{tag}.facts[{j}]: needs non-empty source and statement")
    if errs:
        die("; ".join(errs))

    exp_dir = bdir / "explorers"
    sub_explorers = [str(p) for p in sorted(exp_dir.glob("findings-*.json"))] if exp_dir.exists() else []
    assigned = []
    spun_out = []
    ts = now()
    with decision_lock(a.epic):
        dd = decisions_dir(a.epic)
        dd.mkdir(parents=True, exist_ok=True)
        n = next_decision_num(a.epic)
        for item in items:
            if item.get("accepts_loss") is True and not is_single_session:
                # Lazy loss isolation: never let a multi-decision batch quietly
                # finalize data loss; spin ONLY this item into a queued 1-decision
                # loss-audit session.
                la_bid = _next_loss_audit_batch_id(a.epic, req.get("round"))
                la_dir = batch_dir(a.epic, la_bid)
                la_dir.mkdir(parents=True, exist_ok=True)
                write_json(la_dir / "request.json", {
                    "batch_id": la_bid, "epic": a.epic, "mode": "loss_audit",
                    "round": req.get("round"), "spun_from": a.batch,
                    "risk_of_loss": True, "loss_isolated": True, "expected_items": 1,
                    "loss_candidate": item,
                    "round_findings": req.get("round_findings") or [],
                    "finding_files": req.get("finding_files") or [],
                    "worktree": req.get("worktree"),
                    "status": "queued", "created": ts,
                })
                spun_out.append(la_bid)
                continue

            did = f"DEC-{n}"
            n += 1
            full = dict(item)
            full.update({
                "decision_id": did,
                "epic": a.epic,
                "batch_id": a.batch,
                "round": req.get("round"),
                "decided_by": "decision-maker",
                "decision_maker": req.get("decision_maker"),
                "sub_explorers": sub_explorers,
                "recorded": ts,
            })
            write_json(dd / f"{did}.json", full)
            assigned.append(did)

        if spun_out and req.get("round"):
            r_num = req["round"]
            rd = round_dir(a.epic, r_num)
            cur_bids = round_batches(a.epic, r_num)
            write_json(rd / "batches.json", {
                "round": r_num,
                "batches": list(dict.fromkeys(cur_bids + spun_out)),
                "updated": ts,
            })

        write_json(bdir / "recorded.json", {
            "batch_id": a.batch, "summary": rec["summary"], "decision_ids": assigned,
            "spun_out_loss_batches": spun_out,
            "recorded": ts, "sub_explorers": sub_explorers})
        req.update(status="decided", decided_at=ts, decision_ids=assigned,
                   spun_out_loss_batches=spun_out)
        write_json(bdir / "request.json", req)
        save_decision_index(a.epic)
        if req.get("mode") == "better_review" and assigned:
            br_path = better_review_dir(a.epic) / "report.json"
            if br_path.exists():
                br = read_json(br_path)
                fid = req.get("better_finding_id")
                for bf in br.get("findings") or []:
                    if bf.get("id") == fid or (not fid and not bf.get("decision_id")):
                        bf["decision_id"] = assigned[0]
                        break
                if all(x.get("decision_id") for x in (br.get("findings") or [])):
                    br["resolved"] = ts
                write_json(br_path, br)
            write_review_doc(a.epic)

    print(f"batch {a.batch} recorded: "
          + (f"{', '.join(assigned)} ({len(assigned)} decision(s))" if assigned else "0 recorded")
          + (f"; spun out {len(spun_out)} loss-proposing item(s) -> {', '.join(spun_out)}"
             if spun_out else ""))
    print(f"summary: {rec['summary']}")
    if is_single_session and any(it.get("accepts_loss") for it in items):
        print("WARNING: batch recorded an `accepts_loss: true` decision — it will be "
              "highlighted at the top of `design-review.md` and blocks `accept` until "
              "the user explicitly overrides or acknowledges it (`ack-loss`).")

    if req.get("mode") == "better_review":
        rem_br = [bid for bid in _better_review_batches(a.epic)
                  if read_json(batch_dir(a.epic, bid) / "request.json").get("status") == "queued"]
        if rem_br:
            print(f"coordinator next: {len(rem_br)} better-review batch(es) queued "
                  f"({', '.join(rem_br)}) — run `decide --epic {a.epic} --from-better-review` "
                  f"to launch `{rem_br[0]}`")
        else:
            print("coordinator next: fold any upgraded decision into the ADR, regenerate "
                  "`review-doc`, and present the bulk review to the user")
    else:
        r_num = req.get("round")
        rem = ([bid for bid in round_batches(a.epic, r_num)
                if read_json(batch_dir(a.epic, bid) / "request.json").get("status") == "queued"]
               if r_num else [])
        if rem:
            print(f"coordinator next: {len(rem)} queued batch(es) remain ({', '.join(rem)}) — "
                  f"run `decide --epic {a.epic}` now to launch `{rem[0]}` "
                  "(1 decision-maker runs at a time with updated Decision History)")
        else:
            print("coordinator next: all batches for this round are decided — fold "
                  "decisions into the ADR (Decision, Options, Decision log, "
                  "Implementation advice), then run `close-round --open-questions 0`")
    print("decision-maker: batch recorded. Send worker_done now, then stop")


def cmd_decisions(a):
    dd = decisions_dir(a.epic)
    if a.id:
        p = dd / f"{a.id}.json"
        if not p.exists():
            die(f"no decision {a.id}")
        print(p.read_text().rstrip())
        return
    items = load_decisions(a.epic)
    if a.json:
        print(json.dumps(items, indent=2))
        return
    if not items:
        print("no decisions recorded yet")
        return
    sup_map = superseded_by_map(items)
    for x in items:
        by = "USER OVERRIDE" if x.get("decided_by") == "user" else "decision-maker"
        loss = " [ACCEPTS LOSS]" if x.get("accepts_loss") else ""
        sup = (f" (superseded by {','.join(sup_map[x['decision_id']])})"
               if x["decision_id"] in sup_map else "")
        print(f"{x['decision_id']:<7} r{x.get('round') or '-':<2} [{x.get('kind'):<13}] "
              f"({by}, {x.get('option_source', 'provided')}){loss} "
              f"{x.get('topic')}: {x.get('chosen_option')}{sup}")


def cmd_ack_loss(a):
    """Record explicit user confirmation on an `accepts_loss: true` decision."""
    with decision_lock(a.epic):
        p = decisions_dir(a.epic) / f"{a.id}.json"
        if not p.exists():
            die(f"no decision {a.id}; run `decisions --epic {a.epic}`")
        d = read_json(p)
        if not d.get("accepts_loss"):
            die(f"{a.id} does not have accepts_loss=true")
        d["loss_acknowledged"] = now()
        d["loss_ack_note"] = a.note
        write_json(p, d)
        save_decision_index(a.epic)
        cid = sw.append_user_context(
            a.epic, f"Acknowledged accepted loss in {a.id} ({d.get('topic')}): {a.note}",
            source="bulk review ack-loss")
        write_review_doc(a.epic)
    print(f"acknowledged accepted loss on {a.id} (recorded as {cid or 'context entry'})")


def cmd_override(a):
    """Record a human bulk-review override on one decision-maker decision."""
    with decision_lock(a.epic):
        p = decisions_dir(a.epic) / f"{a.id}.json"
        if not p.exists():
            die(f"no decision {a.id}; run `decisions --epic {a.epic}`")
        d = read_json(p)
        if "original_decision" not in d:
            d["original_decision"] = {
                "chosen_option": d.get("chosen_option"),
                "decision": d.get("decision"),
                "rationale": d.get("rationale"),
                "accepts_loss": d.get("accepts_loss", False),
                "loss_audit": d.get("loss_audit"),
                "decided_by": d.get("decided_by", "decision-maker"),
            }
        d.update({
            "chosen_option": a.option,
            "option_source": "synthesized",
            "decision": a.decision or a.note,
            "accepts_loss": bool(a.accepts_loss),
            "decided_by": "user",
            "override_note": a.note,
            "overridden_at": now(),
        })
        if a.accepts_loss:
            d["loss_acknowledged"] = d["overridden_at"]
            d["loss_ack_note"] = a.note
        write_json(p, d)
        save_decision_index(a.epic)
        cid = sw.append_user_context(
            a.epic, f"Override {a.id} ({d.get('topic')}): choose {a.option} — {a.note}",
            source="bulk review")
        write_review_doc(a.epic)
    print(f"overridden {a.id} -> option={a.option} (recorded as {cid or 'context entry'})")
    print("coordinator next: update the ADR sections affected by this override; if it "
          "introduces new unverified assumptions, run one targeted exploration round, "
          "otherwise regenerate `review-doc` and accept")


def cmd_better_review(a):
    """Launch a fresh read-only better-reviewer session that sees ONLY the
    finished ADR, context.md, and the repository code (zero round history)."""
    e = epic_json(a.epic)
    if e.get("phase") not in ("converged", "max_rounds") and not a.force:
        die(f"epic is {e.get('phase')}; run `better-review` after rounds converge "
            "(or pass --force)")
    bdir = better_review_dir(a.epic)
    bdir.mkdir(parents=True, exist_ok=True)
    if (bdir / "report.json").exists() and not a.again:
        die(f"better-review already recorded ({bdir / 'report.json'}); pass --again to re-run")
    assignment = (
        f"Final fresh root-cause audit for planning run `{a.epic}` "
        f"({e.get('title') or a.epic}).\n\n"
        f"- **Workspace**: `{e['workspace']}` (branch `{e['branch']}`)\n"
        f"- **Finished ADR to audit**: `{adr_path(a.epic)}`\n\n"
        + sw.context_lines(a.epic, "the ADR")
        + "Read only the finished ADR, `context.md`, and the actual codebase files "
          "(`path:line`) the ADR touches. Ask whether an existing field, invariant, "
          "or mechanism in the codebase gives a strictly better decision that removes "
          "a root cause or eliminates a whole class of failure. Report ONLY findings "
          "that pass the strict anti-noise gate; otherwise record `\"verdict\": \"clean\"` "
          "with `\"findings\": []`.\n")
    brief = sw.write_brief(a.epic, "better-review",
                           sw.render("better-reviewer", a.epic, None, assignment))
    out = sw.start_role("better-reviewer", a.epic, f"{a.epic}/better-review",
                        f"path:{e['workspace']}", a.dry_run, spec_file=brief)
    write_json(bdir / "request.json", {
        "epic": a.epic, "created": now(), "status": "open",
        "dispatch": out.get("dispatch"), "task": out.get("task"),
        "reviewer": out.get("harness")})
    print(json.dumps({"epic": a.epic, "better_review_dir": str(bdir), "launch": out}, indent=2))


def cmd_better_record(a):
    bdir = better_review_dir(a.epic)
    bdir.mkdir(parents=True, exist_ok=True)
    rec = read_json(a.file)
    errs = sw.validate_better_review(rec)
    if errs:
        die("; ".join(errs))
    for i, f in enumerate(rec["findings"], 1):
        f["id"] = f"BR-{i}"
    rec.update({"epic": a.epic, "recorded": now(),
                "reviewer": sw.role_settings(sw.load_config(), "better-reviewer")})
    write_json(bdir / "report.json", rec)
    req_p = bdir / "request.json"
    if req_p.exists():
        req = read_json(req_p)
        req.update(status="recorded", recorded_at=rec["recorded"])
        write_json(req_p, req)
    doc_path, _ = write_review_doc(a.epic)
    print(f"better-review recorded: {rec['verdict']} ({len(rec['findings'])} finding(s))")
    if rec["findings"]:
        print(f"coordinator next: run `decide --epic {a.epic} --from-better-review` to "
              "evaluate each root-cause finding in its own 1-decision session, fold any "
              "upgrades into the ADR, then present the bulk review to the user")
    else:
        print(f"coordinator next: better-review is clean — present the ADR and bulk "
              f"review doc ({doc_path}) to the user")
    print("better-reviewer: report recorded. Send worker_done now, then stop")


def build_review_doc(epic):
    """Build the full bulk-review design document showing every decision made,
    every non-selected option (pros/cons/why rejected), and tradeoffs."""
    d = sw.state_dir(epic)
    e = epic_json(epic)
    wi = sw._load_local("work_items")
    wi_store = wi.load_store(d / "work-items.json")
    items = load_decisions(epic)
    sup_map = superseded_by_map(items)
    active_items = [x for x in items if x["decision_id"] not in sup_map]
    total_r = current_round(epic)
    overrides = sum(1 for x in items if x.get("decided_by") == "user")
    synthesized = sum(1 for x in active_items if x.get("option_source") == "synthesized")
    loss_items = [x for x in active_items if x.get("accepts_loss")]
    low_conf = [x["decision_id"] for x in active_items if x.get("confidence") == "low"]
    hard_rev = [x["decision_id"] for x in active_items
                if str(x.get("reversibility") or "").lower().startswith("hard")]
    br = read_json(better_review_dir(epic) / "report.json", default={})

    lines = [
        f"# Bulk Design Review: {e['title']}",
        "",
        f"- **Planning run**: `{epic}` · **Phase**: `{e.get('phase')}`",
        f"- **ADR**: `{e.get('adr') or '-'}` · **Branch**: `{e.get('branch')}`",
        f"- **Exploration rounds**: {total_r} · **Decisions settled**: {len(items)} "
        f"({overrides} user override(s), {synthesized} synthesized beyond initial options)",
        f"- **Final better-decision audit**: "
        + (f"`{br['verdict']}` ({len(br.get('findings') or [])} root-cause finding(s))"
           if br else "_not run yet (`better-review`)_"),
        f"- **Generated**: {now()}",
    ]
    if loss_items:
        lines.append("- **⚠️ ACCEPTED DATA LOSS / COMPROMISES (MUST CONFIRM OR OVERRIDE)**: "
                     + ", ".join(x["decision_id"] for x in loss_items))
    if low_conf:
        lines.append(f"- **Low-confidence decisions (review closely)**: {', '.join(low_conf)}")
    if hard_rev:
        lines.append(f"- **Hard-to-reverse decisions (review closely)**: {', '.join(hard_rev)}")
    lines += [
        "",
        "During exploration rounds, the independent `decision-maker` settled open "
        "design choices from verified codebase facts and work items so you were not "
        "interrupted after every round. Review all decisions, non-selected options, "
        "and tradeoffs below in one sitting — then accept as-is or reply with bulk "
        "overrides (e.g. `DEC-2: switch to Option B because ...; accept the rest`).",
        "",
    ]
    if loss_items:
        lines += [
            "## ⚠️ Accepted Data Loss / Correctness Compromises (MUST REVIEW FIRST)",
            "",
            "The following decision(s) accept potential data loss, dropped events, or "
            "state divergence after exhausting available struct/protocol fields. "
            "`accept` is blocked until you either **override** each one (`override`) or "
            "explicitly **acknowledge** it (`ack-loss`).",
            "",
        ]
        for lx in loss_items:
            la = lx.get("loss_audit") or {}
            status_str = (
                f"User override (`{lx.get('overridden_at', '')[:16]}`): \"{lx.get('override_note', '')}\""
                if lx.get("decided_by") == "user"
                else f"Acknowledged by user (`{lx['loss_acknowledged'][:16]}`): \"{lx.get('loss_ack_note', '')}\""
                if lx.get("loss_acknowledged")
                else "**AWAITING YOUR EXPLICIT APPROVAL OR OVERRIDE**")
            lines += [
                f"### {lx['decision_id']}: {lx.get('topic')} (`{lx.get('chosen_option')}`)",
                "",
                f"- **Confirmation status**: {status_str}",
                f"- **What is lost**: {la.get('what_is_lost', '-')}",
                f"- **Trigger condition**: {la.get('trigger', '-')}",
                "",
                "| Source (`path:line`) | Field / Signal Checked | Why It Cannot Prevent the Loss |",
                "|---|---|---|",
            ]
            for fc in la.get("fields_checked") or []:
                lines.append(
                    f"| `{sw.cell(fc.get('source'))}` | `{sw.cell(fc.get('field'))}` | "
                    f"{sw.cell(fc.get('why_insufficient'))} |")
            lines.append("")
    if br:
        lines += [
            "## 0. Final Better-Decision Audit (Fresh ADR + Code Review)",
            "",
            f"- **Verdict**: `{br.get('verdict')}` — {br.get('summary', '')}",
        ]
        for bf in br.get("findings") or []:
            lines.append(
                f"- **{bf.get('id')}** [`{bf.get('qualifying_reason')}`] at `{bf.get('where')}`: "
                f"{bf.get('title')} → {bf.get('better_decision')}"
                + (f" _(evaluated in `{bf['decision_id']}`)_" if bf.get("decision_id") else " _(pending `decide --from-better-review`)_"))
        lines.append("")
    lines += [
        "## 1. Work Items & Primary Context",
        "",
        wi.render_work_items_md(wi_store, compact=True).rstrip(),
        "",
        "## 2. Decision Index (Quick Scan)",
        "",
    ]
    if not items:
        lines += ["_No decisions were settled by decision-maker during this planning run._", ""]
    else:
        lines += [
            "| ID | Round | Topic | Selected Option | Source | Loss? | Non-Selected Options | Reversibility | Confidence | Decided by |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for x in items:
            non_sel = ", ".join(
                o.get("option", "-") for o in (x.get("non_selected_options") or [])
                if isinstance(o, dict)) or "-"
            rev = str(x.get("reversibility") or "-").split("—")[0].split("-")[0].strip()
            by = "**user override**" if x.get("decided_by") == "user" else "decision-maker"
            if x["decision_id"] in sup_map:
                by += f" _(superseded by {','.join(sup_map[x['decision_id']])})_"
            loss_col = "**YES**" if x.get("accepts_loss") else "no"
            lines.append(
                f"| {x['decision_id']} | r{x.get('round') or '-'} | "
                f"{sw.cell(x.get('topic'))} | `{sw.cell(x.get('chosen_option'))}` | "
                f"`{x.get('option_source', 'provided')}` | {loss_col} | "
                f"{sw.cell(non_sel)} | {sw.cell(rev)} | {x.get('confidence', '-')} | {by} |")
        lines += ["", "## 3. Detailed Decisions, Tradeoffs & Non-Selected Options", ""]
        for x in items:
            by = ("**user (override)**" if x.get("decided_by") == "user"
                  else "decision-maker")
            sup_note = (f" · **Superseded by**: `{', '.join(sup_map[x['decision_id']])}`"
                        if x["decision_id"] in sup_map else "")
            supersedes_note = (f" · **Supersedes**: `{', '.join(x['supersedes'])}`"
                               if x.get("supersedes") else "")
            lines += [
                f"### {x['decision_id']}: {x.get('topic')}",
                "",
                f"- **Kind**: `{x.get('kind')}` · **Round**: `{x.get('round') or '-'}` · "
                f"**ADR section**: `{x.get('adr_section') or '-'}`{supersedes_note}{sup_note}",
                f"- **Decided by**: {by} · **Option source**: `{x.get('option_source', 'provided')}` · "
                f"**Accepts loss**: `{'true' if x.get('accepts_loss') else 'false'}` · "
                f"**Confidence**: `{x.get('confidence', '-')}` · "
                f"**Reversibility**: {x.get('reversibility') or '-'}",
                "",
                "#### Question",
                "",
                str(x.get("question") or "-"),
                "",
                "#### Selected Option & Decision",
                "",
                f"- **Selected option**: `{x.get('chosen_option')}`",
                f"- **Decision**: {x.get('decision')}",
                "",
            ]
            if x.get("override_note"):
                orig = x.get("original_decision") or {}
                lines += [
                    f"> **Human override ({x.get('overridden_at', '')[:16]})**: "
                    f"\"{x['override_note']}\" "
                    f"(originally `{orig.get('chosen_option', '-')}` by {orig.get('decided_by', 'decision-maker')}).",
                    "",
                ]
            lines += [
                "#### Tradeoffs & Considerations",
                "",
                f"**Why chosen**: {x.get('rationale') or '-'}",
                "",
                f"**Tradeoffs**: {x.get('tradeoffs') or '-'}",
                "",
                "#### Non-Selected Options",
                "",
                "| Option | Pros | Cons | Why Not Selected |",
                "|---|---|---|---|",
            ]
            for alt in x.get("non_selected_options") or []:
                if not isinstance(alt, dict):
                    continue
                pros = "; ".join(str(p) for p in (alt.get("pros") or [])) or "-"
                cons = "; ".join(str(c) for c in (alt.get("cons") or [])) or "-"
                lines.append(
                    f"| `{sw.cell(alt.get('option'))}` | {sw.cell(pros)} | "
                    f"{sw.cell(cons)} | {sw.cell(alt.get('why_rejected'))} |")
            lines += ["", "#### Primary Facts & Evidence Cited", ""]
            for f in x.get("facts") or []:
                if isinstance(f, dict):
                    lines.append(f"- `{f.get('source', '-')}`: {f.get('statement', '')}")
            lines.append("")
            if x.get("assumptions"):
                lines += ["#### Assumptions to Check", ""] + [
                    f"- {a_}" for a_ in x["assumptions"]] + [""]
            sub_exps = x.get("sub_explorers") or []
            if sub_exps:
                lines += ["#### Extra Sub-Explorer Findings Used", ""]
                for sp in sub_exps:
                    p = Path(sp)
                    if p.exists():
                        ef = read_json(p)
                        lines.append(f"- Area `{ef.get('area', p.stem)}`: {ef.get('summary', '')}")
                lines.append("")

    lines += [
        "## 4. How to Bulk Review",
        "",
        "Reply in one message with either:",
        "- **Accept** — lock the ADR and hand off to `imple-swarm`, or",
        "- **Bulk overrides** — list only the IDs you want to change, e.g.:",
        "  - `DEC-2: switch to <option> because ...`",
        "  - `DEC-5: keep <option>, but change ...`",
        "  - `accept all other decisions`",
        "",
    ]
    return "\n".join(lines)


def write_review_doc(epic):
    out = sw.state_dir(epic) / "design-review.md"
    text = build_review_doc(epic)
    out.write_text(text)
    return out, text


def cmd_review_doc(a):
    out, text = write_review_doc(a.epic)
    print(text if a.print else out)


def round_launch(epic, r, area):
    title = (f"{epic}/r{r}: challenge" if area is None else f"{epic}/r{r}/{area}: explore")
    ls = [l for l in sw.launches_for(epic, f"{epic}/r{r}") if l["title"] == title]
    return ls[-1] if ls else None


def cmd_attention(a):
    r = current_round(a.epic)
    if not r:
        print("no exploration round yet")
        return
    lim = sw.load_config()["limits"]
    rd, areas, done, chall = round_state(a.epic, r)
    hits = []
    closed = (rd / "summary.json").exists()
    if not closed:
        waiting = [(ar, lim["expected_explorer_min"]) for ar in areas if not done[ar]]
        if all(done.values()) and not chall and round_launch(a.epic, r, None):
            waiting.append((None, lim["expected_challenger_min"]))
        for ar, exp in waiting:
            l = round_launch(a.epic, r, ar)
            took = sw.minutes_since(l["at"]) if l else None
            if took is not None and took > exp:
                hits.append(f"{ar or 'challenger'}: no report after {took:.0f} min "
                            f"(expected {exp})")
        exp_dm = lim.get("expected_decision_maker_min", 20)
        r_open, r_queued = [], []
        for bid in round_batches(a.epic, r):
            breq = batch_dir(a.epic, bid) / "request.json"
            if breq.exists():
                b = read_json(breq)
                if b.get("status") == "open":
                    r_open.append(bid)
                    took = sw.minutes_since(b.get("launched_at") or b.get("created"))
                    if took is not None and took > exp_dm:
                        hits.append(f"decision-maker ({bid}): no report after {took:.0f} min "
                                    f"(expected {exp_dm})")
                elif b.get("status") == "queued":
                    r_queued.append(bid)
        if r_queued and not r_open:
            hits.append(f"next decision-maker batch is queued ({r_queued[0]} of "
                        f"{len(r_queued)} remaining): run `decide --epic {a.epic}`")
    bd_root = decisions_dir(a.epic) / "batches"
    if bd_root.exists():
        exp_dm = lim.get("expected_decision_maker_min", 20)
        r_bids = set(round_batches(a.epic, r))
        for breq in sorted(bd_root.glob("*/request.json")):
            bid = breq.parent.name
            if bid in r_bids:
                continue
            b = read_json(breq)
            if b.get("status") == "open":
                took = sw.minutes_since(b.get("created"))
                if took is not None and took > exp_dm:
                    hits.append(f"decision-maker ({bid}): no report after {took:.0f} min "
                                f"(expected {exp_dm})")
    br_req = better_review_dir(a.epic) / "request.json"
    if br_req.exists() and not (better_review_dir(a.epic) / "report.json").exists():
        b = read_json(br_req)
        exp_br = lim.get("expected_better_reviewer_min", 20)
        took = sw.minutes_since(b.get("created"))
        if took is not None and took > exp_br:
            hits.append(f"better-reviewer: no report after {took:.0f} min (expected {exp_br})")
    br_rep = read_json(better_review_dir(a.epic) / "report.json", default={})
    if br_rep and br_rep.get("verdict") == "findings":
        pend_br = [f["id"] for f in (br_rep.get("findings") or []) if not f.get("decision_id")]
        if pend_br:
            hits.append(f"better-review findings awaiting `decide --from-better-review`: "
                        f"{', '.join(pend_br)}")
    unacked_loss = unacked_plan_loss_decisions(a.epic)
    if unacked_loss:
        ids = ", ".join(x["decision_id"] for x in unacked_loss)
        hits.append(f"accepted data loss awaiting explicit user confirmation or override: {ids}")
    for ar in areas:
        if done[ar]:
            fs = read_json(rd / f"findings-{ar}.json")["findings"]
            if fs and all(f["kind"] == "unknown" for f in fs):
                hits.append(f"{ar}: came back with only unknowns ({len(fs)})")
            elif not fs:
                hits.append(f"{ar}: came back with no findings")
    sums = [read_json(round_dir(a.epic, i) / "summary.json") for i in range(1, r + 1)
            if (round_dir(a.epic, i) / "summary.json").exists()]
    if len(sums) >= 2 and not sums[-1]["converged"] and \
            sums[-1]["new_decision_findings"] >= sums[-2]["new_decision_findings"] > 0:
        hits.append(f"not converging: rounds {sums[-2]['round']}-{sums[-1]['round']} "
                    f"found {sums[-2]['new_decision_findings']} then "
                    f"{sums[-1]['new_decision_findings']} new decision-level findings")
    steered = sw.load_jsonl(rd / "steers.jsonl")
    if hits and steered:
        hits.append(f"you already stepped in {len(steered)} time(s) this round")
    print("\n".join(f"- {h}" for h in hits) if hits else "nothing needs you to step in")


def cmd_steer(a):
    r = current_round(a.epic)
    if not r:
        die("no round yet")
    rd, areas, done, chall = round_state(a.epic, r)
    if (rd / "summary.json").exists():
        die(f"round {r} is closed; put the direction in the next round's areas")
    if bool(a.area) == bool(a.challenger):
        die("give exactly one of --area A or --challenger")
    if a.area and a.area not in areas:
        die(f"area {a.area} is not in round {r}")
    who = a.area or None
    l = round_launch(a.epic, r, who)
    if not l:
        die(f"no session recorded for {a.area or 'the challenger'} in round {r}")
    text = Path(a.file).read_text().strip()
    if not text:
        die("the direction file is empty")
    reported = done[who] if who else chall is not None
    rec_cmd = (f"finding --epic {a.epic} --round {r} --area {who}" if who
               else f"challenge-record --epic {a.epic} --round {r}")
    lines = ["## Direction from the coordinator", "",
             "The coordinator looked at why this is taking long or coming back thin, "
             "and decided how you should go on. Follow it. It changes how you look, "
             "not what you report: every finding still needs its evidence, and "
             "the ADR is still the user's to decide.", "", text, ""]
    lines.append(f"Then record your report again with `{rec_cmd}` (it replaces the "
                 "earlier one) and report done." if reported else
                 f"Then record your report with `{rec_cmd}` and report done.")
    n = sw.send_steer(a.epic, rd, f"r{r}-{who or 'challenger'}", l["dispatch"],
                      f"r{r} {who or 'challenger'}: coordinator direction", text, lines,
                      {"round": r, "to": who or "challenger", "reported_before": reported},
                      a.dry_run, reply_to=a.reply_to)
    print(f"sent direction {n} to {who or 'the challenger'} (dispatch {l['dispatch']})")


def cmd_close_round(a):
    r = current_round(a.epic)
    rd, areas, done, chall = round_state(a.epic, r)
    if not all(done.values()) or not chall:
        die(f"round {r} is incomplete; see `round-status`")
    open_batches, queued_batches = [], []
    for bid in round_batches(a.epic, r):
        breq = batch_dir(a.epic, bid) / "request.json"
        if breq.exists():
            st = read_json(breq).get("status")
            if st == "open":
                open_batches.append(bid)
            elif st == "queued":
                queued_batches.append(bid)
    if open_batches:
        die(f"round {r} still has running decision-maker batch(es): {', '.join(open_batches)}; "
            "wait for worker_done before closing the round")
    if queued_batches:
        die(f"round {r} still has queued decision-maker batch(es): {', '.join(queued_batches)}; "
            f"run `decide --epic {a.epic}` to launch `{queued_batches[0]}` before closing the round")
    c = round_counts(a.epic, r)
    c["open_questions"] = a.open_questions
    c["converged"] = (c["new_decision_findings"] == 0 and c["challenge"] == "converged"
                      and a.open_questions == 0)
    c["steers"] = len(sw.load_jsonl(rd / "steers.jsonl"))
    c["closed"] = now()
    (rd / "adr-after.md").write_text(adr_path(a.epic).read_text())
    write_json(rd / "summary.json", c)
    rel_launches = list(sw.launches_for(a.epic, f"{a.epic}/r{r}"))
    for bid in (round_batches(a.epic, r) or [f"R{r}"]):
        rel_launches += sw.launches_for(a.epic, f"{a.epic}/d/{bid}")
        rel_launches += sw.launches_for(a.epic, f"{a.epic}/sub/{bid}/")
    for l in rel_launches:
        sw.release(l, a.dry_run)
    maxr = sw.load_config()["limits"]["max_rounds"]
    if c["converged"]:
        update_epic(a.epic, phase="converged")
        write_review_doc(a.epic)
        nxt = (f"converged: run `better-review --epic {a.epic}` (fresh root-cause "
               "audit on the finished ADR + code) before presenting `design-review.md` "
               "to the user")
    elif r >= maxr:
        update_epic(a.epic, phase="max_rounds")
        write_review_doc(a.epic)
        nxt = (f"max_rounds ({maxr}) reached: run `better-review --epic {a.epic}`, then "
               "present the ADR, bulk review doc, and what is still open to the user")
    else:
        nxt = ("not converged: fold explorer findings and decision-maker decisions into the ADR, "
               "plan the next areas, then `explore` (no need to interrupt the user)")
    print(json.dumps(c, indent=2))
    print(f"next: {nxt}")


def cmd_accept(a):
    e = epic_json(a.epic)
    if e.get("phase") not in ("converged", "max_rounds") and not a.force:
        die(f"epic is {e.get('phase')}; accept follows a converged round "
            "(or --force when the user accepts it anyway)")
    br = read_json(better_review_dir(a.epic) / "report.json", default={})
    if not br and not a.force:
        die(f"run `better-review --epic {a.epic}` first so a fresh agent audits the "
            "finished ADR + code for root-cause upgrades before acceptance "
            "(or pass --force if the user explicitly skipped it)")
    if br and br.get("verdict") == "findings" and not a.force:
        pend_br = [f["id"] for f in (br.get("findings") or []) if not f.get("decision_id")]
        if pend_br:
            die(f"better-review finding(s) {', '.join(pend_br)} have not been evaluated "
                f"yet; run `decide --epic {a.epic} --from-better-review` first")
    unacked = unacked_plan_loss_decisions(a.epic)
    if unacked:
        ids = ", ".join(x["decision_id"] for x in unacked)
        die(f"decision(s) {ids} accept data loss (`accepts_loss: true`) without explicit "
            "user confirmation. Show their `loss_audit` table at the top of "
            "`design-review.md` to the user first, then either `override` with a non-loss "
            f"option or run `ack-loss --epic {a.epic} --id DEC-N --note \"...\"`")
    path = adr_path(a.epic)
    text = path.read_text()
    if adr_status(text) != "Accepted":
        die(f"set the ADR's Status to Accepted first ({path})")
    items = load_decisions(a.epic)
    extra_rel = None
    if items:
        _, rev_text = write_review_doc(a.epic)
        extra_rel = f"docs/decisions/{a.epic}-plan.md"
        doc_repo_path = Path(e["workspace"]) / extra_rel
        doc_repo_path.parent.mkdir(parents=True, exist_ok=True)
        doc_repo_path.write_text(rev_text)
    sha = commit_adr(e, path, text, extra_rel=extra_rel)
    upd = {"phase": "accepted", "accepted": now(), "adr_commit": sha}
    if extra_rel:
        upd["decisions_doc"] = {"path": extra_rel, "commit": sha, "count": len(items)}
    update_epic(a.epic, **upd)
    print(f"accepted {path}" + (f" + {extra_rel}" if extra_rel else "")
          + f"; committed as {sha[:10]}")


def commit_adr(e, path, text, extra_rel=None):
    """Commit the ADR file (and planning bulk-review decision doc, if any) on
    the epic branch before anything is built on it. Other work is left alone."""
    ws, rel = e["workspace"], str(path.relative_to(e["workspace"]))
    branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws)
    if branch != e["branch"]:
        die(f"workspace is on {branch or 'a detached HEAD'}, not the epic branch "
            f"{e['branch']}; switch back before accepting")
    rels = [rel] + ([extra_rel] if extra_rel else [])
    if not git("status", "--porcelain", "--", *rels, cwd=ws):
        return git("log", "-1", "--format=%H", "--", rel, cwd=ws)  # already in
    m = re.match(r"#\s*(\d+)\.?\s*(.+)", text.strip().splitlines()[0])
    title = f"{m.group(1)} {m.group(2).strip()}" if m else path.stem
    out, err = git("add", "--", *rels, cwd=ws, check=True)
    if out is None:
        die(f"git add {' '.join(rels)} failed: {err}", code=1)
    out, err = git("commit", "-m", f"docs(adr): {title}", "--only", "--", *rels,
                   cwd=ws, check=True)
    if out is None:
        die(f"committing {' '.join(rels)} failed: {err}", code=1)
    return git("rev-parse", "HEAD", cwd=ws)


def cmd_handoff(a):
    e = epic_json(a.epic)
    if e.get("phase") != "accepted":
        die("handoff follows `accept`")
    d = sw.state_dir(a.epic)
    plan_p = d / "imple-plan.json"
    plan = read_json(plan_p)
    errors, warnings, groups = sw.check_plan(plan)
    for w in warnings:
        print(f"warning: {w}")
    if errors:
        for x in errors:
            print(f"error: {x}")
        sys.exit(1)
    if not (d / "imple-plan.md").exists():
        die(f"write {d / 'imple-plan.md'} (the human summary) too")
    if git("status", "--porcelain", "--", e["adr"], cwd=e["workspace"]):
        die(f"{e['adr']} has uncommitted changes since `accept`; the ADR must be "
            "committed exactly as accepted. Revert them, or re-open the ADR with the user")
    plan["adr"] = e["adr"]
    write_json(plan_p, plan)
    update_epic(a.epic, phase="handed_off", handed_off=now())
    imple = Path(sw.__file__).resolve()
    print("imple-swarm plan ok:")
    for pid, title, fids in groups:
        print(f"  {pid} {title}: {', '.join(fids)}")
    dl = e.get("delivery") or {}
    print(f"\nimple-swarm picks it up from {e['workspace']} (branch {e['branch']}, "
          f"delivers to {dl.get('target', '?')} by {dl.get('method', '?')}):\n"
          f"  /imple-swarm {a.epic}\n"
          f"which runs `python3 {imple} init --epic {a.epic} --from-plan-swarm {a.epic}`.")


def cmd_cleanup(a):
    for l in sw.launches_for(a.epic, f"{a.epic}/"):
        sw.release(l, a.dry_run)
    e = epic_json(a.epic)
    print("all plan-swarm sessions released. The epic worktree "
          f"{e['workspace']} (branch {e['branch']}, holding the ADR) is kept"
          + (": imple-swarm builds on it." if e.get("phase") == "handed_off" else
             "; remove it with `orca worktree rm` only if the user drops this plan."))


def cmd_status(a):
    e = epic_json(a.epic)
    print(f"epic {a.epic}: phase {e.get('phase')} · ADR {e.get('adr') or '-'} · "
          f"branch {e.get('branch')}")
    for r in range(1, current_round(a.epic) + 1):
        s = round_dir(a.epic, r) / "summary.json"
        c = read_json(s) if s.exists() else round_counts(a.epic, r)
        print(f"  round {r}: {c['reported']}/{c['areas']} areas, "
              f"{c['new_decision_findings']} new decision findings, challenge "
              f"{c['challenge'] or '-'}, open decisions {c['open_decisions']}"
              + (f", {'converged' if c.get('converged') else 'not converged'}"
                 if s.exists() else " (open)"))


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(prog="planswarm.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, fn, epic=True, dry=False):
        c = sub.add_parser(name)
        if epic:
            c.add_argument("--epic", required=True)
        if dry:
            c.add_argument("--dry-run", action="store_true")
        c.set_defaults(fn=fn)
        return c

    c = cmd("config", sw.cmd_config, epic=False)
    c.add_argument("action", choices=["init", "show", "argv"])
    c.add_argument("role", nargs="?")
    c.add_argument("--force", action="store_true")
    cmd("doctor", cmd_doctor, epic=False)
    c = cmd("start", sw.cmd_start, epic=False, dry=True)
    c.add_argument("--request", required=True, help="the need, in your words, or @file")
    c.add_argument("--worktree", default="current")
    c = cmd("delivery-scan", sw.cmd_delivery_scan, epic=False)
    c.add_argument("--json", action="store_true")
    c.add_argument("--no-fetch", action="store_true")
    c = cmd("init", cmd_init, dry=True)
    c.add_argument("--title")
    c.add_argument("--from-research-swarm", metavar="SLUG",
                   help="continue from an accepted research-swarm report")
    sw.add_delivery_args(c)
    sw.add_work_item_args(c)
    c.add_argument("--no-fetch-work-items", action="store_true",
                   help="register GitLab work items at init without fetching yet")
    c = cmd("work-item", sw.cmd_work_item)
    c.add_argument("action", choices=["add", "fetch", "show"])
    c.add_argument("--url", action="append", default=[], help="GitLab URL (repeatable)")
    c.add_argument("--project", help="GitLab project ID or path")
    c.add_argument("--group", help="GitLab group ID or path (for epics)")
    c.add_argument("--issue", type=int, action="append", default=[], help="GitLab issue IID")
    c.add_argument("--mr", type=int, action="append", default=[], help="GitLab MR IID")
    c.add_argument("--host", help="GitLab hostname")
    sw.add_work_item_args(c)
    c.add_argument("--no-fetch", action="store_true", help="add refs without fetching")
    c.add_argument("--allow-partial", action="store_true", help="keep partial results on error")
    c.add_argument("--json", action="store_true", help="for show: print raw JSON store")
    cmd("researches", cmd_researches, epic=False).add_argument("--all", action="store_true")
    cmd("adr-new", cmd_adr_new).add_argument("--title", required=True)
    cmd("approve-draft", cmd_approve_draft)
    cmd("explore", cmd_explore, dry=True).add_argument(
        "--areas", required=True, help="JSON list of areas for this round")
    c = cmd("finding", cmd_finding)
    c.add_argument("--round", type=int, required=True)
    c.add_argument("--area", required=True)
    c.add_argument("--file", required=True)
    cmd("challenge", cmd_challenge, dry=True)
    c = cmd("challenge-record", cmd_challenge_record)
    c.add_argument("--round", type=int, required=True)
    c.add_argument("--file", required=True)
    c = cmd("decide", cmd_decide, dry=True)
    c.add_argument("--round", type=int, help="round number (default: current round)")
    c.add_argument("--question", help="ad-hoc question instead of a round batch")
    c.add_argument("--options", help="JSON array or comma-separated options (with --question)")
    c.add_argument("--option", action="append", default=[], help="single option (repeatable)")
    c.add_argument("--risk-of-loss", action="store_true",
                   help="with --question: mark this 1-decision session as loss-sensitive")
    c.add_argument("--from-better-review", action="store_true",
                   help="launch one isolated 1-decision session per better-review finding")
    c.add_argument("--evidence-file", help="file with raw verifiable facts only")
    sw.add_work_item_args(c)
    c.add_argument("--refresh-work-items", action="store_true")
    c.add_argument("--prompt-only", action="store_true",
                   help="assemble request.json and prompt.md without launching Orca")
    c.add_argument("--force", action="store_true", help="launch another batch for this round")
    c = cmd("sub-explore", cmd_sub_explore, dry=True)
    c.add_argument("--batch", required=True, help="decision batch id, e.g. R1")
    c.add_argument("--areas", required=True, help="JSON file of exploration areas")
    c.add_argument("--worktree", help="override worktree path to explore")
    c = cmd("sub-explorer-finding", cmd_sub_explorer_finding)
    c.add_argument("--batch", required=True, help="decision batch id, e.g. R1")
    c.add_argument("--area", required=True, help="area id from areas.json")
    c.add_argument("--file", required=True, help="JSON findings file")
    c = cmd("sub-explore-status", cmd_sub_explore_status)
    c.add_argument("--batch", required=True, help="decision batch id, e.g. R1")
    c = cmd("decision-record", cmd_decision_record)
    c.add_argument("--batch", required=True, help="decision batch id, e.g. R1")
    c.add_argument("--file", required=True, help="JSON decision batch file")
    c = cmd("decisions", cmd_decisions)
    c.add_argument("--id", help="print full JSON of one decision (e.g. DEC-1)")
    c.add_argument("--json", action="store_true")
    c = cmd("ack-loss", cmd_ack_loss)
    c.add_argument("--id", required=True, help="decision id with accepts_loss=true, e.g. DEC-2")
    c.add_argument("--note", required=True, help="user's explicit confirmation note")
    c = cmd("override", cmd_override)
    c.add_argument("--id", required=True, help="decision id to override, e.g. DEC-2")
    c.add_argument("--option", required=True, help="user's chosen option")
    c.add_argument("--decision", help="updated concrete decision text (defaults to --note)")
    c.add_argument("--note", required=True, help="user's rationale / direction")
    c.add_argument("--accepts-loss", action="store_true",
                   help="set only if the user's overridden choice itself accepts data loss")
    c = cmd("better-review", cmd_better_review, dry=True)
    c.add_argument("--again", action="store_true", help="re-run after ADR edits")
    c.add_argument("--force", action="store_true", help="run even if phase is not converged")
    c = cmd("better-record", cmd_better_record)
    c.add_argument("--file", required=True, help="JSON audit file from better-reviewer")
    cmd("review-doc", cmd_review_doc).add_argument("--print", action="store_true")
    cmd("round-status", cmd_round_status).add_argument("--round", type=int)
    cmd("attention", cmd_attention)
    c = cmd("steer", cmd_steer, dry=True)
    c.add_argument("--area")
    c.add_argument("--challenger", action="store_true")
    c.add_argument("--file", required=True, help="the direction, as markdown")
    c.add_argument("--reply-to", help="message id of the session's `ask` this answers")
    cmd("close-round", cmd_close_round, dry=True).add_argument(
        "--open-questions", type=int, required=True,
        help="questions for the user this round raised that are still unanswered")
    cmd("accept", cmd_accept).add_argument("--force", action="store_true")
    cmd("handoff", cmd_handoff)
    cmd("cleanup", cmd_cleanup, dry=True)
    cmd("status", cmd_status)
    a = p.parse_args()
    if a.cmd == "init":
        a.plan = None
    a.fn(a)


if __name__ == "__main__":
    main()
