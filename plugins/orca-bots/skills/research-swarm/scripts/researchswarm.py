#!/usr/bin/env python3
"""research-swarm: wave-based research on Orca, run like a heuristic search.

The lead (the user's session) scopes the problem with the user, then runs
waves: it picks the most promising directions, designs experiments with
predictions written down before they run, launches workers, and analyses
what comes back. Explorers read (code, history, docs, the web); experimenters
run code in throwaway worktrees. Each analysis updates the hypotheses and
picks the next wave, until the question is answered, the budget is spent,
or the search hits a dead end. The result is a research report committed to
the repo, which plan-swarm can start an ADR from.

Reuses imple-swarm's launcher (Orca chat/terminal launch, trust prompts,
session cleanup, delivery), so imple-swarm must be installed next to it.

  config init|show|argv ROLE      per-role harness config
  doctor                          check Orca, harness CLIs, skills, imple-swarm
  start --request TEXT            open a lead session in Orca
  delivery-scan                   where this repo delivers work
  init --epic SLUG --target B --deliver M
                                  research branch + worktree off the target, Orca Run
  scope --epic SLUG --file F      record the problem scope (question, criteria, budget)
  scope-approve --epic SLUG       the user approved the scope; waves may start
  wave --epic SLUG --file F       validate a wave's experiments and launch the workers
  result --epic --wave --exp --file
                                  record one worker's result (workers call this)
  wave-status --epic SLUG         who has reported in the current wave
  attention --epic SLUG           workers past their timebox, blocked results,
                                  a search that has stopped moving
  steer --epic --exp X --file F   your direction to a struggling worker (how to
                                  run the experiment as designed, never a new design)
  close-wave --epic SLUG --file F record the lead's analysis; release the wave
  hypotheses --epic SLUG          the hypothesis register
  report-new --epic SLUG          create docs/research/NNNN-<slug>.md from the template
  report-figures --epic SLUG      launch the reporter: D3 figures of the results,
                                  as a self-contained docs/research/NNNN-<slug>.html
  figures --epic --file F --html H
                                  check the figure manifest against the recorded
                                  results; build the page (the reporter calls this)
  accept --epic SLUG              the user accepted the report; commit it
  handoff --epic SLUG             how plan-swarm starts an ADR from this research
  deliver --epic SLUG             land the report alone (no plan-swarm), as decided at init
  cleanup --epic SLUG             release sessions, remove experiment worktrees
  status --epic SLUG              one screen summary
"""
import argparse
import concurrent.futures as cf
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
NAME = "research-swarm"
LAUNCH_ROLES = ("explorer", "experimenter", "reporter")
EXP_KINDS = ("explore", "experiment")
OUTCOMES = ("supports", "refutes", "inconclusive")
H_STATUS = ("open", "supported", "refuted", "inconclusive", "dropped")
VERDICTS = ("continue", "answered", "dead_end", "scope_change")
RESEARCH_DIRS = ("docs/research", "doc/research", "research", "docs/investigations")

DEFAULT_CONFIG = {
    "_doc": "research-swarm role config; same keys as imple-swarm.json. harness: "
            "claude | codex | agy | pi. surface: chat | terminal (mode applies to "
            "terminal). The lead is the session you run the skill in (or open "
            "with `start`).",
    "defaults": {"harness": "claude", "model": "opus", "effort": "high",
                 "surface": "chat", "mode": "yolo", "start_args": []},
    "roles": {
        "lead": {"harness": "claude", "model": "opus", "effort": "high"},
        "explorer": {"harness": "claude", "model": "opus", "effort": "medium"},
        "experimenter": {"harness": "claude", "model": "opus", "effort": "medium"},
        "reporter": {"harness": "claude", "model": "opus", "effort": "high"},
    },
    "limits": {"max_waves": 5, "max_parallel_workers": 4,
               "auto_trust_swarm_folders": True},
}


def load_imple_swarm():
    for c in (os.environ.get("IMPLE_SWARM_DIR"), SKILL_DIR.parent / "imple-swarm"):
        if c and (Path(c) / "scripts" / "swarm.py").exists():
            spec = importlib.util.spec_from_file_location(
                "imple_swarm", Path(c) / "scripts" / "swarm.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    sys.exit("research-swarm: the imple-swarm skill must be installed next to this "
             f"one ({SKILL_DIR.parent / 'imple-swarm'}), or set IMPLE_SWARM_DIR")


sw = load_imple_swarm()
sw.use_profile(NAME, LAUNCH_ROLES, DEFAULT_CONFIG, SKILL_DIR / "references" / "roles",
               Path(__file__).resolve(), self_role="lead")
die, read_json, write_json, now, git = sw.die, sw.read_json, sw.write_json, sw.now, sw.git


# ---------------------------------------------------------------- state

def epic_json(epic):
    return read_json(sw.state_dir(epic) / "epic.json")


def update_epic(epic, **upd):
    e = epic_json(epic)
    e.update(upd)
    write_json(sw.state_dir(epic) / "epic.json", e)
    return e


def wave_dir(epic, w):
    return sw.state_dir(epic) / "waves" / str(w)


def current_wave(epic):
    d = sw.state_dir(epic) / "waves"
    nums = [int(p.name) for p in d.iterdir() if p.name.isdigit()] if d.exists() else []
    return max(nums) if nums else 0


def load_h(epic):
    return read_json(sw.state_dir(epic) / "hypotheses.json", default={"items": {}})["items"]


def save_h(epic, items):
    write_json(sw.state_dir(epic) / "hypotheses.json", {"items": items})


def add_hypotheses(epic, items, new, wave, errs):
    for i, h in enumerate(new or []):
        if not h.get("id") or not re.fullmatch(r"H[0-9]+[a-z]?", h["id"]):
            errs.append(f"new hypothesis #{i}: id must look like H1, H2, H2a")
        elif h["id"] in items:
            errs.append(f"hypothesis {h['id']} already exists")
        elif not h.get("statement") or not h.get("why"):
            errs.append(f"hypothesis {h.get('id')}: statement and why are required")
        elif h.get("oracle") is not None and check_oracle(h["oracle"], h["id"], errs):
            pass
        else:
            items[h["id"]] = {"id": h["id"], "statement": h["statement"], "why": h["why"],
                              "status": "open", "since_wave": wave, "history": [],
                              "oracle": h.get("oracle")}


ORACLE_VERDICTS = ("pursue", "prune")


def check_oracle(o, hid, errs):
    """An oracle is the best case: what settling this hypothesis could gain at
    most, estimated from data we already have, before any budget is spent.
    Returns True when it is invalid (errors appended)."""
    n = len(errs)
    if not isinstance(o, dict):
        errs.append(f"{hid}: oracle must be {{ceiling, basis, verdict}}")
        return True
    if not o.get("ceiling"):
        errs.append(f"{hid}: oracle.ceiling is required: the most this hypothesis could "
                    "explain or gain if fully true, as a number where possible")
    if not o.get("basis"):
        errs.append(f"{hid}: oracle.basis is required: the existing data the ceiling "
                    "comes from (w<n>/<id>, or a path, query or dashboard)")
    if o.get("verdict") not in ORACLE_VERDICTS:
        errs.append(f"{hid}: oracle.verdict must be one of {ORACLE_VERDICTS}")
    return len(errs) > n


def scope_of(epic):
    p = sw.state_dir(epic) / "scope.json"
    if not p.exists():
        die("no scope yet; write it and run `scope` first")
    return read_json(p)


# ---------------------------------------------------------------- setup

def cmd_doctor(a):
    print(f"ok   imple-swarm launcher {Path(sw.__file__).resolve()}")
    sw.cmd_doctor(a)


def cmd_scope(a):
    e = epic_json(a.epic)
    if e.get("phase") not in (None, "scoping", "needs_user"):
        die(f"research is {e.get('phase')}; the scope changes only while scoping, "
            "or when a wave sent it back to the user (scope_change)")
    s = read_json(a.file)
    errs = []
    for k in ("question", "why", "informs"):
        if not s.get(k):
            errs.append(f"{k} is required")
    for k in ("in_scope", "out_of_scope", "success_criteria"):
        if not isinstance(s.get(k), list) or not s[k]:
            errs.append(f"{k} must be a non-empty list")
    items = load_h(a.epic)
    add_hypotheses(a.epic, items, s.get("hypotheses"), 0, errs)
    if not items:
        errs.append("give at least one starting hypothesis (hypotheses: [{id, "
                    "statement, why}])")
    lim = sw.load_config()["limits"]
    b = s.setdefault("budget", {})
    b.setdefault("max_waves", lim["max_waves"])
    b.setdefault("max_parallel", lim["max_parallel_workers"])
    if errs:
        die("; ".join(errs))
    s["recorded"] = now()
    hist = sw.state_dir(a.epic) / "scope-history.jsonl"
    old = sw.state_dir(a.epic) / "scope.json"
    if old.exists():
        with open(hist, "a") as fh:
            fh.write(json.dumps(read_json(old)) + "\n")
    write_json(old, s)
    save_h(a.epic, items)
    update_epic(a.epic, phase="scoping")
    print(f"scope recorded: {len(s['success_criteria'])} success criteria, "
          f"{len(items)} hypothesis(es), budget {b['max_waves']} waves × "
          f"{b['max_parallel']} workers. Show it to the user, then `scope-approve`.")


def cmd_scope_approve(a):
    scope_of(a.epic)
    sw.require_context(a.epic, "the scope is approved")
    update_epic(a.epic, phase="searching", scope_approved=now())
    print("scope approved; design wave 1 and run `wave`.")


# ---------------------------------------------------------------- waves

def validate_wave(epic, wv, items):
    errs = []
    add_hypotheses(epic, items, wv.get("new_hypotheses"), None, errs)
    dirs = wv.get("directions")
    if not isinstance(dirs, list) or not dirs:
        errs.append("directions must be a non-empty list: why this wave, which "
                    "hypotheses it goes after, and why they are the most promising now")
    exps = wv.get("experiments")
    if not isinstance(exps, list) or not exps:
        return errs + ["experiments must be a non-empty list"]
    ids = set()
    for i, x in enumerate(exps):
        tag = f"experiment {x.get('id') or '#' + str(i)}"
        if not x.get("id") or not re.fullmatch(r"[A-Za-z0-9._-]+", x["id"]):
            errs.append(f"{tag}: id invalid")
        elif x["id"] in ids:
            errs.append(f"{tag}: duplicate id")
        ids.add(x.get("id"))
        if x.get("kind") not in EXP_KINDS:
            errs.append(f"{tag}: kind must be one of {EXP_KINDS}")
        h = x.get("hypothesis")
        conf = x.get("confirms")
        if h not in items:
            errs.append(f"{tag}: hypothesis {h!r} is not in the register (add it "
                        "under new_hypotheses)")
        elif conf:
            errs += check_confirmation(epic, tag, x, items[h])
        elif items[h]["status"] not in ("open", "inconclusive"):
            errs.append(f"{tag}: {h} is already {items[h]['status']}; test an open one, "
                        "confirm a supported one on held-out inputs (`confirms`), or say "
                        "in a new hypothesis what is left to learn")
        elif x.get("kind") == "experiment":
            o = items[h].get("oracle")
            if not o:
                errs.append(f"{tag}: {h} has no oracle yet. Estimate its ceiling from "
                            "existing data first (an `explore`, or `oracles` in the "
                            "analysis) before spending an experiment on it")
            elif o["verdict"] == "prune":
                errs.append(f"{tag}: {h}'s oracle says prune ({o['ceiling']})")
        for k in ("question", "method"):
            if not x.get(k):
                errs.append(f"{tag}: {k} is required")
        pr = x.get("prediction") or {}
        if not pr.get("supports") or not pr.get("refutes"):
            errs.append(f"{tag}: prediction needs `supports` and `refutes`: the result "
                        "that would count each way, written before it runs")
        if x.get("kind") == "experiment":
            for k in ("measure", "baseline"):
                if not x.get(k):
                    errs.append(f"{tag}: an experiment needs `{k}`")
        if not isinstance(x.get("timebox_min"), (int, float)) or x["timebox_min"] <= 0:
            errs.append(f"{tag}: timebox_min (minutes) is required")
    return errs


def all_results(epic):
    return {f"w{r['wave']}/{r['exp']}": r for p in
            (sw.state_dir(epic) / "waves").glob("*/result-*.json") for r in [read_json(p)]}


def check_confirmation(epic, tag, x, h):
    """A held-out confirmation re-tests a supported result on inputs the
    original result never used, in a fresh session."""
    errs, res = [], all_results(epic)
    if h["status"] not in ("supported", "open", "inconclusive"):
        errs.append(f"{tag}: {h['id']} is {h['status']}; there is nothing to confirm")
    refs = x["confirms"] if isinstance(x["confirms"], list) else [x["confirms"]]
    for ref in refs:
        r = res.get(ref)
        if not r:
            errs.append(f"{tag}: confirms {ref!r}, which is not a recorded result")
        elif r.get("hypothesis") != h["id"] or r.get("outcome") != "supports":
            errs.append(f"{tag}: {ref} did not support {h['id']}; only a supporting "
                        "result needs confirming")
        elif r.get("confirms"):
            errs.append(f"{tag}: {ref} is itself a confirmation")
    if not x.get("holdout"):
        errs.append(f"{tag}: a confirmation needs `holdout`: how its inputs differ from "
                    "the ones the original result used (other data, queries, machine, "
                    "commit). The same inputs again is a re-run, not a confirmation")
    return errs


def assignment(epic, w, x, worktree):
    e = epic_json(epic)
    s = scope_of(epic)
    h = load_h(epic)[x["hypothesis"]]
    prev = [str(p) for p in sorted((sw.state_dir(epic) / "waves").glob("*/analysis.json"))]
    return (sw.context_lines(epic, "the scope") +
            f"Wave **{w}**, experiment `{x['id']}` ({x['kind']}).\n\n"
            f"Research question: {s['question']}\n\n"
            f"In scope: {'; '.join(s['in_scope'])}\n\n"
            f"Out of scope: {'; '.join(s['out_of_scope'])}\n\n"
            f"Hypothesis under test, {h['id']}: {h['statement']}\n\n"
            f"Repository: `{e['workspace']}` (branch `{e['branch']}`)\n\n"
            f"Your worktree: `{worktree}`\n\n"
            f"Your experiment, as designed by the lead:\n\n```json\n"
            f"{json.dumps(x, indent=2)}\n```\n\n"
            "Earlier waves' analyses (what is already known; do not redo it):\n"
            + ("\n".join(f"- {p}" for p in prev) or "- none") + "\n")


def run_parallel(jobs, limit):
    out = {}
    with cf.ThreadPoolExecutor(max_workers=max(1, limit)) as ex:
        futs = {ex.submit(fn): label for label, fn in jobs}
        for f in cf.as_completed(futs):
            try:
                out[futs[f]] = f.result()
            except SystemExit as err:
                out[futs[f]] = f"FAILED: {err}"
            except Exception as err:  # report, do not hide
                out[futs[f]] = f"FAILED: {type(err).__name__}: {err}"
    return out


def cmd_wave(a):
    e = epic_json(a.epic)
    if e.get("phase") != "searching":
        die(f"research is {e.get('phase')}; a wave needs an approved scope and the "
            "previous wave closed with verdict continue")
    w = current_wave(a.epic)
    if w and not (wave_dir(a.epic, w) / "analysis.json").exists():
        die(f"wave {w} is not closed yet; analyse it and run `close-wave` first")
    w += 1
    s = scope_of(a.epic)
    if w > s["budget"]["max_waves"]:
        die(f"the budget of {s['budget']['max_waves']} waves is spent; ask the user")
    wv = read_json(a.file)
    items = load_h(a.epic)
    errs = validate_wave(a.epic, wv, items)
    if errs:
        die("; ".join(errs))
    for h in items.values():
        if h["since_wave"] is None:
            h["since_wave"] = w
    wd = wave_dir(a.epic, w)
    wv["launched"] = now()
    if not a.dry_run:
        wd.mkdir(parents=True, exist_ok=True)
        write_json(wd / "wave.json", wv)
        save_h(a.epic, items)
    print(f"wave {w}: {len(wv['experiments'])} experiment(s) against "
          f"{', '.join(sorted({x['hypothesis'] for x in wv['experiments']}))}")

    def job(x):
        path = e["workspace"]
        if x["kind"] == "experiment":
            name = f"{a.epic}-w{w}-{x['id']}".lower()
            res = sw.orca(["worktree", "create", "--name", name, "--parent-worktree",
                           f"path:{e['workspace']}", "--base-branch", e["branch"]],
                          a.dry_run)
            path = sw.find_key(res, "path") or (f"<worktree:{name}>" if a.dry_run else None)
            if not path:
                die("worktree create returned no path")
        role = "explorer" if x["kind"] == "explore" else "experimenter"
        brief = sw.write_brief(a.epic, f"w{w}-{x['id']}", sw.render(
            role, a.epic, x["id"], assignment(a.epic, w, x, path)))
        out = sw.start_role(role, a.epic, f"{a.epic}/w{w}/{x['id']}: {x['kind']}",
                            f"path:{path}", a.dry_run, spec_file=brief)
        out["worktree_path"] = path
        out["base"] = git("rev-parse", "HEAD", cwd=path) if not a.dry_run else "<base>"
        return out

    res = run_parallel([(x["id"], (lambda x=x: job(x))) for x in wv["experiments"]],
                       s["budget"]["max_parallel"])
    workers = {}
    for xid, out in sorted(res.items()):
        if isinstance(out, str):
            print(f"  {xid}: {out}")
            continue
        workers[xid] = {k: out.get(k) for k in ("dispatch", "worktree_path", "base")}
        print(f"  {xid}: dispatch {out.get('dispatch')} in {out['worktree_path']}")
    if not a.dry_run:
        write_json(wd / "workers.json", workers)
    if any(isinstance(v, str) for v in res.values()):
        sys.exit(1)


def cmd_result(a):
    wd = wave_dir(a.epic, a.wave)
    wv = read_json(wd / "wave.json")
    x = next((y for y in wv["experiments"] if y["id"] == a.exp), None)
    if not x:
        die(f"no experiment {a.exp} in wave {a.wave}")
    r = read_json(a.file)
    errs = []
    if r.get("status") not in ("done", "blocked"):
        errs.append("status must be done or blocked")
    if r.get("status") == "done" and r.get("outcome") not in OUTCOMES:
        errs.append(f"outcome must be one of {OUTCOMES}, judged against the prediction")
    if not r.get("summary"):
        errs.append("summary is required")
    obs = r.get("observations")
    if not isinstance(obs, list) or not obs:
        errs.append("observations must be a non-empty list of {statement, evidence}")
    else:
        for i, o in enumerate(obs):
            if not o.get("statement") or not o.get("evidence"):
                errs.append(f"observations[{i}]: statement and evidence are required "
                            "(path:line, command + output, a link with the quote)")
    if x["kind"] == "experiment" and r.get("status") == "done":
        if not isinstance(r.get("runs"), list) or not r["runs"]:
            errs.append("an experiment lists every run, failed ones too (runs: "
                        "[{command, result}])")
        if not r.get("environment"):
            errs.append("environment is required (commit, versions, machine)")
    if r.get("status") == "blocked" and not r.get("blocked_by"):
        errs.append("blocked_by is required: what stopped the method, with evidence")
    if not isinstance(r.get("surprises", []), list):
        errs.append("surprises must be a list")
    workers = read_json(wd / "workers.json", default={})
    roots = [p for p in ((workers.get(a.exp) or {}).get("worktree_path"),
                         epic_json(a.epic)["workspace"]) if p]
    for i, o in enumerate(obs or []) if isinstance(obs, list) else []:
        for ev in o.get("evidence") or []:
            errs += [f"observations[{i}]: {m}" for m in check_quote(str(ev), roots)]
    for p in r.get("artefacts") or []:
        if not Path(p).is_file():
            errs.append(f"artefact {p} does not exist (give absolute paths)")
    if errs:
        die("; ".join(errs))
    keep = wd / "artefacts" / a.exp
    for p in r.get("artefacts") or []:
        src = Path(p)
        if src.is_file():
            keep.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, keep / src.name)
    r.update(exp=a.exp, wave=a.wave, kind=x["kind"], hypothesis=x["hypothesis"],
             confirms=x.get("confirms"), recorded=now())
    write_json(wd / f"result-{a.exp}.json", r)
    print(f"wave {a.wave} {a.exp}: {r['status']}"
          + (f", {r['outcome']} {x['hypothesis']}" if r.get("outcome") else "")
          + (f"; {len(r.get('surprises') or [])} surprise(s)" if r.get("surprises") else ""))


QUOTE_RE = re.compile(
    r"(?P<path>[\w./~-]*[\w-]\.[A-Za-z0-9]+|[\w./~-]+/[\w.-]+):(?P<l1>\d+)"
    r"(?:-(?P<l2>\d+))?\s*[`\"\u201c](?P<q>[^`\"\u201d]{3,})[`\"\u201d]")
QUOTE_SLACK = 2  # lines either side; files move a little between read and record


def norm(t):
    return re.sub(r"\s+", " ", t).strip()


def check_quote(ev, roots):
    """`path:line "quote"` evidence must be true: the file exists in the
    research worktree (or the worker's own) and holds the quote at that line."""
    errs = []
    for m in QUOTE_RE.finditer(ev):
        rel = os.path.expanduser(m["path"])
        cands = [Path(rel)] if os.path.isabs(rel) else [Path(r) / rel for r in roots]
        f = next((c for c in cands if c.is_file()), None)
        if not f:
            errs.append(f"cited file {m['path']} does not exist")
            continue
        lines = f.read_text(errors="replace").splitlines()
        l1 = int(m["l1"])
        l2 = int(m["l2"] or l1)
        if l1 < 1 or l1 > len(lines):
            errs.append(f"{m['path']}:{l1} is past the end of the file ({len(lines)} lines)")
            continue
        lo, hi = max(0, l1 - 1 - QUOTE_SLACK), min(len(lines), l2 + QUOTE_SLACK)
        if norm(m["q"]) not in norm(" ".join(lines[lo:hi])):
            errs.append(f"{m['path']}:{m['l1']} does not contain the quoted text "
                        f"\"{m['q'][:60]}\"; quote the file exactly")
    return errs


def wave_state(epic, w):
    wd = wave_dir(epic, w)
    wv = read_json(wd / "wave.json")
    ids = [x["id"] for x in wv["experiments"]]
    res = {i: read_json(wd / f"result-{i}.json") for i in ids
           if (wd / f"result-{i}.json").exists()}
    return wd, wv, ids, res


def cmd_wave_status(a):
    w = a.wave or current_wave(a.epic)
    if not w:
        print("no wave yet")
        return
    wd, wv, ids, res = wave_state(a.epic, w)
    for i in ids:
        r = res.get(i)
        print(f"  {i:<18} " + ("waiting" if not r else
                               f"{r['status']}{' / ' + r['outcome'] if r.get('outcome') else ''}"
                               f": {r['summary'][:100]}"))
    print(f"wave {w}: {len(res)}/{len(ids)} reported"
          + ("; closed" if (wd / "analysis.json").exists() else ""))


def cmd_attention(a):
    w = current_wave(a.epic)
    if not w:
        print("no wave yet")
        return
    wd, wv, ids, res = wave_state(a.epic, w)
    workers = read_json(wd / "workers.json", default={})
    hits = []
    if not (wd / "analysis.json").exists():
        took = sw.minutes_since(wv.get("launched"))
        for x in wv["experiments"]:
            r = res.get(x["id"])
            if not r and took is not None and took > x["timebox_min"]:
                hits.append(f"{x['id']}: no result after {took:.0f} min "
                            f"(timebox {x['timebox_min']})")
            elif r and r["status"] == "blocked":
                hits.append(f"{x['id']}: blocked: {r.get('blocked_by', '')[:120]}")
            elif r and r.get("outcome") == "inconclusive":
                hits.append(f"{x['id']}: inconclusive: {r['summary'][:120]}")
        missing = [x["id"] for x in wv["experiments"] if x["id"] not in workers]
        if missing:
            hits.append(f"no worker running for {', '.join(missing)} (launch failed?)")
    moved = {}
    for h in load_h(a.epic).values():
        for st in h["history"]:
            if st.get("from") != st.get("to"):
                moved[st["wave"]] = moved.get(st["wave"], 0) + 1
    closed = [i for i in range(1, w + 1) if (wave_dir(a.epic, i) / "analysis.json").exists()]
    if len(closed) >= 2 and not any(moved.get(i) for i in closed[-2:]):
        hits.append(f"the search has stopped moving: waves {closed[-2]}-{closed[-1]} "
                    "changed no hypothesis")
    steered = sw.load_jsonl(wd / "steers.jsonl")
    if hits and steered:
        hits.append(f"you already stepped in {len(steered)} time(s) this wave")
    print("\n".join(f"- {h}" for h in hits) if hits else "nothing needs you to step in")


def cmd_steer(a):
    w = current_wave(a.epic)
    if not w:
        die("no wave yet")
    wd, wv, ids, res = wave_state(a.epic, w)
    if (wd / "analysis.json").exists():
        die(f"wave {w} is closed; design the fix into the next wave")
    if a.exp not in ids:
        die(f"no experiment {a.exp} in wave {w}")
    wk = read_json(wd / "workers.json", default={}).get(a.exp) or {}
    if not wk.get("dispatch"):
        die(f"no worker recorded for {a.exp}")
    r = res.get(a.exp)
    if r and r["status"] == "done":
        die(f"{a.exp} is done ({r.get('outcome')}); a result is not re-run to get "
            "another answer. Design a follow-up in the next wave")
    text = Path(a.file).read_text().strip()
    if not text:
        die("the direction file is empty")
    lines = ["## Direction from the lead", "",
             "The lead looked at why this experiment is stuck and decided how you "
             "should go on. Follow it. It changes how you carry out the experiment "
             "as designed (setup, where to look, how to get past the blocker), never "
             "its question, method, measure or prediction. If following it would "
             "change those, stop and report blocked instead.", "", text, "",
             f"Then record your result with `result --epic {a.epic} --wave {w} --exp "
             f"{a.exp}`" + (" (it replaces the blocked one)" if r else "")
             + " and report done."]
    n = sw.send_steer(a.epic, wd, f"w{w}-{a.exp}", wk["dispatch"],
                      f"w{w} {a.exp}: lead direction", text, lines,
                      {"wave": w, "exp": a.exp, "status_before": r["status"] if r else "running"},
                      a.dry_run, reply_to=a.reply_to)
    print(f"sent direction {n} to {a.exp} (dispatch {wk['dispatch']})")


def save_experiment_code(epic, w, xid, wk):
    """Keep what an experimenter built (as a patch) before its worktree goes."""
    path, base = wk.get("worktree_path"), wk.get("base")
    if not path or not Path(path).exists() or not base:
        return
    git("add", "-A", cwd=path)
    patch = git("diff", "--binary", base, cwd=path)
    if patch:
        d = wave_dir(epic, w) / "artefacts" / xid
        d.mkdir(parents=True, exist_ok=True)
        (d / "experiment.patch").write_text(patch + "\n")
        print(f"  {xid}: code kept as {d / 'experiment.patch'} (apply on {base[:10]})")


def release_wave(epic, w, dry, force=False):
    for l in sw.launches_for(epic, f"{epic}/w{w}/"):
        sw.release(l, dry)
    workers = read_json(wave_dir(epic, w) / "workers.json", default={})
    left = []
    for xid, wk in workers.items():
        path = wk.get("worktree_path")
        if not path or path == epic_json(epic)["workspace"] or wk.get("removed"):
            continue
        if not dry:
            save_experiment_code(epic, w, xid, wk)
        branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=path) if Path(path).exists() else ""
        res = sw.orca(["worktree", "rm", "--worktree", f"path:{path}", "--run-hooks",
                       "--force"], dry, allow_fail=True)
        if dry or res.get("ok"):
            if branch and not dry:
                git("branch", "-D", branch, cwd=epic_json(epic)["workspace"])
            wk["removed"] = now()
            print(f"  {xid}: worktree removed")
        else:
            left.append(f"{xid} ({path})")
    if not dry:
        write_json(wave_dir(epic, w) / "workers.json", workers)
    return left


def cmd_close_wave(a):
    e = epic_json(a.epic)
    w = current_wave(a.epic)
    if not w:
        die("no wave yet")
    wd, wv, ids, res = wave_state(a.epic, w)
    if (wd / "analysis.json").exists():
        die(f"wave {w} is already closed")
    missing = [i for i in ids if i not in res]
    if missing and not a.accept_missing:
        die(f"wave {w}: still waiting for {', '.join(missing)}. Wait, or pass "
            "--accept-missing once you decided to go on without them")
    an = read_json(a.file)
    items = load_h(a.epic)
    s = scope_of(a.epic)
    errs = []
    known = set(all_results(a.epic))
    if an.get("verdict") not in VERDICTS:
        errs.append(f"verdict must be one of {VERDICTS}")
    if not an.get("summary"):
        errs.append("summary is required")
    for i, u in enumerate(an.get("updates") or []):
        if u.get("id") not in items:
            errs.append(f"updates[{i}]: unknown hypothesis {u.get('id')}")
        if u.get("status") not in H_STATUS:
            errs.append(f"updates[{i}]: status must be one of {H_STATUS}")
        if u.get("confidence") not in ("low", "medium", "high"):
            errs.append(f"updates[{i}]: confidence must be low, medium or high")
        by = u.get("by") or []
        if u.get("status") in ("supported", "refuted") and not by:
            errs.append(f"updates[{i}]: {u.get('status')} needs `by`: the results it rests on")
        for b in by:
            if b not in known:
                errs.append(f"updates[{i}]: `{b}` is not a recorded result "
                            "(use w<wave>/<experiment id>)")
    add_hypotheses(a.epic, items, an.get("new_hypotheses"), w + 1, errs)
    for i, o in enumerate(an.get("oracles") or []):
        if o.get("id") not in items:
            errs.append(f"oracles[{i}]: unknown hypothesis {o.get('id')}")
        else:
            check_oracle(o, o["id"], errs)
    allres = all_results(a.epic)

    def confirmations(hid):
        return [r for r in allres.values() if r.get("confirms") and r["hypothesis"] == hid]
    for i, u in enumerate(an.get("updates") or []):
        if u.get("id") not in items:
            continue
        confs = confirmations(u["id"])
        failed = [f"w{r['wave']}/{r['exp']}" for r in confs if r.get("outcome") != "supports"]
        if u.get("status") == "supported" and failed:
            errs.append(f"updates[{i}]: {u['id']} failed held-out confirmation "
                        f"({', '.join(failed)}); it cannot be supported. Mark it "
                        "inconclusive or refuted")
        if u.get("status") == "supported" and u.get("confidence") == "high" and not any(
                r.get("outcome") == "supports" and f"w{r['wave']}/{r['exp']}" in (u.get("by") or [])
                for r in confs):
            errs.append(f"updates[{i}]: high confidence needs a passing held-out "
                        f"confirmation of {u['id']} in `by`")
    tested = {x["hypothesis"] for x in wv["experiments"]}
    told = {u.get("id") for u in an.get("updates") or []}
    if tested - told:
        errs.append(f"say what this wave did to {', '.join(sorted(tested - told))} "
                    "(an update per tested hypothesis, even if it stays open)")
    v = an.get("verdict")
    if v == "answered":
        ans = an.get("answer") or {}
        if not ans.get("statement"):
            errs.append("answered needs answer.statement")
        crit = ans.get("criteria") or []
        if len(crit) != len(s["success_criteria"]) or not all(
                c.get("met") and c.get("evidence") for c in crit):
            errs.append(f"answered needs answer.criteria: one {{met: true, evidence: "
                        f"[w<n>/<exp>]}} per success criterion "
                        f"({len(s['success_criteria'])}), in order")
        for j, c in enumerate(crit):
            ev = [allres.get(ref) for ref in c.get("evidence") or []]
            if any(r is None for r in ev):
                errs.append(f"answer.criteria[{j}]: evidence must be recorded results")
            elif not any(r.get("confirms") and r.get("outcome") == "supports" for r in ev):
                errs.append(f"answer.criteria[{j}]: needs a passing held-out "
                            "confirmation among its evidence. Run a `confirms` "
                            "experiment on new inputs first")
    if v == "continue" and not an.get("next_directions"):
        errs.append("continue needs next_directions: the most promising directions "
                    "and why (value, uncertainty, cost)")
    if v in ("dead_end", "scope_change") and not an.get("for_user"):
        errs.append(f"{v} needs for_user: what to tell the user and the options")
    if errs:
        die("; ".join(errs))
    if a.dry_run:
        print(f"wave {w} analysis is valid ({an['verdict']}); dry run, nothing recorded")
        release_wave(a.epic, w, True)
        return
    for o in an.get("oracles") or []:
        h = items[o["id"]]
        h["oracle"] = {k: o[k] for k in ("ceiling", "basis", "verdict")}
        if o["verdict"] == "prune" and h["status"] in ("open", "inconclusive"):
            h["history"].append({"wave": w, "from": h["status"], "to": "dropped",
                                 "confidence": "-", "by": [],
                                 "why": f"oracle: ceiling {o['ceiling']} ({o['basis']})"})
            h["status"] = "dropped"
    for u in an.get("updates") or []:
        h = items[u["id"]]
        h["history"].append({"wave": w, "from": h["status"], "to": u["status"],
                             "confidence": u["confidence"], "by": u.get("by") or [],
                             "why": u.get("why")})
        h.update(status=u["status"], confidence=u["confidence"])
    an.update(wave=w, closed=now(), missing=missing)
    write_json(wd / "analysis.json", an)
    save_h(a.epic, items)
    left = release_wave(a.epic, w, a.dry_run)
    confirmed = {r["hypothesis"] for r in all_results(a.epic).values()
                 if r.get("confirms") and r.get("outcome") == "supports"}
    still_open = [h for h in items.values() if h["status"] in ("open", "inconclusive")
                  or (h["status"] == "supported" and h["id"] not in confirmed)]
    if v == "continue" and w >= s["budget"]["max_waves"]:
        phase, nxt = "budget_spent", (f"the {w}-wave budget is spent: show the user "
                                     "where things stand and ask: stop and write the "
                                     "report, or allow more waves")
    elif v == "continue" and not still_open:
        phase, nxt = "needs_user", ("no hypothesis is left open: add one in the next "
                                    "wave, or tell the user the search is exhausted")
    elif v == "continue":
        phase, nxt = "searching", "design the next wave from next_directions; `wave`"
    elif v == "answered":
        phase, nxt = "answered", ("ask the user to stop here; then `report-new`, write "
                                  "the report, and `accept`")
    else:
        phase, nxt = "needs_user", f"{v}: take for_user to the user, with options"
    update_epic(a.epic, phase=phase)
    print(f"wave {w} closed: {v}. hypotheses: " + ", ".join(
        f"{h['id']}={h['status']}" for h in items.values()))
    if left:
        print("could not remove: " + "; ".join(left) + ". Tell the user.")
    print(f"next: {nxt}")


def cmd_hypotheses(a):
    items = load_h(a.epic)
    for h in items.values():
        print(f"{h['id']:<5} {h['status']:<12} {h.get('confidence') or '-':<7} "
              f"{h['statement']}")
        if h.get("oracle"):
            o = h["oracle"]
            print(f"      oracle: {o['verdict']}, ceiling {o['ceiling']} ({o['basis']})")
        for st in h["history"]:
            print(f"      wave {st['wave']}: {st['from']} -> {st['to']} "
                  f"({st['confidence']}) by {', '.join(st['by']) or '-'}")
    if not items:
        print("no hypotheses yet")


def cmd_resume(a):
    """After the user answered a dead_end / scope_change / budget question."""
    e = epic_json(a.epic)
    if e.get("phase") not in ("needs_user", "budget_spent", "answered"):
        die(f"research is {e.get('phase')}; nothing to resume")
    if a.more_waves:
        s = scope_of(a.epic)
        s["budget"]["max_waves"] += a.more_waves
        write_json(sw.state_dir(a.epic) / "scope.json", s)
    update_epic(a.epic, phase="searching")
    print("searching again; design the next wave")


# ---------------------------------------------------------------- report

def cmd_report_new(a):
    e = epic_json(a.epic)
    if e.get("phase") not in ("answered", "budget_spent", "needs_user"):
        die(f"research is {e.get('phase')}; write the report once the user agreed "
            "to stop")
    if e.get("report"):
        die(f"this research already has {e['report']}")
    ws = Path(e["workspace"])
    rel = next((r for r in RESEARCH_DIRS if (ws / r).is_dir()), "docs/research")
    d = ws / rel
    d.mkdir(parents=True, exist_ok=True)
    nums = [int(m.group(1)) for p in d.iterdir() if (m := re.match(r"(\d{3,4})-", p.name))]
    num = (max(nums) + 1) if nums else 1
    title = e.get("title") or a.epic
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    path = d / f"{num:04d}-{slug}.md"
    s = scope_of(a.epic)
    tmpl = (SKILL_DIR / "references" / "report-template.md").read_text()
    path.write_text(tmpl.replace("{{NUMBER}}", f"{num:04d}").replace("{{TITLE}}", title)
                    .replace("{{DATE}}", now()[:10]).replace("{{EPIC}}", a.epic)
                    .replace("{{QUESTION}}", s["question"]))
    update_epic(a.epic, report=str(path.relative_to(ws)), phase="reporting")
    print(path)
    print(f"evidence to cite: {sw.state_dir(a.epic) / 'waves'}")


D3_FILE = SKILL_DIR / "assets" / "d3.v7.9.0.min.js"
DATA_SLOT = '<script id="research-data" type="application/json"></script>'
D3_SLOT = '<script id="d3"></script>'
SRC_RE = re.compile(r"^(w\d+/[A-Za-z0-9._-]+)(?::([A-Za-z0-9_.-]+))?$")


def data_at(rec, path):
    cur = rec
    for k in (path or "data").split("."):
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        elif isinstance(cur, list) and k.isdigit() and int(k) < len(cur):
            cur = cur[int(k)]
        else:
            return None
    return cur


def data_keys(rec, path="data", depth=0):
    """Leaf paths of a result's data, with their shape, for the reporter."""
    v = data_at(rec, path)
    if isinstance(v, dict) and depth < 4:
        return [x for k in v for x in data_keys(rec, f"{path}.{k}", depth + 1)]
    shape = (f"list of {len(v)}" if isinstance(v, list) else type(v).__name__)
    return [f"{path} ({shape})"]


def report_html_path(e):
    return Path(e["workspace"]) / Path(e["report"]).with_suffix(".html")


def cmd_report_figures(a):
    e = epic_json(a.epic)
    if e.get("phase") != "reporting" or not e.get("report"):
        die("the reporter follows `report-new`: draft the written report first")
    res = all_results(a.epic)
    if not any((r.get("data") or {}) for r in res.values()):
        die("no recorded result has `data`; there is nothing to draw. The written "
            "report stands alone")
    rd = sw.state_dir(a.epic) / "report"
    rd.mkdir(parents=True, exist_ok=True)
    avail = []
    for ref, r in sorted(res.items()):
        keys = data_keys(r) if r.get("data") else []
        avail.append(f"- `{ref}` ({r.get('kind')}, {r.get('status')}"
                     f"{', ' + r['outcome'] if r.get('outcome') else ''}, "
                     f"hypothesis {r.get('hypothesis')}): {r.get('summary', '')}"
                     + ("".join(f"\n  - `{ref}:{k}`" for k in keys) if keys else
                        "\n  - no data"))
    assignment = (
        f"Written report (the source of every claim): `{Path(e['workspace']) / e['report']}`\n\n"
        f"Hypothesis register: `{sw.state_dir(a.epic) / 'hypotheses.json'}`\n\n"
        f"Results, one file each: `{sw.state_dir(a.epic) / 'waves'}/<wave>/result-<exp>.json`\n\n"
        f"Write the page source to `{rd / 'figures-src.html'}` and the figure manifest to "
        f"`{rd / 'figures.json'}`. The finished page is built to "
        f"`{report_html_path(e)}`.\n\n"
        "Data you can draw (source refs, `<result>:<path>`):\n" + "\n".join(avail) + "\n")
    brief = sw.write_brief(a.epic, "reporter", sw.render("reporter", a.epic, "report",
                                                          sw.context_lines(a.epic, "the report") + assignment))
    out = sw.start_role("reporter", a.epic, f"{a.epic}/report: figures",
                        f"path:{e['workspace']}", a.dry_run, spec_file=brief)
    if not a.dry_run:
        update_epic(a.epic, reporter=out.get("dispatch"))
    print(json.dumps({k: out.get(k) for k in ("command", "dispatch", "mode")}, indent=2))


def cmd_figures(a):
    e = epic_json(a.epic)
    if e.get("phase") != "reporting" or not e.get("report"):
        die("figures follow `report-new`")
    man = read_json(a.file)
    figs = man.get("figures") if isinstance(man, dict) else None
    html = Path(a.html).read_text()
    res = all_results(a.epic)
    errs, used, seen = [], {}, set()
    if not isinstance(figs, list) or not figs:
        errs.append("figures must be a non-empty list")
        figs = []
    for i, f in enumerate(figs):
        fid = f.get("id") or ""
        tag = f"figure {fid or '#' + str(i)}"
        if not re.fullmatch(r"fig-[a-z0-9-]+", fid):
            errs.append(f"{tag}: id must look like fig-<name> (lowercase)")
        elif fid in seen:
            errs.append(f"{tag}: duplicate id")
        seen.add(fid)
        for k in ("title", "takeaway", "chart", "caption"):
            if not f.get(k):
                errs.append(f"{tag}: {k} is required")
        if f.get("hypothesis") and f["hypothesis"] not in load_h(a.epic):
            errs.append(f"{tag}: no hypothesis {f['hypothesis']}")
        if not f.get("sources"):
            errs.append(f"{tag}: sources are required: the recorded results it draws")
        for src in f.get("sources") or []:
            m = SRC_RE.match(str(src))
            r = res.get(m.group(1)) if m else None
            if not m:
                errs.append(f"{tag}: source {src!r} must look like w2/exp or w2/exp:data.key")
            elif r is None:
                errs.append(f"{tag}: {m.group(1)} is not a recorded result")
            elif data_at(r, m.group(2)) in (None, {}, []):
                errs.append(f"{tag}: {src} has no data")
            else:
                used[m.group(1)] = r
        if fid and f'id="{fid}"' not in html:
            errs.append(f'{tag}: the page has no element with id="{fid}"')
    for slot in (DATA_SLOT, D3_SLOT):
        if html.count(slot) != 1:
            errs.append(f"the page must contain {slot} exactly once")
    if re.search(r"<script[^>]*\ssrc=", html, re.I) or \
            re.search(r"<link[^>]+stylesheet[^>]*https?:|@import\s+url\(\s*['\"]?https?:", html, re.I):
        errs.append("the page must be self-contained: no external scripts or "
                    "stylesheets (D3 and the data are filled in by `figures`)")
    if errs:
        die("; ".join(errs))
    bundle = {"research": a.epic, "report": e["report"], "built": now(),
              "figures": figs,
              "results": {ref: {k: r.get(k) for k in ("kind", "status", "outcome",
                                                      "hypothesis", "summary", "data",
                                                      "environment", "runs")}
                          for ref, r in sorted(used.items())}}
    data_js = json.dumps(bundle, indent=1).replace("</", "<\\/")
    page = html.replace(DATA_SLOT, f'<script id="research-data" type="application/json">'
                                   f"{data_js}</script>")
    page = page.replace(D3_SLOT, f'<script id="d3">{D3_FILE.read_text()}</script>')
    out = report_html_path(e)
    rd = sw.state_dir(a.epic) / "report"
    rd.mkdir(parents=True, exist_ok=True)
    write_json(rd / "figures.json", man)
    if Path(a.html).resolve() != (rd / "figures-src.html").resolve():
        (rd / "figures-src.html").write_text(html)
    out.write_text(page)
    update_epic(a.epic, figures=str(out.relative_to(e["workspace"])))
    print(f"{len(figs)} figure(s) from {len(used)} result(s) -> {out}")


def report_status(text):
    m = re.search(r"^\s*-?\s*\**Status\**:?\**\s*:?\s*([A-Za-z]+)", text, re.M | re.I)
    return m.group(1).capitalize() if m else None


def cmd_accept(a):
    e = epic_json(a.epic)
    if e.get("phase") != "reporting" or not e.get("report"):
        die("accept follows `report-new`")
    ws = e["workspace"]
    rel = e["report"]
    path = Path(ws) / rel
    text = path.read_text()
    if report_status(text) != "Accepted":
        die(f"set the report's Status to Accepted first ({path})")
    if git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws) != e["branch"]:
        die(f"workspace is not on the research branch {e['branch']}")
    paths = [rel] + ([e["figures"]] if e.get("figures") else [])
    if e.get("reporter") and not e.get("figures"):
        print("note: the reporter was launched but built no figures; committing the "
              "written report alone")
    sha = git("log", "-1", "--format=%H", "--", rel, cwd=ws)
    if git("status", "--porcelain", "--", *paths, cwd=ws):
        git("add", "--", *paths, cwd=ws)
        m = re.match(r"#\s*(\d+)\.?\s*(.+)", text.strip().splitlines()[0])
        title = f"{m.group(1)} {m.group(2).strip()}" if m else path.stem
        out, err = git("commit", "-m", f"docs(research): {title}", "--only", "--", *paths,
                       cwd=ws, check=True)
        if out is None:
            die(f"committing {rel} failed: {err}", code=1)
        sha = git("rev-parse", "HEAD", cwd=ws)
    update_epic(a.epic, phase="accepted", accepted=now(), report_commit=sha)
    print(f"accepted {', '.join(paths)}; committed as {sha[:10]} on {e['branch']}")


def cmd_handoff(a):
    e = epic_json(a.epic)
    if e.get("phase") != "accepted":
        die("handoff follows `accept`")
    update_epic(a.epic, handed_off=now())
    ps = SKILL_DIR.parent / "plan-swarm" / "scripts" / "planswarm.py"
    dl = e.get("delivery") or {}
    print(f"research report {e['report']} is committed on {e['branch']} "
          f"(delivers to {dl.get('target', '?')} by {dl.get('method', '?')}).\n"
          f"plan-swarm starts an ADR from it, on the same branch and worktree:\n"
          f"  /plan-swarm {a.epic}\n"
          f"which runs `python3 {ps} init --epic {a.epic} --from-research-swarm {a.epic}`.")


def cmd_deliver(a):
    """Land the report alone, through imple-swarm's deliver (pr | merge | branch)."""
    e = epic_json(a.epic)
    if e.get("phase") != "accepted":
        die("deliver follows `accept`")
    d = sw.state_dir(a.epic)
    if not (d / "plan.json").exists():
        write_json(d / "plan.json", {"epic": a.epic, "phases": []})  # nothing to build
    (d / "report.md").write_text((Path(e["workspace"]) / e["report"]).read_text())
    sw.cmd_deliver(a)


def cmd_cleanup(a):
    for w in range(1, current_wave(a.epic) + 1):
        left = release_wave(a.epic, w, a.dry_run)
        if left:
            print(f"wave {w}: could not remove {'; '.join(left)}")
    for l in sw.launches_for(a.epic, f"{a.epic}/"):
        sw.release(l, a.dry_run)
    e = epic_json(a.epic)
    print(f"all research-swarm sessions released. The research worktree "
          f"{e['workspace']} (branch {e['branch']}) is kept"
          + (": plan-swarm builds on it." if e.get("handed_off") else
             "; remove it with `orca worktree rm` only once its report is delivered "
             "or the user drops it."))


def cmd_status(a):
    e = epic_json(a.epic)
    s = read_json(sw.state_dir(a.epic) / "scope.json", default={})
    print(f"research {a.epic}: phase {e.get('phase')} · branch {e.get('branch')} · "
          f"report {e.get('report') or '-'}")
    if s:
        print(f"question: {s['question']}")
        print(f"budget: {current_wave(a.epic)}/{s['budget']['max_waves']} waves")
    for w in range(1, current_wave(a.epic) + 1):
        wd, wv, ids, res = wave_state(a.epic, w)
        an = read_json(wd / "analysis.json") if (wd / "analysis.json").exists() else None
        print(f"  wave {w}: {len(res)}/{len(ids)} reported"
              + (f", {an['verdict']}: {an['summary'][:90]}" if an else " (open)"))
    cmd_hypotheses(a)


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(prog="researchswarm.py", description=__doc__,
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
    c.add_argument("--request", required=True, help="the question, in your words, or @file")
    c.add_argument("--worktree", default="current")
    c = cmd("delivery-scan", sw.cmd_delivery_scan, epic=False)
    c.add_argument("--json", action="store_true")
    c.add_argument("--no-fetch", action="store_true")
    c = cmd("init", sw.cmd_init, dry=True)
    c.add_argument("--title")
    sw.add_delivery_args(c)
    cmd("scope", cmd_scope).add_argument("--file", required=True)
    cmd("scope-approve", cmd_scope_approve)
    cmd("wave", cmd_wave, dry=True).add_argument("--file", required=True)
    c = cmd("result", cmd_result)
    c.add_argument("--wave", type=int, required=True)
    c.add_argument("--exp", required=True)
    c.add_argument("--file", required=True)
    cmd("wave-status", cmd_wave_status).add_argument("--wave", type=int)
    cmd("attention", cmd_attention)
    c = cmd("steer", cmd_steer, dry=True)
    c.add_argument("--exp", required=True)
    c.add_argument("--file", required=True, help="the direction, as markdown")
    c.add_argument("--reply-to", help="message id of the worker's `ask` this answers")
    c = cmd("close-wave", cmd_close_wave, dry=True)
    c.add_argument("--file", required=True)
    c.add_argument("--accept-missing", action="store_true")
    cmd("hypotheses", cmd_hypotheses)
    cmd("resume", cmd_resume).add_argument(
        "--more-waves", type=int, default=0, help="the user allowed this many more waves")
    cmd("report-new", cmd_report_new)
    cmd("report-figures", cmd_report_figures, dry=True)
    c = cmd("figures", cmd_figures)
    c.add_argument("--file", required=True, help="figure manifest (figures.json)")
    c.add_argument("--html", required=True, help="the page source with the two slots")
    cmd("accept", cmd_accept)
    cmd("handoff", cmd_handoff)
    c = cmd("deliver", cmd_deliver, dry=True)
    c.add_argument("--push", action="store_true")
    c.add_argument("--again", action="store_true")
    c.add_argument("--accept-unmerged", action="store_true")
    cmd("cleanup", cmd_cleanup, dry=True)
    cmd("status", cmd_status)
    a = p.parse_args()
    if a.cmd == "init":
        a.plan = None
    a.fn(a)


if __name__ == "__main__":
    main()
