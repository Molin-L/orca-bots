#!/usr/bin/env python3
"""imple-swarm: role config, Orca task graph, role launcher, review loop.

Stdlib only (Python 3.9+). The coordinator (the session running the skill)
drives this; roles call `gap` and `review`. Subcommands:

  config init|show|argv ROLE    per-role harness config
  start --request TEXT          open a coordinator session in Orca
  doctor                        check orca, harness CLIs, Orca skills
  init --epic SLUG              state dir + Orca Run for the epic
  plan-check --epic SLUG        validate plan.json, print parallel groups
  gate --epic SLUG              Orca approval checkpoint + decision gate
  approve --epic SLUG           resolve the gate, build the task graph from the plan
  ready --epic SLUG             features whose implement task is ready
  launch ROLE --epic SLUG ...   start planner | implementor | reviewer
  rework --epic --feature       send the last review's findings to the implementor
  review --epic --feature       record one review round (reviewer calls this)
  gap --epic --feature ...      record a plan-vs-environment gap
  feature-status ...            set blocked / abandoned / accepted by hand
  merge --epic --phase P        merge passed features, unblock the next phase,
                                then clean up the merged features
  cleanup --epic [--feature F]  release sessions, remove worktrees + dev envs
  status --epic SLUG            one line per feature
  report --epic SLUG            write report.md
"""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
ROLE_DIR = SKILL_DIR / "references" / "roles"
ROLES = ("planner", "implementor", "reviewer")          # launched by swarm.py
CONFIG_ROLES = ("coordinator",) + ROLES                 # coordinator: `start`
HARNESSES = {"claude": "claude", "codex": "codex", "agy": "agy", "pi": "pi"}
ORCA_AGENT = {"claude": "claude", "codex": "codex", "agy": "antigravity",
              "pi": "pi"}
SURFACES = ("chat", "terminal")
# Where each harness reads global Agent Skills (orca skills install links here).
SKILL_HOMES = {
    "claude": Path.home() / ".claude" / "skills",
    "codex": Path.home() / ".agents" / "skills",
    "agy": Path.home() / ".gemini" / "config" / "skills",
    "pi": Path.home() / ".agents" / "skills",
}
REQUIRED_ORCA_SKILLS = ("orchestration", "orca-cli")
VERDICTS = ("pass", "changes_requested", "fail")
ACTIVE = ("implementing", "reviewing", "rework")

CONFIG_DIR = Path(os.environ.get(
    "MOLIN_ORCA_PLUGINS_CONFIG_DIR",
    Path.home() / ".config" / "molin-orca-plugins"))
CONFIG_FILE = CONFIG_DIR / "imple-swarm.json"
PLAN_SWARM_STATE = Path(os.environ.get(
    "PLAN_SWARM_STATE_DIR",
    Path.home() / ".local" / "state" / "molin-orca-plugins" / "plan-swarm"))
PROFILE = "imple-swarm"                 # use_profile() switches these for plan-swarm
SCRIPT = Path(__file__).resolve()       # the CLI that {{SWARM}} in briefs points at
STATE_ROOT = Path(os.environ.get(
    "IMPLE_SWARM_STATE_DIR",
    Path.home() / ".local" / "state" / "molin-orca-plugins" / "imple-swarm"))

DEFAULT_CONFIG = {
    "_doc": "imple-swarm role config. harness: claude | codex | agy | pi. "
            "model: provider model id (pi: provider/id) or null for the harness default. "
            "effort: low|medium|high|xhigh|max or null. mode: yolo | default | "
            "a harness-native mode (claude --permission-mode, agy --mode, "
            "codex --ask-for-approval). surface: chat (Orca launches the agent and "
            "picks permissions) | terminal (swarm launches the CLI; mode applies). "
            "start_args: extra CLI flags for the harness, as a list, or as "
            "{harness: [flags]} so defaults can hold flags for each harness; "
            "terminal surface only (Orca's chat launch takes no CLI flags). "
            "coordinator is used by `swarm.py start`.",
    "defaults": {"harness": "claude", "model": "opus", "effort": "high",
                 "surface": "chat", "mode": "yolo", "start_args": []},
    "roles": {
        "coordinator": {"harness": "claude", "model": "opus", "effort": "high"},
        "planner": {"harness": "claude", "model": "opus", "effort": "high"},
        "implementor": {"harness": "claude", "model": "opus", "effort": "medium"},
        "reviewer": {"harness": "agy", "model": "gemini-4-neon", "effort": "high"},
    },
    "limits": {"max_review_rounds": 3, "max_parallel_features": 4,
               "auto_trust_swarm_folders": True},
}


def die(msg, code=2):
    print(f"swarm: {msg}", file=sys.stderr)
    sys.exit(code)


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def read_json(path, default=None):
    path = Path(path)
    if not path.exists():
        if default is not None:
            return default
        die(f"missing {path}")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as e:
        die(f"{path} is not valid JSON: {e}")


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def git(*args, cwd=None, check=False):
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except (FileNotFoundError, NotADirectoryError) as e:
        return (None, str(e)) if check else ""
    if check and r.returncode != 0:
        return None, (r.stdout + r.stderr).strip()
    if check:
        return r.stdout.strip(), ""
    return r.stdout.strip() if r.returncode == 0 else ""


# ---------------------------------------------------------------- config

def load_config():
    cfg = read_json(CONFIG_FILE) if CONFIG_FILE.exists() else json.loads(
        json.dumps(DEFAULT_CONFIG))
    cfg.setdefault("defaults", {})
    cfg.setdefault("roles", {})
    limits = dict(DEFAULT_CONFIG["limits"])
    limits.update(cfg.get("limits") or {})
    cfg["limits"] = limits
    return cfg


def role_settings(cfg, role):
    if role not in CONFIG_ROLES:
        die(f"unknown role {role!r}; roles: {', '.join(CONFIG_ROLES)}")
    def layer(d):  # `extra_args` is the old name for `start_args`
        d = {k: v for k, v in (d or {}).items() if v is not None}
        if "extra_args" in d:
            d.setdefault("start_args", d["extra_args"])
            del d["extra_args"]
        return d
    merged = layer(DEFAULT_CONFIG["defaults"])
    merged.update(layer(cfg["defaults"]))
    merged.update(layer(cfg["roles"].get(role)))
    if merged.get("surface", "chat") not in SURFACES:
        die(f"role {role}: surface {merged['surface']!r} not one of {SURFACES}")
    if merged["harness"] not in HARNESSES:
        die(f"role {role}: harness {merged['harness']!r} not one of "
            f"{', '.join(HARNESSES)}")
    return merged


def harness_argv(s, prompt=None):
    h, model, effort, mode = s["harness"], s.get("model"), s.get("effort"), s.get("mode")
    argv = [HARNESSES[h]]
    if model:
        argv += ["--model", model]
    if effort:
        argv += {"codex": ["-c", f"model_reasoning_effort={effort}"],
                 "pi": ["--thinking", effort]}.get(h, ["--effort", effort])
    if h == "pi":
        # pi has no permission prompts; yolo only pre-trusts project files.
        if mode == "yolo":
            argv.append("--approve")
        elif mode and mode != "default":
            die(f"pi has no permission modes; use yolo or default, not {mode!r}")
    elif mode == "yolo":
        argv.append({"claude": "--dangerously-skip-permissions",
                     "codex": "--dangerously-bypass-approvals-and-sandbox",
                     "agy": "--dangerously-skip-permissions"}[h])
    elif mode and mode != "default":
        argv += [{"claude": "--permission-mode", "codex": "--ask-for-approval",
                  "agy": "--mode"}[h], mode]
    argv += start_args(s)
    if prompt:  # initial interactive prompt
        argv += (["--prompt-interactive", prompt] if h == "agy" else [prompt])
    return argv


def start_args(s):
    """Per-role CLI flags: a list, or {harness: list}."""
    v = s.get("start_args") or []
    if isinstance(v, dict):
        v = v.get(s["harness"]) or []
    if not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
        die(f"start_args must be a list of strings or {{harness: [strings]}}, got {v!r}")
    return [os.path.expanduser(x) if x.startswith("~") else x for x in v]


def chat_args(s):
    """Orca's own launch flags for a chat-surface role. Orca picks the
    permission mode for chats; `mode` applies to terminal roles only."""
    args = ["--agent", ORCA_AGENT[s["harness"]]]
    if s.get("model"):
        args += ["--model", s["model"]]
        if s.get("effort"):
            args += ["--effort", s["effort"]]
    return args


def launch_desc(s):
    if s.get("surface", "chat") == "chat":
        ignored = start_args(s)
        return "orca chat: " + shlex.join(chat_args(s)) + (
            f"  (start_args ignored on chat: {shlex.join(ignored)})" if ignored else "")
    return "terminal: " + shlex.join(harness_argv(s))


def cmd_config(a):
    if a.action == "init":
        if CONFIG_FILE.exists() and not a.force:
            print(f"exists: {CONFIG_FILE} (use --force to overwrite)")
            return
        write_json(CONFIG_FILE, DEFAULT_CONFIG)
        print(f"wrote {CONFIG_FILE}")
        return
    cfg = load_config()
    if a.action == "argv":
        if not a.role:
            die("config argv needs a ROLE")
        print(shlex.join(harness_argv(role_settings(cfg, a.role))))
        return
    src = CONFIG_FILE if CONFIG_FILE.exists() else "(built-in defaults; run `config init`)"
    print(f"config: {src}")
    print(f"{'role':<12} {'harness':<7} {'model':<16} {'effort':<7} {'surface':<9} "
          f"{'mode':<8} launch")
    for r in CONFIG_ROLES:
        s = role_settings(cfg, r)
        print(f"{r:<12} {s['harness']:<7} {str(s.get('model') or '-'):<16} "
              f"{str(s.get('effort') or '-'):<7} {s.get('surface', 'chat'):<9} "
              f"{str(s.get('mode') or '-') if s.get('surface') == 'terminal' else '(orca)':<8} "
              f"{launch_desc(s)}")
    print(f"limits: {json.dumps(cfg['limits'])}")


def cmd_doctor(a):
    cfg = load_config()
    problems = 0

    def line(ok, msg, fix=None):
        nonlocal problems
        print(f"{'ok  ' if ok else 'FAIL'} {msg}")
        if not ok:
            problems += 1
            if fix:
                print(f"     fix: {fix}")

    line(sys.version_info >= (3, 9), f"python {sys.version.split()[0]} (>= 3.9)")
    line(shutil.which("orca") is not None, "orca CLI on PATH",
         "install Orca from orca.dev and enable its CLI")
    line(bool(os.environ.get("ORCA_APP_VERSION") or os.environ.get("ORCA_CLI_COMMAND")),
         "running inside an Orca session", "run the coordinator from an Orca chat or terminal")
    line(CONFIG_FILE.exists(), f"config {CONFIG_FILE}",
         f"python3 {SCRIPT} config init")
    harnesses = sorted({role_settings(cfg, r)["harness"] for r in CONFIG_ROLES})
    for h in harnesses:
        line(shutil.which(HARNESSES[h]) is not None, f"{h}: `{HARNESSES[h]}` on PATH")
        for sk in REQUIRED_ORCA_SKILLS:
            p = SKILL_HOMES[h] / sk / "SKILL.md"
            line(p.exists(), f"{h}: Orca skill `{sk}` ({p.parent})",
                 f"orca skills install --skill {' --skill '.join(REQUIRED_ORCA_SKILLS)}")
    print("all good" if not problems else f"{problems} problem(s)")
    sys.exit(1 if problems else 0)


# ---------------------------------------------------------------- orca

def orca(args, dry=False, allow_fail=False):
    cmd = ["orca", *args, "--environment", "local", "--json"]
    print("+ " + shlex.join(cmd), file=sys.stderr)
    if dry:
        return {}
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and allow_fail:
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            pass
    if r.returncode != 0:
        sys.stderr.write(r.stdout + r.stderr)
        die(f"`orca {' '.join(args[:2])}` failed (exit {r.returncode}). Do not "
            "retry blindly: follow what the output says.", code=1)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {"raw": r.stdout}


def find_key(obj, key):
    if isinstance(obj, dict):
        if isinstance(obj.get(key), str):
            return obj[key]
        for v in obj.values():
            hit = find_key(v, key)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = find_key(v, key)
            if hit:
                return hit
    return None


def extract_id(res, kind, dry, placeholder):
    """Orca receipts name ids `<kind>Id` or nest `{<kind>: {id}}`."""
    if dry:
        return placeholder
    hit = find_key(res, f"{kind}Id")
    if not hit:
        node = (res.get("result") or {}).get(kind) if isinstance(res, dict) else None
        hit = node.get("id") if isinstance(node, dict) else None
    if not hit:
        die(f"could not find a {kind} id in Orca's reply: {json.dumps(res)[:400]}")
    return hit


def cmd_start(a):
    """Open a coordinator session in Orca with the configured harness."""
    req = a.request
    if req.startswith("@"):
        req = Path(req[1:]).read_text()
    s = role_settings(load_config(), "coordinator")
    prompt = (f"Use the {PROFILE} skill: you are the coordinator. "
              f"Request:\n\n{req.strip()}")
    if s.get("surface", "chat") == "chat":
        argv = launch_desc(s)
        res = orca(["agent", "launch", *chat_args(s), "--surface", "chat",
                    "--worktree", a.worktree, "--prompt", prompt, "--focus"], a.dry_run)
    else:
        argv = shlex.join(harness_argv(s, prompt))
        res = orca(["terminal", "create", "--worktree", a.worktree, "--title",
                    "imple-swarm: coordinator", "--command", argv, "--focus"], a.dry_run)
    print(json.dumps({"coordinator": s, "launch": argv, "dry_run": a.dry_run,
                      "receipt": res}, indent=2))


# ---------------------------------------------------------------- state

def state_dir(epic, must_exist=True):
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", epic or ""):
        die(f"epic slug {epic!r} must be lowercase [a-z0-9._-]")
    d = STATE_ROOT / epic
    if must_exist and not (d / "epic.json").exists():
        die(f"no epic state at {d}; run `init --epic {epic}` first")
    return d


def fdir(epic, feature):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", feature or ""):
        die(f"bad feature id {feature!r}")
    return state_dir(epic) / "features" / feature


def load_feature(epic, feature):
    return read_json(fdir(epic, feature) / "feature.json", default={"id": feature})


def save_feature(epic, feature, **upd):
    f = load_feature(epic, feature)
    f.update(upd, updated=now())
    write_json(fdir(epic, feature) / "feature.json", f)
    return f


def load_plan(epic):
    return read_json(state_dir(epic) / "plan.json")


def plan_feature(plan, fid):
    for pi, ph in enumerate(plan.get("phases", [])):
        for f in ph.get("features", []):
            if f.get("id") == fid:
                return pi, ph, f
    die(f"feature {fid} is not in plan.json")


def reviews_of(epic, feature):
    return [read_json(p) for p in sorted(fdir(epic, feature).glob("review-[0-9]*.json"),
                                         key=lambda p: int(p.stem.split("-")[1]))]


def cmd_init(a):
    d = state_dir(a.epic, must_exist=False)
    if (d / "epic.json").exists():
        print(f"exists: {d}")
        return
    cwd = os.getcwd()
    branch = git("symbolic-ref", "--short", "-q", "HEAD", cwd=cwd)
    if not branch and not a.dry_run:
        die("run init from a workspace on a branch (not detached HEAD)")
    plan = None
    if getattr(a, "from_plan_swarm", None):
        src = PLAN_SWARM_STATE / a.from_plan_swarm
        pe = read_json(src / "epic.json")
        if pe.get("phase") != "handed_off":
            die(f"plan-swarm {a.from_plan_swarm} is {pe.get('phase')}; it must finish "
                "with `handoff` first")
        a.plan = str(src / "imple-plan.json")
    if getattr(a, "plan", None):  # a plan handed over by plan-swarm
        plan = read_json(a.plan)
        errors, _, _ = check_plan(plan)
        if errors:
            die("handed-over plan fails plan-check: " + "; ".join(errors))
    res = orca(["orchestration", "run-create", "--objective",
                f"{PROFILE} {a.epic}: {a.title or a.epic}"], a.dry_run)
    write_json(d / "epic.json", {
        "epic": a.epic, "title": a.title or a.epic, "created": now(),
        "workspace": git("rev-parse", "--show-toplevel", cwd=cwd) or cwd,
        "branch": branch, "base_commit": git("rev-parse", "HEAD", cwd=cwd),
        "run": extract_id(res, "run", a.dry_run, "<run-id>"),
        "config": load_config(),
        "plan_source": getattr(a, "from_plan_swarm", None) and
        f"plan-swarm:{a.from_plan_swarm}",
    })
    for sub in ("features", "briefs"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    if plan is not None:
        write_json(d / "plan.json", plan)
        md = Path(a.plan).with_suffix(".md")
        if md.exists():
            (d / "plan.md").write_text(md.read_text())
        print(f"plan handed over from {a.plan}; skip the planner and go to the gate",
              file=sys.stderr)
    print(d)


def cmd_plans(a):
    """Finished plan-swarm runs (accepted ADR + plan) for this repo."""
    ws = git("rev-parse", "--show-toplevel") or os.getcwd()
    rows = []
    for d in sorted(PLAN_SWARM_STATE.glob("*/epic.json")) if PLAN_SWARM_STATE.exists() else []:
        e = read_json(d)
        if e.get("phase") != "handed_off" or (not a.all and e.get("workspace") != ws):
            continue
        rows.append(e)
        print(f"{e['epic']:<24} {e.get('title', ''):<40} ADR {e.get('adr')} · "
              f"branch {e.get('branch')} · handed off {e.get('handed_off', '')[:16]}")
    if not rows:
        print("no finished plan-swarm plans" + ("" if a.all else f" for {ws}"))


def use_profile(name, launch_roles, default_config, role_dir, script):
    """Run this launcher for another swarm (plan-swarm): its own config file,
    state root, roles and briefs; same Orca launch, trust and cleanup code."""
    global PROFILE, ROLES, CONFIG_ROLES, DEFAULT_CONFIG, ROLE_DIR, SCRIPT
    global CONFIG_FILE, STATE_ROOT
    PROFILE, ROLES = name, tuple(launch_roles)
    CONFIG_ROLES = ("coordinator",) + ROLES
    DEFAULT_CONFIG, ROLE_DIR, SCRIPT = default_config, Path(role_dir), Path(script)
    CONFIG_FILE = CONFIG_DIR / f"{name}.json"
    STATE_ROOT = Path(os.environ.get(
        f"{name.upper().replace('-', '_')}_STATE_DIR",
        Path.home() / ".local" / "state" / "molin-orca-plugins" / name))


# ---------------------------------------------------------------- plan

def check_plan(plan):
    errors, warnings, groups = [], [], []
    phases = plan.get("phases")
    if not isinstance(phases, list) or not phases:
        return ["plan has no phases"], warnings, groups
    for key in ("epic", "goal"):
        if not plan.get(key):
            errors.append(f"plan.{key} is missing")
    seen_phase, feature_phase = set(), {}
    for pi, ph in enumerate(phases):
        pid = ph.get("id")
        if not pid or not re.fullmatch(r"[A-Za-z0-9._-]+", pid):
            errors.append(f"phase #{pi}: id {pid!r} invalid")
        elif pid in seen_phase:
            errors.append(f"duplicate phase id {pid}")
        seen_phase.add(pid)
        feats = ph.get("features") or []
        if not feats:
            errors.append(f"phase {pid} has no features")
        for f in feats:
            fid = f.get("id")
            if not fid or not re.fullmatch(r"[A-Za-z0-9._-]+", fid):
                errors.append(f"phase {pid}: feature id {fid!r} invalid")
                continue
            if fid in feature_phase:
                errors.append(f"duplicate feature id {fid}")
            feature_phase[fid] = pi
            for key in ("title", "goal", "acceptance", "tasks"):
                if not f.get(key):
                    errors.append(f"feature {fid}: {key} missing")
            if not f.get("scope"):
                warnings.append(f"feature {fid}: no scope paths; parallel "
                                "features may collide")
    for pi, ph in enumerate(phases):
        feats = [f for f in (ph.get("features") or []) if f.get("id")]
        for f in feats:
            for dep in f.get("depends_on") or []:
                if dep not in feature_phase:
                    errors.append(f"feature {f['id']}: unknown dependency {dep}")
                elif feature_phase[dep] >= pi:
                    errors.append(f"feature {f['id']}: depends on {dep} in the "
                                  "same or a later phase; move it to a later phase")
        for i, f in enumerate(feats):
            for g in feats[i + 1:]:
                for p in f.get("scope") or []:
                    for q in g.get("scope") or []:
                        pp, qq = p.rstrip("*/"), q.rstrip("*/")
                        if pp == qq or pp.startswith(qq + "/") or qq.startswith(pp + "/"):
                            warnings.append(f"phase {ph.get('id')}: {f['id']} and "
                                            f"{g['id']} overlap on {p} / {q}")
        groups.append((ph.get("id"), ph.get("title", ""), [f["id"] for f in feats]))
    return errors, warnings, groups


def cmd_plan_check(a):
    plan = read_json(a.plan) if a.plan else load_plan(a.epic)
    errors, warnings, groups = check_plan(plan)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    if errors:
        sys.exit(1)
    print("plan ok. Phases run in order; features inside a phase run in parallel:")
    for pid, title, fids in groups:
        print(f"  {pid} {title}: {', '.join(fids)}")


# ---------------------------------------------------------------- briefs

def render(role, epic, feature, assignment):
    tmpl = (ROLE_DIR / f"{role}.md").read_text()
    cfg = load_config()
    for k, v in {
        "{{SWARM}}": f"python3 {shlex.quote(str(SCRIPT))}",
        "{{IMPLE_SWARM}}": f"python3 {shlex.quote(str(Path(__file__).resolve()))}",
        "{{STATE}}": str(state_dir(epic)),
        "{{EPIC}}": epic,
        "{{FEATURE}}": feature or "-",
        "{{MAX_REVIEW_ROUNDS}}": str(cfg["limits"].get("max_review_rounds", "-")),
        "{{MAX_ROUNDS}}": str(cfg["limits"].get("max_rounds", "-")),
    }.items():
        tmpl = tmpl.replace(k, v)
    return f"{tmpl.rstrip()}\n\n---\n\n# Your assignment\n\n{assignment.strip()}\n"


def feature_assignment(plan, fid):
    _, ph, f = plan_feature(plan, fid)
    decisions = [d for d in plan.get("decisions", []) if d.get("id") in (f.get("decisions") or [])]
    return (f"Feature `{fid}` (phase `{ph.get('id')}`) of epic `{plan.get('epic')}`.\n\n"
            f"Epic goal: {plan.get('goal')}\n\n"
            f"Project check command: `{plan.get('check_command') or 'none named'}`\n\n"
            + (f"Accepted ADR behind this plan: `{plan['adr']}` (in the repo). Read "
               "it; where the plan is silent, the ADR decides.\n\n" if plan.get("adr") else "")
            + f"Feature, from the approved plan:\n\n```json\n{json.dumps(f, indent=2)}\n```\n\n"
            f"Decisions it relies on:\n\n```json\n{json.dumps(decisions, indent=2)}\n```\n")


def write_brief(epic, name, text):
    p = state_dir(epic) / "briefs" / f"{name}-{dt.datetime.now():%Y%m%d-%H%M%S}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


# ---------------------------------------------------------------- graph

def _task(a, epic, spec_text, title, deps=()):
    brief = write_brief(a.epic, re.sub(r"[^A-Za-z0-9._-]+", "-", title), spec_text)
    args = ["orchestration", "task-create", "--spec-file", str(brief),
            "--task-title", title, "--run", epic["run"]]
    if deps:
        args += ["--deps", json.dumps(list(deps))]
    return extract_id(orca(args, a.dry_run), "task", a.dry_run, f"<task:{title}>")


def cmd_gate(a):
    """Approval checkpoint + Orca decision gate. Plan-independent, so the
    planner can revise freely while it is pending."""
    d = state_dir(a.epic)
    if (d / "tasks.json").exists():
        die(f"gate already exists ({d / 'tasks.json'})")
    epic = read_json(d / "epic.json")
    errors, _, _ = check_plan(load_plan(a.epic))
    if errors:
        die("plan-check fails; fix the plan first")
    approval = _task(a, epic, f"Coordinator checkpoint: the user approves the plan "
                     f"for `{a.epic}` ({d / 'plan.md'}). Never dispatch this task.",
                     f"{a.epic}: approve plan")
    gate = orca(["orchestration", "gate-create", "--task", approval, "--question",
                 f"Approve the imple-swarm plan for {a.epic}? See {d / 'plan.md'}",
                 "--options", json.dumps(["approve", "revise"])], a.dry_run)
    tasks = {"approval": approval,
             "gate": extract_id(gate, "gate", a.dry_run, "<gate-id>"),
             "implement": {}, "merge": {}}
    if not a.dry_run:
        write_json(d / "tasks.json", tasks)
    print(json.dumps(tasks, indent=2))


def cmd_approve(a):
    """Resolve the gate, then build the task graph from the approved plan."""
    d = state_dir(a.epic)
    epic = read_json(d / "epic.json")
    tasks = read_json(d / "tasks.json", default={} if a.dry_run else None) or {
        "approval": "<approval-task>", "gate": "<gate-id>", "implement": {}, "merge": {}}
    if tasks["implement"]:
        die("plan already approved; the task graph exists")
    plan = load_plan(a.epic)
    errors, _, _ = check_plan(plan)
    if errors:
        die("plan-check fails; fix the plan first")
    run = ["--run", epic["run"]]
    orca(["orchestration", "gate-resolve", "--id", tasks["gate"],
          "--resolution", a.resolution], a.dry_run)
    orca(["orchestration", "task-update", "--id", tasks["approval"], "--status",
          "completed", "--result", a.resolution, *run], a.dry_run)
    if not a.dry_run:
        write_json(d / "plan.approved.json", plan)
    prev = tasks["approval"]
    for ph in plan["phases"]:
        for f in ph["features"]:
            tasks["implement"][f["id"]] = _task(
                a, epic,
                render("implementor", a.epic, f["id"], feature_assignment(plan, f["id"])),
                f"{a.epic}/{f['id']}: implement {f['title']}", [prev])
        prev = tasks["merge"][ph["id"]] = _task(
            a, epic, f"Coordinator checkpoint: phase `{ph['id']}` is reviewed and "
            "merged into the epic branch. Never dispatch this task.",
            f"{a.epic}: merge phase {ph['id']}",
            [tasks["implement"][f["id"]] for f in ph["features"]])
        # Checkpoints complete only when the coordinator merges the phase.
        orca(["orchestration", "task-update", "--id", prev, "--status", "blocked",
              *run], a.dry_run)
        for f in ph["features"]:
            if not a.dry_run:
                save_feature(a.epic, f["id"], phase=ph["id"], state="planned",
                             task=tasks["implement"][f["id"]])
    if not a.dry_run:
        write_json(d / "tasks.json", tasks)
    print(json.dumps(tasks, indent=2))
    print("plan approved; phase 1 implement tasks are ready", file=sys.stderr)
    for l in launches_for(a.epic, f"{a.epic}: plan"):  # planner is done
        release(l, a.dry_run)


def cmd_ready(a):
    d = state_dir(a.epic)
    tasks, epic = read_json(d / "tasks.json"), read_json(d / "epic.json")
    res = orca(["orchestration", "task-list", "--ready", "--run", epic["run"]])
    ready_ids = set()

    def walk(o):
        if isinstance(o, dict):
            for k in ("id", "taskId"):
                if isinstance(o.get(k), str):
                    ready_ids.add(o[k])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(res)
    cfg = load_config()
    active = sum(1 for fid in tasks["implement"]
                 if load_feature(a.epic, fid).get("state") in ACTIVE)
    slots = max(0, cfg["limits"]["max_parallel_features"] - active)
    ready = [fid for fid, tid in tasks["implement"].items()
             if tid in ready_ids and load_feature(a.epic, fid).get("state") == "planned"]
    print(json.dumps({"ready": ready, "active": active, "free_slots": slots,
                      "start_now": ready[:slots]}, indent=2))


# ---------------------------------------------------------------- launch

TRUST_YES = "Yes, I trust this folder"


def trust_selected(text):
    return any(re.match(r"\s*[❯>›]\s*" + re.escape(TRUST_YES), ln)
               for ln in text.splitlines())


def screen(handle):
    r = subprocess.run(["orca", "terminal", "read", "--terminal", handle, "--screen",
                        "--environment", "local"], capture_output=True, text=True)
    return r.stdout


def wait_ready(handle, harness, worktree, epic, dry, timeout_ms):
    """Wait for the agent TUI. Claude Code asks once per new folder whether
    to trust it, and yolo mode does not skip that prompt. Accept it only for
    folders this swarm owns: the epic workspace and worktrees it created."""
    wait = ["terminal", "wait", "--terminal", handle, "--for", "tui-idle",
            "--timeout-ms", str(timeout_ms)]
    res = orca(wait, dry, allow_fail=True)
    if dry:
        return
    w = (res.get("result") or {}).get("wait") or {}
    if w.get("satisfied"):
        return
    reason = w.get("blockedReason")
    path = worktree[5:] if worktree.startswith("path:") else worktree
    owned = path == epic["workspace"] or Path(path).name.startswith(epic["epic"] + "-")
    auto = load_config()["limits"].get("auto_trust_swarm_folders", True)
    if reason == "agent-trust-workspace" and owned and auto:
        # Claude lists "No, exit" first; agy lists "Yes" first. Select Yes,
        # check the screen shows it selected, then confirm.
        if not trust_selected(screen(handle)):
            orca(["terminal", "send", "--terminal", handle, "--text", "\x1b[B"])
        if not trust_selected(screen(handle)):
            die(f"trust prompt in {handle} did not select '{TRUST_YES}'; answer it "
                "in Orca, then rerun worker-start by hand", code=1)
        orca(["terminal", "send", "--terminal", handle, "--enter", "--text", ""])
        print(f"swarm: trusted {path} for {harness} (swarm-owned folder)",
              file=sys.stderr)
        res = orca(wait, allow_fail=True)
        if ((res.get("result") or {}).get("wait") or {}).get("satisfied"):
            return
        w = (res.get("result") or {}).get("wait") or {}
        reason = w.get("blockedReason")
    sys.stderr.write(json.dumps(res, indent=2) + "\n")
    die(f"agent in {handle} is not ready (blocked: {reason or w.get('status')}). "
        "Answer it in Orca, then dispatch by hand with `orca orchestration "
        f"worker-start --terminal {handle} ...`", code=1)


def start_role(role, epic, title, worktree, dry, task=None, spec_file=None,
               parent=None, keep_open=False, timeout_ms=120000):
    e = read_json(state_dir(epic) / "epic.json")
    s = role_settings(load_config(), role)
    ws = ["orchestration", "worker-start", "--run", e["run"]]
    ws += ["--task", task] if task else ["--spec-file", str(spec_file),
                                         "--task-title", title]
    if parent:
        ws += ["--parent", parent]
    if keep_open:
        ws.append("--keep-open")
    if s.get("surface", "chat") == "chat":
        # Orca starts the agent itself, as a chat when its setting allows.
        argv, handle = launch_desc(s), None
        receipt = orca(ws + ["--worktree", worktree, *chat_args(s)], dry)
        return log_launch(epic, role, title, s, argv, worktree, handle, receipt,
                          task, dry)
    argv = shlex.join(harness_argv(s))
    targs = ["terminal", "create", "--worktree", worktree, "--title", title,
             "--command", argv]
    if keep_open:
        targs.append("--keep-open")
    handle = find_key(orca(targs, dry), "handle") or ("<terminal>" if dry else None)
    if not handle:
        die("terminal create returned no handle")
    wait_ready(handle, s["harness"], worktree, e, dry, timeout_ms)
    receipt = orca(ws + ["--terminal", handle], dry)
    return log_launch(epic, role, title, s, argv, worktree, handle, receipt, task, dry)


def log_launch(epic, role, title, s, argv, worktree, handle, receipt, task, dry):
    out = {"at": now(), "role": role, "title": title, "harness": s, "command": argv,
           "worktree": worktree, "terminal": handle or find_key(receipt, "terminal"),
           "mode": find_key(receipt, "mode"),
           "dispatch": find_key(receipt, "dispatchId"),
           "task": task or find_key(receipt, "taskId"), "dry_run": dry}
    with open(state_dir(epic) / "launches.jsonl", "a") as fh:
        fh.write(json.dumps({**out, "receipt": receipt}) + "\n")
    return out


def cmd_launch(a):
    d = state_dir(a.epic)
    epic = read_json(d / "epic.json")
    extra = Path(a.spec_file).read_text() if a.spec_file else ""
    if a.role == "planner":
        if not a.spec_file:
            die("planner needs --spec-file with the user's request")
        brief = write_brief(a.epic, "planner", render("planner", a.epic, None, extra))
        out = start_role("planner", a.epic, f"{a.epic}: plan",
                         f"path:{epic['workspace']}", a.dry_run,
                         spec_file=brief)
        print(json.dumps(out, indent=2))
        return
    if not a.feature:
        die(f"{a.role} needs --feature")
    f = load_feature(a.epic, a.feature)
    plan = load_plan(a.epic)
    _, _, pf = plan_feature(plan, a.feature)

    if a.role == "implementor":
        if f.get("state") not in ("planned", None):
            die(f"{a.feature} is {f.get('state')}; use `rework` to send it findings")
        cfg = load_config()
        tasks = read_json(d / "tasks.json")
        active = sum(1 for fid in tasks["implement"]
                     if load_feature(a.epic, fid).get("state") in ACTIVE)
        if active >= cfg["limits"]["max_parallel_features"]:
            die(f"{active} features active; max_parallel_features reached")
        name = f"{a.epic}-{a.feature}".lower()
        res = orca(["worktree", "create", "--name", name, "--parent-worktree",
                    f"path:{epic['workspace']}", "--base-branch", epic["branch"]],
                   a.dry_run)
        path = find_key(res, "path") or (f"<worktree:{name}>" if a.dry_run else None)
        if not path:
            die("worktree create returned no path")
        branch = (git("symbolic-ref", "--short", "-q", "HEAD", cwd=path)
                  if not a.dry_run else f"<branch:{name}>")
        base = git("rev-parse", "HEAD", cwd=path) if not a.dry_run else "<base>"
        out = start_role("implementor", a.epic, f"{a.epic}/{a.feature}: implement",
                         f"path:{path}", a.dry_run, task=tasks["implement"][a.feature])
        if not a.dry_run:
            save_feature(a.epic, a.feature, state="implementing", worktree=path,
                         branch=branch, base_commit=base, implementor=out["dispatch"],
                         implementor_harness=out["harness"])
        print(json.dumps(out, indent=2))
        return

    # reviewer
    if f.get("state") not in ("implementing", "rework"):
        die(f"{a.feature} is {f.get('state')}; a review follows an implementor "
            "report (implementing or rework)")
    rnd = len(reviews_of(a.epic, a.feature)) + 1
    maxr = load_config()["limits"]["max_review_rounds"]
    if rnd > maxr:
        die(f"{a.feature} already used {maxr} review rounds")
    prior = "\n".join(f"- {p}" for p in sorted(
        str(x) for x in fdir(a.epic, a.feature).glob("review-[0-9]*.json"))) or "- none"
    assignment = (feature_assignment(plan, a.feature) +
                  f"\nReview round **{rnd} of {maxr}**.\n\n"
                  f"Worktree: `{f['worktree']}` · branch `{f['branch']}` · "
                  f"base commit `{f['base_commit']}`\n\n"
                  f"Review `git diff {f['base_commit']}...HEAD` in that worktree.\n\n"
                  f"Earlier rounds:\n{prior}\n\n{extra}")
    brief = write_brief(a.epic, f"review-{a.feature}-r{rnd}",
                        render("reviewer", a.epic, a.feature, assignment))
    out = start_role("reviewer", a.epic, f"{a.epic}/{a.feature}: review {rnd}",
                     f"path:{f['worktree']}", a.dry_run, spec_file=brief,
                     parent=f.get("task"))
    if not a.dry_run:
        save_feature(a.epic, a.feature, state="reviewing", review_round=rnd,
                     reviewer_harness=out["harness"])
    print(json.dumps(out, indent=2))


# ---------------------------------------------------------------- loop

def cmd_review(a):
    fd = fdir(a.epic, a.feature)
    rec = read_json(a.file)
    maxr = load_config()["limits"]["max_review_rounds"]
    errs = []
    if rec.get("verdict") not in VERDICTS:
        errs.append(f"verdict must be one of {VERDICTS}")
    if not isinstance(rec.get("findings"), list):
        errs.append("findings must be a list")
    elif rec.get("verdict") == "pass" and any(
            x.get("severity") in ("blocker", "major") for x in rec["findings"]):
        errs.append("a pass verdict cannot carry blocker or major findings")
    if not rec.get("summary"):
        errs.append("summary is required")
    if errs:
        die("; ".join(errs))
    f = load_feature(a.epic, a.feature)
    rnd = len(reviews_of(a.epic, a.feature)) + 1
    if rnd > maxr:
        die(f"{a.feature} already has {maxr} review rounds")
    rec.update({"feature": a.feature, "round": rnd, "recorded": now(),
                "reviewer": f.get("reviewer_harness"),
                "head": git("rev-parse", "HEAD", cwd=f.get("worktree")) or None})
    write_json(fd / f"review-{rnd}.json", rec)
    if rec["verdict"] == "pass":
        state, nxt = "passed", "merge it at the end of its phase"
    elif rec["verdict"] == "fail" or rnd >= maxr:
        state, nxt = "review_failed", "ask the user: re-plan, accept as-is, or drop"
    else:
        state, nxt = "changes_requested", f"run `rework`; {maxr - rnd} round(s) left"
    save_feature(a.epic, a.feature, state=state)
    print(f"round {rnd}/{maxr}: {rec['verdict']} -> {state}. next: {nxt}")


def cmd_rework(a):
    f = load_feature(a.epic, a.feature)
    if f.get("state") != "changes_requested":
        die(f"{a.feature} is {f.get('state')}; rework follows changes_requested")
    if not f.get("implementor"):
        die(f"no implementor dispatch recorded for {a.feature}")
    last = reviews_of(a.epic, a.feature)[-1]
    lines = [f"Review round {last['round']} of feature {a.feature}: "
             f"{last['verdict']}. {last['summary']}", "",
             "Fix every blocker and major finding below, within the plan. Commit, "
             "then report done again with worker_done. If a fix needs an "
             "architecture decision, ask instead of deciding.", ""]
    for x in last.get("findings") or []:
        lines.append(f"- [{x.get('severity')}] {x.get('file','')}: {x.get('summary','')}"
                     f" (plan {x.get('plan_ref','-')}). Fix: {x.get('fix','-')}")
    if last.get("plan_gaps"):
        lines += ["", "Plan gaps the reviewer saw (do not act on these; the "
                  "coordinator handles them):"] + [f"- {g}" for g in last["plan_gaps"]]
    body = write_brief(a.epic, f"rework-{a.feature}-r{last['round']}", "\n".join(lines))
    orca(["orchestration", "send", "--to", f"dispatch:{f['implementor']}",
          "--type", "handoff", "--subject", f"{a.feature}: review round "
          f"{last['round']} findings", "--body-file", str(body)], a.dry_run)
    if not a.dry_run:
        save_feature(a.epic, a.feature, state="rework")
    print(f"sent {len(last.get('findings') or [])} finding(s) to dispatch "
          f"{f['implementor']}")


def cmd_gap(a):
    fd = fdir(a.epic, a.feature)
    fd.mkdir(parents=True, exist_ok=True)
    rec = {"at": now(), "feature": a.feature, "by": a.by, "plan_ref": a.plan_ref,
           "plan_says": a.plan_says, "env_shows": a.env_shows, "kind": a.kind,
           "resolution": a.resolution}
    with open(fd / "gaps.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(f"gap recorded in {fd / 'gaps.jsonl'}")


def cmd_feature_status(a):
    save_feature(a.epic, a.feature, state=a.status, note=a.note)
    print(f"{a.feature}: {a.status}")


def cmd_merge(a):
    d = state_dir(a.epic)
    epic, tasks, plan = (read_json(d / "epic.json"), read_json(d / "tasks.json"),
                         load_plan(a.epic))
    ph = next((p for p in plan["phases"] if p["id"] == a.phase), None)
    if not ph:
        die(f"no phase {a.phase}")
    ws = epic["workspace"]
    if git("status", "--porcelain", cwd=ws):
        die(f"epic workspace {ws} has uncommitted changes; commit or stash first")
    if git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws) != epic["branch"]:
        die(f"epic workspace is not on {epic['branch']}")
    unsettled, merged = [], []
    for f in ph["features"]:
        st = load_feature(a.epic, f["id"])
        if st.get("state") == "merged":
            continue
        if st.get("state") not in ("passed", "accepted"):
            unsettled.append(f"{f['id']}={st.get('state')}")
            continue
        out, err = git("merge", "--no-ff", "--no-edit", "-m",
                       f"merge({a.epic}): {f['id']} {f['title']}", st["branch"],
                       cwd=ws, check=True)
        if out is None:
            git("merge", "--abort", cwd=ws)
            die(f"merging {f['id']} ({st['branch']}) conflicts; aborted. Ask the "
                f"user, or resolve it by hand if it is mechanical.\n{err}", code=1)
        save_feature(a.epic, f["id"], state="merged",
                     merge_commit=git("rev-parse", "HEAD", cwd=ws))
        merged.append(f["id"])
    print(f"merged: {', '.join(merged) or 'none'}")
    if unsettled and not a.accept_unmerged:
        die(f"phase {a.phase} not complete: {', '.join(unsettled)}. Settle them, or "
            "pass --accept-unmerged once the user decided to go on without them.")
    orca(["orchestration", "task-update", "--id", tasks["merge"][a.phase],
          "--status", "completed", "--result",
          f"merged {', '.join(merged) or 'none'}"
          + (f"; left out {', '.join(unsettled)}" if unsettled else ""),
          "--run", epic["run"]], a.dry_run)
    print(f"phase {a.phase} done; the next phase's implement tasks are ready")
    if not a.keep_worktrees:
        for f in ph["features"]:
            if load_feature(a.epic, f["id"]).get("state") == "merged":
                cleanup_feature(a.epic, f["id"], a.dry_run)


# ---------------------------------------------------------------- cleanup

def launches_for(epic, prefix):
    return [l for l in load_jsonl(state_dir(epic) / "launches.jsonl")
            if l.get("title", "").startswith(prefix) and l.get("dispatch")]


def release(launch, dry):
    """Close a settled worker's session. Orca releases chat workers itself;
    for terminal-surface roles swarm created the terminal, so Orca keeps it
    (`retained`) and swarm closes it."""
    d = launch["dispatch"]
    res = orca(["orchestration", "worker-release", "--dispatch", d], dry,
               allow_fail=True)
    state = find_key(res, "state") or find_key(res, "status") or (
        "dry-run" if dry else "unknown")
    handle = launch.get("terminal") or ""
    surface = (launch.get("harness") or {}).get("surface")
    ours = handle.startswith("term_") and surface != "chat"
    if ours and state != "released":
        cl = orca(["terminal", "close", "--terminal", handle], dry, allow_fail=True)
        state += " → terminal closed" if (dry or cl.get("ok")) else \
            " → terminal already gone"
    print(f"  session {d}: {state}")
    return dry or res.get("ok", False)


def cleanup_feature(epic, fid, dry, force=False):
    """Release the feature's sessions, then remove its worktree with the
    repo's archive hooks (which tear down a per-workspace dev container or VM)
    and its branch if Orca can prove it merged. Never fatal: what cannot be
    removed is reported and left for the user."""
    f = load_feature(epic, fid)
    if f.get("cleaned"):
        print(f"{fid}: already cleaned")
        return True
    print(f"{fid}: cleanup")
    ok = all([release(l, dry) for l in launches_for(epic, f"{epic}/{fid}:")]
             or [True])
    wt = f.get("worktree")
    if wt and (dry or Path(wt).exists()):
        args = ["worktree", "rm", "--worktree", f"path:{wt}", "--run-hooks"]
        if f.get("state") == "merged":
            args.append("--delete-branch")
        if force:
            args.append("--force")
        res = orca(args, dry, allow_fail=True)
        if dry or res.get("ok"):
            print(f"  worktree {wt}: removed"
                  + (" (branch deleted if merged)" if f.get("state") == "merged" else
                     " (branch kept)"))
        else:
            ok = False
            print(f"  worktree {wt}: NOT removed: "
                  f"{json.dumps(res.get('error') or res)[:300]}")
    if ok and not dry:
        save_feature(epic, fid, cleaned=now())
    return ok


def cmd_cleanup(a):
    """Release the planner, and clean features that are done. Features that
    failed review, are blocked or still active are kept for the user."""
    epic = a.epic
    plan = load_plan(epic)
    fids = [a.feature] if a.feature else [f["id"] for ph in plan["phases"]
                                          for f in ph["features"]]
    if not a.feature:
        for l in launches_for(epic, f"{epic}: plan"):
            print("planner: cleanup")
            release(l, a.dry_run)
    kept = []
    for fid in fids:
        st = load_feature(epic, fid).get("state", "planned")
        if st == "merged" or (st == "abandoned" and a.force):
            cleanup_feature(epic, fid, a.dry_run, force=(st == "abandoned"))
        else:
            kept.append(f"{fid}={st}")
    if kept:
        print("kept for the user: " + ", ".join(kept)
              + " (abandoned features need --force; their branch is kept)")


# ---------------------------------------------------------------- report

def load_jsonl(p):
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] \
        if p.exists() else []


def cmd_status(a):
    plan = load_plan(a.epic)
    for ph in plan["phases"]:
        for f in ph["features"]:
            st = load_feature(a.epic, f["id"])
            print(f"{ph['id']:<6} {f['id']:<10} {st.get('state','planned'):<18} "
                  f"rounds {len(reviews_of(a.epic, f['id']))}  {f['title']}")


def cmd_report(a):
    d = state_dir(a.epic)
    epic, plan = read_json(d / "epic.json"), load_plan(a.epic)
    maxr = load_config()["limits"]["max_review_rounds"]
    ws = epic["workspace"]
    rows, details = [], []
    count = {"ok": 0, "failed": 0, "other": 0}
    for ph in plan["phases"]:
        for f in ph["features"]:
            fid = f["id"]
            st = load_feature(a.epic, fid)
            state = st.get("state", "planned")
            reviews = reviews_of(a.epic, fid)
            gaps = load_jsonl(fdir(a.epic, fid) / "gaps.jsonl")
            last = reviews[-1] if reviews else {}
            sev = {k: sum(1 for x in last.get("findings") or [] if x.get("severity") == k)
                   for k in ("blocker", "major", "minor")}
            passed = any(r["verdict"] == "pass" for r in reviews)
            count["ok" if passed else "failed" if state == "review_failed" else "other"] += 1
            impl, rev = st.get("implementor_harness") or {}, st.get("reviewer_harness") or {}
            indep = ("-" if not reviews else "yes" if (rev.get("harness"), rev.get("model"))
                     != (impl.get("harness"), impl.get("model")) else "no")
            trust = ("-" if not reviews and state != "review_failed" else
                     "high" if passed and len(reviews) == 1 and not gaps and indep == "yes"
                     else "medium" if passed else "low")
            rows.append(f"| {ph['id']} | {fid} | {f['title']} | {state} | "
                        f"{len(reviews)}/{maxr} | {last.get('verdict', '-')} | "
                        f"{sev['blocker']}/{sev['major']}/{sev['minor']} | {len(gaps)} | "
                        f"{indep} | **{trust}** |")
            det = [f"### {fid}: {f['title']}", "",
                   f"State **{state}** · branch `{st.get('branch', '-')}` · "
                   f"implementor {impl.get('harness', '-')}/{impl.get('model') or 'default'}"
                   f" · reviewer {rev.get('harness', '-')}/{rev.get('model') or 'default'}"]
            if st.get("merge_commit"):
                det.append(f"Merged as `{st['merge_commit'][:10]}`.")
            if st.get("note"):
                det.append(f"Note: {st['note']}")
            for r in reviews:
                det += ["", f"**Round {r['round']}: {r['verdict']}.** {r['summary']}"]
                for c in r.get("checks") or []:
                    det.append(f"- check `{c.get('command')}`: {c.get('result')}"
                               f" ({c.get('evidence', '')})")
                for x in r.get("findings") or []:
                    det.append(f"- [{x.get('severity')}] {x.get('summary', '')} "
                               f"({x.get('file', '')}; plan {x.get('plan_ref', '-')})")
                for g in r.get("plan_gaps") or []:
                    det.append(f"- [plan gap] {g}")
            if gaps:
                det += ["", "Gaps raised:"] + [
                    f"- by {g['by']} at {g['plan_ref']}: plan says “{g['plan_says']}”, "
                    f"environment shows “{g['env_shows']}” → "
                    f"{g.get('resolution') or 'unresolved'}" for g in gaps]
            details += det + [""]
    lines = [f"# Swarm report: {epic['title']}", "",
             f"Epic `{a.epic}` · branch `{epic['branch']}` at "
             f"`{git('rev-parse', '--short', 'HEAD', cwd=ws) or '?'}` · {now()}", "",
             f"**{count['ok']} passed review · {count['failed']} failed review · "
             f"{count['other']} other**, of {count['ok'] + count['failed'] + count['other']}"
             " features.", "",
             "| Phase | Feature | Title | State | Rounds | Last verdict | Open B/M/m | "
             "Gaps | Independent reviewer | Trust |",
             "|---|---|---|---|---|---|---|---|---|---|", *rows, "",
             "**Trust**: *high* = passed the first review, no gaps, and the reviewer ran "
             "on a different harness or model than the implementor; *medium* = passed, "
             "but after rework, with gaps, or with a same-model reviewer; *low* = did not "
             "pass review; *-* = not reviewed yet.", "", "## Per feature", "", *details]
    out = d / "report.md"
    out.write_text("\n".join(lines))
    print(out.read_text() if a.print else out)


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(prog="swarm.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def cmd(name, fn, epic=True, feature=False, dry=False):
        c = sub.add_parser(name)
        if epic:
            c.add_argument("--epic", required=True)
        if feature:
            c.add_argument("--feature", required=True)
        if dry:
            c.add_argument("--dry-run", action="store_true",
                           help="print the orca commands without running them")
        c.set_defaults(fn=fn)
        return c

    c = cmd("config", cmd_config, epic=False)
    c.add_argument("action", choices=["init", "show", "argv"])
    c.add_argument("role", nargs="?")
    c.add_argument("--force", action="store_true")
    cmd("doctor", cmd_doctor, epic=False)
    c = cmd("start", cmd_start, epic=False, dry=True)
    c.add_argument("--request", required=True, help="the epic, in your words, or @file")
    c.add_argument("--worktree", default="current")
    c = cmd("init", cmd_init, dry=True)
    c.add_argument("--title")
    c.add_argument("--plan", help="plan.json handed over by plan-swarm")
    c.add_argument("--from-plan-swarm", metavar="SLUG",
                   help="take the plan of a finished plan-swarm run")
    c = cmd("plans", cmd_plans, epic=False)
    c.add_argument("--all", action="store_true", help="all repos, not just this one")
    cmd("plan-check", cmd_plan_check).add_argument("--plan")
    cmd("gate", cmd_gate, dry=True)
    cmd("approve", cmd_approve, dry=True).add_argument(
        "--resolution", default="approved by the user")
    cmd("ready", cmd_ready)
    c = cmd("launch", cmd_launch, dry=True)
    c.add_argument("role", choices=ROLES)
    c.add_argument("--feature")
    c.add_argument("--spec-file", help="planner: the request; others: extra notes")
    cmd("rework", cmd_rework, feature=True, dry=True)
    cmd("review", cmd_review, feature=True).add_argument("--file", required=True)
    c = cmd("gap", cmd_gap, feature=True)
    c.add_argument("--by", required=True, choices=["implementor", "reviewer", "coordinator"])
    c.add_argument("--plan-ref", required=True)
    c.add_argument("--plan-says", required=True)
    c.add_argument("--env-shows", required=True)
    c.add_argument("--kind", default="plan-vs-env",
                   choices=["plan-vs-env", "plan-ambiguous", "plan-wrong"])
    c.add_argument("--resolution")
    c = cmd("feature-status", cmd_feature_status, feature=True)
    c.add_argument("--status", required=True, choices=["blocked", "abandoned", "accepted"])
    c.add_argument("--note", required=True)
    c = cmd("merge", cmd_merge, dry=True)
    c.add_argument("--phase", required=True)
    c.add_argument("--accept-unmerged", action="store_true")
    c.add_argument("--keep-worktrees", action="store_true",
                   help="skip cleanup of the merged features")
    c = cmd("cleanup", cmd_cleanup, dry=True)
    c.add_argument("--feature")
    c.add_argument("--force", action="store_true",
                   help="also remove abandoned features (discards their worktree)")
    cmd("status", cmd_status)
    cmd("report", cmd_report).add_argument("--print", action="store_true")

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
