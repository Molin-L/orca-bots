#!/usr/bin/env python3
"""plan-swarm: ADR-first planning swarm on Orca.

The coordinator (the user's session) drafts an ADR and settles it with the
user; explorer sessions check it against the real codebase and environment;
a challenger finds what an implementor would still have to decide. Rounds
repeat until nothing new turns up. The result is an accepted ADR plus an
imple-swarm plan.

Reuses imple-swarm's launcher (Orca chat/terminal launch, trust prompts,
session cleanup), so the imple-swarm skill must be installed next to this one.

  config init|show|argv ROLE      per-role harness config
  doctor                          check Orca, harness CLIs, skills, imple-swarm
  delivery-scan                   where this repo delivers work (default branch,
                                  release trains, written conventions)
  init --epic SLUG --target B --deliver M
                                  epic branch + worktree off the target, Orca Run
  init --epic SLUG --from-research-swarm R
                                  continue on research R's branch, worktree and
                                  delivery; its report seeds the ADR
  researches                      accepted research-swarm reports for this repo
  adr-new --epic SLUG --title T   create docs/adr/NNNN-<slug>.md from the template
  approve-draft --epic SLUG       the user approved the draft; exploring may start
  explore --epic SLUG             launch one explorer per area of the next round
  finding --epic --round --area   record an explorer's findings (explorer calls)
  challenge --epic SLUG           launch the challenger for the current round
  challenge-record --epic --round record the challenger's report (challenger calls)
  round-status --epic SLUG        what each session of the round reported
  attention --epic SLUG           sessions running long, explorers coming back
                                  empty, rounds that stop converging
  steer --epic --area A|--challenger --file F
                                  your direction to a struggling session
  close-round --epic SLUG         count what is new, decide converged or not
  accept --epic SLUG              the user accepted the final ADR
  handoff --epic SLUG             validate the imple-swarm plan, print how to run it
  cleanup --epic SLUG             release every session of this planning run
  status --epic SLUG              one screen summary
"""
import argparse
import concurrent.futures as cf
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
NAME = "plan-swarm"
LAUNCH_ROLES = ("explorer", "challenger")
FINDING_KINDS = ("confirms", "contradicts", "new_fact", "unknown", "alternative", "risk")
NEW_KINDS = set(FINDING_KINDS) - {"confirms"}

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
    },
    "limits": {"max_rounds": 4, "max_parallel_explorers": 4,
               "auto_trust_swarm_folders": True,
               # `attention` flags a session that has not reported after this long
               "expected_explorer_min": 20, "expected_challenger_min": 20},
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
    print(d)
    print(f"continuing on research branch {dl['epic_branch']} in {ws}; delivers to "
          f"{dl['target']} by {dl['method']}. Research report: {r.get('report')}")

def cmd_doctor(a):
    print(f"ok   imple-swarm launcher {Path(sw.__file__).resolve()}")
    sw.cmd_doctor(a)


def context_path(epic):
    return sw.state_dir(epic) / "context.md"


def context_lines(epic):
    return (f"User context: `{context_path(epic)}`. **Read it first**, with the "
            "ADR's Decision log. Whatever either one settles is settled: do not "
            "raise it again as a question or an open decision. If the code "
            "contradicts a settled entry, report that with evidence and cite the "
            "entry (`C<n>` or the log row).\n\n")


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
    ctx = context_path(a.epic)
    if not ctx.exists():
        ctx.write_text((SKILL_DIR / "references" / "context-template.md").read_text()
                       .replace("{{TITLE}}", a.title).replace("{{EPIC}}", a.epic))
    print(f"{ctx} (fill in what the user already told you before `approve-draft`)")


def cmd_approve_draft(a):
    e = epic_json(a.epic)
    ctx = context_path(a.epic)
    if not ctx.exists() or '- C1: "…"' in ctx.read_text() or not re.search(
            r"^- C\d+:", ctx.read_text(), re.M):
        die(f"write the user context first: {ctx} needs the user's need, and every "
            "answer, constraint and preference they already gave, as `- C<n>:` "
            "entries. Explorers and the challenger read it so they do not ask again")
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
            f"ADR under review: `{adr_path(epic)}`\n\n" + context_lines(epic)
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
                  f"ADR: `{adr_path(a.epic)}`\n\n" + context_lines(a.epic) +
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


def cmd_round_status(a):
    r = a.round or current_round(a.epic)
    if not r:
        print("no exploration round yet")
        return
    rd, areas, done, chall = round_state(a.epic, r)
    for ar in areas:
        print(f"  {ar:<16} {'reported' if done[ar] else 'waiting'}")
    print(f"  {'challenger':<16} {chall['verdict'] if chall else 'not started / waiting'}")
    print(json.dumps(round_counts(a.epic, r), indent=2))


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
    c = round_counts(a.epic, r)
    c["open_questions"] = a.open_questions
    c["converged"] = (c["new_decision_findings"] == 0 and c["challenge"] == "converged"
                      and a.open_questions == 0)
    c["steers"] = len(sw.load_jsonl(rd / "steers.jsonl"))
    c["closed"] = now()
    (rd / "adr-after.md").write_text(adr_path(a.epic).read_text())
    write_json(rd / "summary.json", c)
    for l in sw.launches_for(a.epic, f"{a.epic}/r{r}"):
        if l["title"].startswith(f"{a.epic}/r{r}/") or \
                l["title"] == f"{a.epic}/r{r}: challenge":
            sw.release(l, a.dry_run)
    maxr = sw.load_config()["limits"]["max_rounds"]
    if c["converged"]:
        update_epic(a.epic, phase="converged")
        nxt = "converged: ask the user to accept the ADR, then `accept`"
    elif r >= maxr:
        update_epic(a.epic, phase="max_rounds")
        nxt = (f"not converged after {maxr} rounds: show the user what is still "
               "open and ask: accept as is, or allow another round")
    else:
        nxt = "not converged: ask the user the open questions, update the ADR, " \
              "write the next areas, then `explore`"
    print(json.dumps(c, indent=2))
    print(f"next: {nxt}")


def cmd_accept(a):
    e = epic_json(a.epic)
    if e.get("phase") not in ("converged", "max_rounds") and not a.force:
        die(f"epic is {e.get('phase')}; accept follows a converged round "
            "(or --force when the user accepts it anyway)")
    path = adr_path(a.epic)
    text = path.read_text()
    if adr_status(text) != "Accepted":
        die(f"set the ADR's Status to Accepted first ({path})")
    sha = commit_adr(e, path, text)
    update_epic(a.epic, phase="accepted", accepted=now(), adr_commit=sha)
    print(f"accepted {path}; committed as {sha[:10]}")


def commit_adr(e, path, text):
    """Commit the ADR file alone, on the epic branch, before anything is
    built on it. Other staged or unstaged work in the repo is left alone."""
    ws, rel = e["workspace"], str(path.relative_to(e["workspace"]))
    branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws)
    if branch != e["branch"]:
        die(f"workspace is on {branch or 'a detached HEAD'}, not the epic branch "
            f"{e['branch']}; switch back before accepting")
    if not git("status", "--porcelain", "--", rel, cwd=ws):
        return git("log", "-1", "--format=%H", "--", rel, cwd=ws)  # already in
    m = re.match(r"#\s*(\d+)\.?\s*(.+)", text.strip().splitlines()[0])
    title = f"{m.group(1)} {m.group(2).strip()}" if m else path.stem
    out, err = git("add", "--", rel, cwd=ws, check=True)
    if out is None:
        die(f"git add {rel} failed: {err}", code=1)
    out, err = git("commit", "-m", f"docs(adr): {title}", "--only", "--", rel,
                   cwd=ws, check=True)
    if out is None:
        die(f"committing {rel} failed: {err}", code=1)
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
