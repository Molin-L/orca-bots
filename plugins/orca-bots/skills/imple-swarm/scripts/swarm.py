#!/usr/bin/env python3
"""imple-swarm: role config, Orca task graph, role launcher, review loop.

Stdlib only (Python 3.9+). The coordinator (the session running the skill)
drives this; roles call `gap` and `review`. Subcommands:

  config init|show|argv ROLE    per-role harness config
  start --request TEXT          open a coordinator session in Orca
  doctor                        check orca, harness CLIs, Orca skills
  delivery-scan                 where this repo delivers work: default branch,
                                release-train branches, written conventions
  init --epic SLUG --target B --deliver pr|merge|branch
                                epic branch + worktree off the target, Orca Run
  plan-check --epic SLUG        validate plan.json, print parallel groups
  gate --epic SLUG              Orca approval checkpoint + decision gate
  approve --epic SLUG           resolve the gate, build the task graph from the plan
  ready --epic SLUG             features whose implement task is ready
  launch ROLE --epic SLUG ...   start planner | implementor | reviewer
                                (reviewer --again: replace a lost reviewer, or
                                review the same commit once more)
  rework --epic --feature       send the last review's findings to the implementor
                                (--drop N --why: strike an over-design finding;
                                --direction FILE: add the coordinator's direction)
  attention --epic SLUG         features running long or failing repeatedly; also
                                releases reviewers whose round is recorded
  steer --epic --feature --file the coordinator's direction to a struggling
                                implementor (how to build it, within the plan)
  review --epic --feature       record one review round (reviewer calls this;
                                each launched round is recorded exactly once)
  gap --epic --feature ...      record a plan-vs-environment gap
  designs --epic [--pending]    agent-added designs the reviewers found
  design --epic --feature --id  record the user's keep | change | remove answer
  feature-status ...            set blocked / abandoned / accepted by hand
  merge --epic --phase P        merge passed features, run the project check on
                                the combined epic branch, unblock the next phase,
                                then clean up the merged features
  health --epic SLUG            target drift and overlap with other active swarms
  deliver --epic SLUG           deliver the epic branch as decided at init
                                (open the PR/MR, merge into the target, or leave it)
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
SELF_ROLE = "coordinator"                               # the session the user talks to
CONFIG_ROLES = (SELF_ROLE,) + ROLES                     # SELF_ROLE: `start`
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
# pi extensions every pi role needs (structured questions to the user), and
# where pi auto-loads global extensions. Sources: plugins/orca-bots/pi-extensions.
REQUIRED_PI_EXTENSIONS = ("question", "questionnaire")
PI_EXTENSIONS_HOME = Path.home() / ".pi" / "agent" / "extensions"
REPO_PI_EXTENSIONS = Path(__file__).resolve().parents[3] / "pi-extensions"
VERDICTS = ("pass", "changes_requested", "fail")
# Agent-added design: behaviour the plan/ADR did not decide. `decision` blocks
# its feature until the user answers; `supplement` is reported. Both are
# recorded in the ADR when the phase merges.
DESIGN_KINDS = ("state_machine", "fallback", "choice", "other")
DESIGN_CLASSES = ("decision", "supplement")
DESIGN_ANSWERS = ("keep", "change", "remove")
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
               "auto_trust_swarm_folders": True,
               # `attention` flags a feature running longer than its plan
               # estimate_min (else this), or with this many failed reviews.
               "expected_feature_min": 60, "attention_after_failed_reviews": 2},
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
    if "pi" in harnesses:
        passed = " ".join(x for r in CONFIG_ROLES
                          if role_settings(cfg, r)["harness"] == "pi"
                          for x in start_args(role_settings(cfg, r)))
        src = (REPO_PI_EXTENSIONS if REPO_PI_EXTENSIONS.is_dir()
               else "<orca-bots checkout>/plugins/orca-bots/pi-extensions")
        for ext in REQUIRED_PI_EXTENSIONS:
            home = PI_EXTENSIONS_HOME / f"{ext}.ts"
            line(home.exists() or f"/{ext}.ts" in passed,
                 f"pi: extension `{ext}` ({home})",
                 f"ln -s {src}/{ext}.ts {PI_EXTENSIONS_HOME}/")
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
    """Open the user's session (coordinator or lead) in Orca with the
    configured harness."""
    req = a.request
    if req.startswith("@"):
        req = Path(req[1:]).read_text()
    s = role_settings(load_config(), SELF_ROLE)
    prompt = (f"Use the {PROFILE} skill: you are the {SELF_ROLE}. "
              f"Request:\n\n{req.strip()}")
    if s.get("surface", "chat") == "chat":
        argv = launch_desc(s)
        res = orca(["agent", "launch", *chat_args(s), "--surface", "chat",
                    "--worktree", a.worktree, "--prompt", prompt, "--focus"], a.dry_run)
    else:
        argv = shlex.join(harness_argv(s, prompt))
        res = orca(["terminal", "create", "--worktree", a.worktree, "--title",
                    f"{PROFILE}: {SELF_ROLE}", "--command", argv, "--focus"], a.dry_run)
    print(json.dumps({SELF_ROLE: s, "launch": argv, "dry_run": a.dry_run,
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


# ---------------------------------------------------------------- delivery
# Where the work lands is decided once, with the user, before anything is
# built: the target branch (often a release train, not the default branch),
# the base it starts from, and how it is delivered. The swarm only ever
# commits to its own epic branch; `deliver` is the one step that touches the
# target.

DELIVER_METHODS = ("pr", "merge", "branch")
TRAIN_RE = re.compile(
    r"^(release|releases|rc|train|pre-?release|hotfix|maint(enance)?)[/_-]"
    r"|^(develop|development|dev|next|staging|canary|beta|alpha|integration|trunk)$"
    r"|^v?\d+\.\d+(\.(x|\d+))?(-\w+)?$", re.I)
CONVENTION_FILES = ("CONTRIBUTING.md", "CLAUDE.md", "AGENTS.md", "README.md",
                    "RELEASING.md", "RELEASE.md", "docs/RELEASE.md",
                    "docs/releasing.md", "docs/contributing.md",
                    ".github/pull_request_template.md", ".gitlab-ci.yml")
CONVENTION_RE = re.compile(
    r"release[ -]train|pre-?release|target branch|base branch|branch (off|from)"
    r"|merge (in)?to|merge request|pull request|\bdevelop\b|release/|rc/|main branch",
    re.I)


def repo_facts(cwd, fetch=True):
    remotes = (git("remote", cwd=cwd) or "").split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else None)
    if remote and fetch:
        git("fetch", "--prune", "--quiet", remote, cwd=cwd)
    default = ""
    if remote:
        ref = git("symbolic-ref", "--short", "-q", f"refs/remotes/{remote}/HEAD", cwd=cwd)
        default = ref.split("/", 1)[1] if "/" in ref else ""
    if not default:
        default = next((b for b in ("main", "master", "trunk")
                        if git("rev-parse", "-q", "--verify", f"refs/heads/{b}", cwd=cwd)), "")
    url = git("remote", "get-url", remote, cwd=cwd) if remote else ""
    top = git("rev-parse", "--show-toplevel", cwd=cwd) or cwd
    forge = ("github" if "github" in url else
             "gitlab" if "gitlab" in url or (Path(top) / ".gitlab-ci.yml").exists()
             else "unknown")
    refs = [x.split("|") for x in (git(
        "for-each-ref", "--sort=-committerdate",
        "--format=%(refname:short)|%(committerdate:short)|%(committerdate:unix)",
        *([f"refs/remotes/{remote}"] if remote else []), "refs/heads", cwd=cwd) or "").splitlines()]
    seen, branches = set(), []
    def newest(r):  # by commit time, then by version numbers in the name
        return (int(r[2] or 0), [int(n) for n in re.findall(r"\d+", r[0])])
    for name, date, _ in sorted((r for r in refs if len(r) == 3), key=newest, reverse=True):
        short = name.split("/", 1)[1] if remote and name.startswith(remote + "/") else name
        if short in seen or short == "HEAD" or name == remote:
            continue
        seen.add(short)
        branches.append({"branch": short, "last_commit": date,
                         "remote": name.startswith(f"{remote}/") if remote else False})
    trains = [b for b in branches if TRAIN_RE.search(b["branch"])]
    notes = []
    files = list(CONVENTION_FILES) + [str(x.relative_to(top)) for x in
                                      sorted((Path(top) / ".github" / "workflows").glob("*.y*ml"))]
    for rel in files:
        fp = Path(top) / rel
        if not fp.is_file():
            continue
        for i, line in enumerate(fp.read_text(errors="replace").splitlines(), 1):
            if CONVENTION_RE.search(line) and len(notes) < 40:
                notes.append(f"{rel}:{i}: {line.strip()[:160]}")
    return {"workspace": top, "current_branch": git("symbolic-ref", "--short", "-q", "HEAD", cwd=cwd),
            "remote": remote, "remote_url": url, "forge": forge,
            "default_branch": default, "train_branches": trains[:15],
            "recent_branches": [b for b in branches if b not in trains][:10],
            "conventions": notes,
            "repo": git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd)}


def cmd_delivery_scan(a):
    f = repo_facts(os.getcwd(), fetch=not a.no_fetch)
    if a.json:
        print(json.dumps(f, indent=2))
        return
    print(f"repo {f['workspace']} · remote {f['remote'] or '-'} ({f['forge']}) · "
          f"default branch {f['default_branch'] or '?'} · you are on {f['current_branch'] or 'detached HEAD'}")
    print("release-train / integration branches (newest first):")
    for b in f["train_branches"] or [{"branch": "(none found)", "last_commit": ""}]:
        print(f"  {b['branch']:<32} {b['last_commit']}")
    print("other recent branches:")
    for b in f["recent_branches"]:
        print(f"  {b['branch']:<32} {b['last_commit']}")
    print("written conventions (lines that mention branches or delivery):")
    for n in f["conventions"] or ["  (none found)"]:
        print(f"  {n}")


def add_delivery_args(c):
    c.add_argument("--target", help="branch the work is finally delivered to "
                   "(e.g. the current release train); decided with the user")
    c.add_argument("--deliver", choices=DELIVER_METHODS,
                   help="pr: push the epic branch and open a PR/MR to --target; "
                        "merge: merge into --target locally; branch: leave the epic branch")
    c.add_argument("--base", help="ref the epic branch starts from (default: the "
                   "remote tip of --target)")
    c.add_argument("--epic-branch", help="default: swarm/<epic>")
    c.add_argument("--allow-default-target", action="store_true",
                   help="the user chose to deliver to the default branch although "
                        "release-train branches exist, or chose `merge` into it")


def decide_delivery(a, facts):
    if not a.target or not a.deliver:
        die("init needs --target and --deliver. Run `delivery-scan`, propose where "
            "the work should land, and ask the user before init (see SKILL.md)")
    remote, default = facts["remote"], facts["default_branch"]
    trains = [b["branch"] for b in facts["train_branches"]]
    if a.target == default and not a.allow_default_target and (trains or a.deliver == "merge"):
        why = (f"this repo has release-train/integration branches ({', '.join(trains[:6])})"
               if trains else "`merge` would write straight into it")
        die(f"--target {a.target} is the default branch, but {why}. Deliver to the "
            "branch the repo's conventions name, or pass --allow-default-target once "
            "the user has chosen the default branch")
    epic_branch = a.epic_branch or f"swarm/{a.epic}"
    if epic_branch in (a.target, default):
        die(f"the epic branch must be its own branch, not {epic_branch}")
    has_remote_target = bool(remote and git("rev-parse", "-q", "--verify",
                                            f"refs/remotes/{remote}/{a.target}"))
    if not has_remote_target and not git("rev-parse", "-q", "--verify",
                                         f"refs/heads/{a.target}"):
        die(f"target branch {a.target} exists neither locally nor on {remote}")
    base = a.base or (f"{remote}/{a.target}" if has_remote_target else a.target)
    if not git("rev-parse", "-q", "--verify", base + "^{commit}"):
        die(f"base {base} is not a commit")
    if a.deliver == "pr" and facts["forge"] == "unknown":
        print(f"warning: forge of {facts['remote_url'] or 'this repo'} is unknown; "
              "`deliver` will push the branch but cannot open the PR/MR itself",
              file=sys.stderr)
    return {"target": a.target, "method": a.deliver, "base": base,
            "base_commit": git("rev-parse", base), "epic_branch": epic_branch,
            "remote": remote, "forge": facts["forge"], "default_branch": default,
            "train_branches": trains, "decided": now()}


def create_epic_worktree(a, dl):
    """The epic gets its own Orca worktree on its own branch, so the user's
    checkout (often on main) is never written to."""
    if git("rev-parse", "-q", "--verify", f"refs/heads/{dl['epic_branch']}"):
        die(f"branch {dl['epic_branch']} already exists; pick --epic-branch or remove it")
    res = orca(["worktree", "create", "--name", a.epic, "--base-branch", dl["base"],
                "--branch", dl["epic_branch"]], a.dry_run)
    path = find_key(res, "path") or (f"<worktree:{a.epic}>" if a.dry_run else None)
    if not path:
        die("worktree create returned no path")
    if not a.dry_run:
        got = git("symbolic-ref", "--short", "-q", "HEAD", cwd=path)
        if got != dl["epic_branch"]:
            die(f"epic worktree {path} is on {got}, expected {dl['epic_branch']}")
    return path


# ---------------------------------------------------------------- user context
# What the user already said, so no worker asks it again. One file per run;
# a run started from another swarm's run inherits that run's file.

CONTEXT_TEMPLATE = Path(__file__).resolve().parent.parent / "references" / "context-template.md"


def context_path(epic):
    return state_dir(epic) / "context.md"


def ensure_context(epic, title, inherit=None):
    p = context_path(epic)
    if p.exists():
        return p
    if inherit and Path(inherit).exists():
        p.write_text(Path(inherit).read_text().rstrip() + f"\n\nCarried over to `{epic}`. "
                     "Add what the user says in this run below, numbering on.\n")
    else:
        p.write_text(CONTEXT_TEMPLATE.read_text().replace("{{TITLE}}", title or epic)
                     .replace("{{EPIC}}", epic))
    return p


def require_context(epic, before):
    p = context_path(epic)
    t = p.read_text() if p.exists() else ""
    if '- C1: "…"' in t or not re.search(r"^- C\d+:", t, re.M):
        die(f"write the user context first: {p} needs the user's need, and every "
            "answer, constraint and preference they already gave, as `- C<n>:` "
            f"entries, before {before}. Workers read it so they do not ask again")


def context_lines(epic, also="the plan and ADR"):
    p = context_path(epic)
    if not p.exists():  # runs started before the context file existed
        return ""
    return (f"User context: `{p}`. **Read it first**, with {also}. Whatever "
            "they settle is settled: do not ask about it again, and do not raise "
            "it as an open question. If what you find contradicts a settled "
            "entry, report that with evidence and cite the entry (`C<n>`).\n\n")


def cmd_init(a):
    d = state_dir(a.epic, must_exist=False)
    if (d / "epic.json").exists():
        print(f"exists: {d}")
        return
    plan, pe = None, None
    if getattr(a, "from_plan_swarm", None):
        src = PLAN_SWARM_STATE / a.from_plan_swarm
        pe = read_json(src / "epic.json")
        if pe.get("phase") != "handed_off":
            die(f"plan-swarm {a.from_plan_swarm} is {pe.get('phase')}; it must finish "
                "with `handoff` first")
        if not pe.get("delivery"):
            die(f"plan-swarm {a.from_plan_swarm} has no delivery decision (it predates "
                "it); re-run its init with --target/--deliver")
        a.plan = str(src / "imple-plan.json")
    if getattr(a, "plan", None):  # a plan handed over by plan-swarm
        plan = read_json(a.plan)
        errors, _, _ = check_plan(plan)
        if errors:
            die("handed-over plan fails plan-check: " + "; ".join(errors))
    if pe:  # same epic branch and worktree as the plan; the ADR is already on it
        dl, ws, repo = pe["delivery"], pe["workspace"], pe.get("repo")
        if not a.dry_run and git("symbolic-ref", "--short", "-q", "HEAD", cwd=ws) != dl["epic_branch"]:
            die(f"plan-swarm worktree {ws} is not on {dl['epic_branch']}")
        print(f"delivery from plan-swarm: {dl['epic_branch']} -> {dl['target']} "
              f"({dl['method']})", file=sys.stderr)
    else:
        facts = repo_facts(os.getcwd())
        dl, repo = decide_delivery(a, facts), facts["repo"]
        ws = create_epic_worktree(a, dl)
    res = orca(["orchestration", "run-create", "--objective",
                f"{PROFILE} {a.epic}: {a.title or a.epic}"], a.dry_run)
    write_json(d / "epic.json", {
        "epic": a.epic, "title": a.title or a.epic, "created": now(),
        "workspace": ws, "repo": repo, "branch": dl["epic_branch"],
        "base_commit": (git("rev-parse", "HEAD", cwd=ws) or dl["base_commit"]),
        "delivery": dl, "adr": (pe or {}).get("adr"),
        "run": extract_id(res, "run", a.dry_run, "<run-id>"),
        "config": load_config(),
        "plan_source": getattr(a, "from_plan_swarm", None) and
        f"plan-swarm:{a.from_plan_swarm}",
    })
    for sub in ("features", "briefs"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    ctx = ensure_context(a.epic, a.title, pe and PLAN_SWARM_STATE / a.from_plan_swarm
                         / "context.md")
    print(f"user context: {ctx}"
          + (" (carried over from plan-swarm)" if pe and "Carried over" in ctx.read_text()
             else " (fill it in before the first worker starts)"), file=sys.stderr)
    if plan is not None:
        write_json(d / "plan.json", plan)
        md = Path(a.plan).with_suffix(".md")
        if md.exists():
            (d / "plan.md").write_text(md.read_text())
        print(f"plan handed over from {a.plan}; skip the planner and go to the gate",
              file=sys.stderr)
    print(d)
    print(f"epic branch {dl['epic_branch']} in {ws}, from {dl['base']}; delivers to "
          f"{dl['target']} by {dl['method']}")


def cmd_plans(a):
    """Finished plan-swarm runs (accepted ADR + plan) for this repo."""
    ws = git("rev-parse", "--show-toplevel") or os.getcwd()
    repo = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    rows = []
    for d in sorted(PLAN_SWARM_STATE.glob("*/epic.json")) if PLAN_SWARM_STATE.exists() else []:
        e = read_json(d)
        here = (e.get("repo") == repo) if e.get("repo") else e.get("workspace") == ws
        if e.get("phase") != "handed_off" or (not a.all and not here):
            continue
        rows.append(e)
        print(f"{e['epic']:<24} {e.get('title', ''):<40} ADR {e.get('adr')} · "
              f"branch {e.get('branch')} -> {(e.get('delivery') or {}).get('target', '?')} · "
              f"handed off {e.get('handed_off', '')[:16]}")
    if not rows:
        print("no finished plan-swarm plans" + ("" if a.all else f" for {ws}"))


def use_profile(name, launch_roles, default_config, role_dir, script,
                self_role="coordinator"):
    """Run this launcher for another swarm (plan-swarm, research-swarm): its
    own config file, state root, roles and briefs; same Orca launch, trust
    and cleanup code. self_role names the session the user talks to."""
    global PROFILE, ROLES, CONFIG_ROLES, DEFAULT_CONFIG, ROLE_DIR, SCRIPT
    global CONFIG_FILE, STATE_ROOT, SELF_ROLE
    PROFILE, ROLES, SELF_ROLE = name, tuple(launch_roles), self_role
    CONFIG_ROLES = (SELF_ROLE,) + ROLES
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
            est = f.get("estimate_min")
            if est is not None and not (isinstance(est, int) and est > 0):
                errors.append(f"feature {fid}: estimate_min must be a positive integer")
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


def feature_assignment(plan, fid, epic):
    return context_lines(epic) + _feature_assignment(plan, fid)


def _feature_assignment(plan, fid):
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
    require_context(a.epic, "the plan gate")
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
                render("implementor", a.epic, f["id"], feature_assignment(plan, f["id"], a.epic)),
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
        require_context(a.epic, "the planner starts")
        brief = write_brief(a.epic, "planner", render(
            "planner", a.epic, None, context_lines(a.epic, "the repo's ADRs and docs") + extra))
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
            save_feature(a.epic, a.feature, state="implementing", started=now(), worktree=path,
                         branch=branch, base_commit=base, implementor=out["dispatch"],
                         implementor_harness=out["harness"])
        print(json.dumps(out, indent=2))
        return

    # reviewer
    relaunch = f.get("state") == "reviewing" and a.again
    if f.get("state") == "reviewing" and not a.again:
        die(f"{a.feature} already has a reviewer on round {f.get('review_round')}; wait "
            "for it. If that worker is lost, replace it with --again")
    if f.get("state") not in ("implementing", "rework") and not relaunch:
        die(f"{a.feature} is {f.get('state')}; a review follows an implementor "
            "report (implementing or rework)")
    done = reviews_of(a.epic, a.feature)
    rnd = len(done) + 1
    last_head = done[-1].get("head") if done else None
    head = git("rev-parse", "HEAD", cwd=f["worktree"]) or None
    if last_head and head == last_head and not a.again:
        die(f"{a.feature} has no commit since review round {rnd - 1} ({last_head[:8]}); "
            "another round would judge the same code. Check that the implementor "
            "committed. If it disputes a finding instead, put its argument in a file "
            "and launch with --again --spec-file FILE")
    maxr = max_rounds(f)
    if rnd > maxr:
        die(f"{a.feature} already used {maxr} review rounds")
    known = load_designs(a.epic, a.feature).values()
    known_txt = "\n".join(
        f"- {x['id']} [{x['class']}/{x['kind']}] {x['status']}"
        f"{' (' + x['answer'] + ': ' + x.get('note', '') + ')' if x.get('answer') else ''}"
        f": {x['summary']} ({x['where']})" for x in known) or "- none"
    declared = fdir(a.epic, a.feature) / "declared-designs.json"
    prior = "\n".join(f"- {p}" for p in sorted(
        str(x) for x in fdir(a.epic, a.feature).glob("review-[0-9]*.json"))) or "- none"
    assignment = (feature_assignment(plan, a.feature, a.epic) +
                  f"\nReview round **{rnd} of {maxr}**.\n\n"
                  f"Worktree: `{f['worktree']}` · branch `{f['branch']}` · "
                  f"base commit `{f['base_commit']}`\n\n"
                  f"Review `git diff {f['base_commit']}...HEAD` in that worktree.\n\n"
                  f"Earlier rounds:\n{prior}\n\n"
                  + (f"Changes since round {rnd - 1}: `git diff {last_head}..HEAD`. "
                     "Follow \"Round 2 and later\" in your role.\n\n"
                     if last_head else "") +
                  f"Agent-added designs already recorded (refer to them by id; do not "
                  f"report them again as new):\n{known_txt}\n\n"
                  f"The implementor's declared designs: `{declared}`"
                  f"{'' if declared.exists() else ' (missing: the implementor declared none)'}"
                  f"{steers_text(a.epic, a.feature)}"
                  f"\n\n{extra}")
    brief = write_brief(a.epic, f"review-{a.feature}-r{rnd}",
                        render("reviewer", a.epic, a.feature, assignment)
                        .replace("{{ROUND}}", str(rnd)))
    if relaunch:  # fence the lost one, so only one reviewer works on this round
        for l in launches_for(a.epic, f"{a.epic}/{a.feature}: review {rnd}")[-1:]:
            orca(["orchestration", "worker-stop", "--dispatch", l["dispatch"]],
                 a.dry_run, allow_fail=True)
    release_reviewers(a.epic, a.feature, a.dry_run)
    out = start_role("reviewer", a.epic, f"{a.epic}/{a.feature}: review {rnd}",
                     f"path:{f['worktree']}", a.dry_run, spec_file=brief,
                     parent=f.get("task"))
    if not a.dry_run:
        save_feature(a.epic, a.feature, state="reviewing", review_round=rnd,
                     reviewer_harness=out["harness"])
    print(json.dumps(out, indent=2))


# ---------------------------------------------------------------- loop

def load_designs(epic, feature):
    return read_json(fdir(epic, feature) / "designs.json", default={"items": {}})["items"]


def save_designs(epic, feature, items):
    write_json(fdir(epic, feature) / "designs.json", {"items": items})


def pending_decisions(epic, feature):
    return [x for x in load_designs(epic, feature).values() if x["status"] == "pending"]


FINDING_BASES = ("plan", "fact")


def check_grounded(findings, gaps):
    """A finding stands on the plan or on a fact; an opinion is not a finding."""
    errs = []
    for i, x in enumerate(findings):
        tag = f"findings[{i}]"
        if x.get("basis") not in FINDING_BASES:
            errs.append(f"{tag}: basis must be one of {FINDING_BASES}; a finding "
                        "that is neither a plan violation nor a demonstrated fault is "
                        "not a finding (drop it)")
        elif x["basis"] == "plan" and not x.get("plan_ref"):
            errs.append(f"{tag}: basis plan needs the plan_ref it violates")
        elif x["basis"] == "fact" and not x.get("evidence"):
            errs.append(f"{tag}: basis fact needs evidence (failing command and its "
                        "output, or a reproduction)")
    if not isinstance(gaps, list):
        return errs + ["plan_gaps must be a list"]
    for i, g in enumerate(gaps):
        if not isinstance(g, dict) or not g.get("plan_ref") or not g.get("evidence"):
            errs.append(f"plan_gaps[{i}]: needs plan_ref, plan_says and evidence; a "
                        "plan gap is a fact that the plan cannot meet its acceptance, "
                        "not a design opinion")
    return errs


def fmt_gap(g):
    if not isinstance(g, dict):
        return str(g)
    return (f"{g.get('plan_ref')}: plan says “{g.get('plan_says', '')}”; "
            f"evidence: {g.get('evidence')}")


def check_designs(items, known):
    errs = []
    if not isinstance(items, list):
        return ["agent_designs must be a list (use [] when there are none)"]
    for i, x in enumerate(items):
        tag = f"agent_designs[{i}]"
        if x.get("id") and x["id"] in known:
            k = known[x["id"]]
            if k["status"] == "change" and not x.get("summary"):
                errs.append(f"{tag}: {x['id']} was changed by the user; describe it as "
                            "built now (summary, where, and states/transitions for a "
                            "state machine)")
            continue  # a design an earlier round already reported
        if x.get("id"):
            errs.append(f"{tag}: id {x['id']} is not a known design; omit id for a new one")
        if x.get("kind") not in DESIGN_KINDS:
            errs.append(f"{tag}: kind must be one of {DESIGN_KINDS}")
        if x.get("class") not in DESIGN_CLASSES:
            errs.append(f"{tag}: class must be one of {DESIGN_CLASSES}")
        for k in ("summary", "where", "why"):
            if not x.get(k):
                errs.append(f"{tag}: {k} is required")
        if x.get("class") == "decision" and not x.get("traces_to"):
            errs.append(f"{tag}: a decision must trace to the plan task or ADR section "
                        "that needed it; behaviour the plan does not need is "
                        "over-design: report it as a finding to remove, not a decision")
        if x.get("kind") == "state_machine":
            tr = x.get("transitions")
            if not x.get("states") or not isinstance(tr, list) or not tr or not all(
                    isinstance(y, dict) and {"from", "on", "to"} <= set(y) for y in tr):
                errs.append(f"{tag}: a state_machine needs states and transitions "
                            "[{from, on, to}]")
    return errs


def record_designs(epic, feature, items, rnd):
    known = load_designs(epic, feature)
    new = []
    for x in items:
        if x.get("id") in known:
            k = known[x["id"]]
            if k["status"] in ("change", "remove") and x.get("summary"):
                k["as_built"] = {f: x.get(f) for f in
                                 ("summary", "where", "states", "transitions")}
                k["as_built"]["round"] = rnd
            continue
        did = f"D{len(known) + 1}"
        known[did] = {
            "id": did, "feature": feature, "round": rnd, "kind": x["kind"],
            "class": x["class"], "summary": x["summary"], "where": x["where"],
            "why": x["why"], "traces_to": x.get("traces_to"),
            "declared": bool(x.get("declared")),
            "states": x.get("states"), "transitions": x.get("transitions"),
            "question": x.get("question"), "options": x.get("options"),
            "settled_by": x.get("settled_by"),
            "status": "pending" if x["class"] == "decision" else "noted"}
        new.append(did)
    save_designs(epic, feature, known)
    return new


def cmd_review(a):
    fd = fdir(a.epic, a.feature)
    f = load_feature(a.epic, a.feature)
    rnd = len(reviews_of(a.epic, a.feature)) + 1
    # One launched round is recorded once. Anything else is a reviewer that kept
    # going: it would use up a round, or overturn a verdict already acted on.
    if f.get("state") != "reviewing" or (a.round and a.round != rnd):
        die(f"not recorded: {f'round {a.round} of ' if a.round else ''}{a.feature} is not "
            f"open for review (the feature is {f.get('state')}, {rnd - 1} round(s) "
            "recorded). If you already recorded your review, your work is finished: "
            "send worker_done if you have not, and stop. A later round gets a new "
            "reviewer")
    rec = read_json(a.file)
    errs = []
    if rec.get("verdict") not in VERDICTS:
        errs.append(f"verdict must be one of {VERDICTS}")
    if not isinstance(rec.get("findings"), list):
        errs.append("findings must be a list")
    elif rec.get("verdict") == "pass" and any(
            x.get("severity") in ("blocker", "major") for x in rec["findings"]):
        errs.append("a pass verdict cannot carry blocker or major findings")
    else:
        errs += check_grounded(rec["findings"], rec.get("plan_gaps") or [])
    if not rec.get("summary"):
        errs.append("summary is required")
    if "agent_designs" not in rec:
        errs.append("agent_designs is required (use [] when there are none)")
    else:
        errs += check_designs(rec["agent_designs"], load_designs(a.epic, a.feature))
    if errs:
        die("; ".join(errs))
    maxr = max_rounds(f)
    if rnd > maxr:
        die(f"{a.feature} already has {maxr} review rounds")
    rec.update({"feature": a.feature, "round": rnd, "recorded": now(),
                "reviewer": f.get("reviewer_harness"),
                "head": git("rev-parse", "HEAD", cwd=f.get("worktree")) or None})
    write_json(fd / f"review-{rnd}.json", rec)
    new = record_designs(a.epic, a.feature, rec["agent_designs"], rnd)
    pending = pending_decisions(a.epic, a.feature)
    if new:
        print(f"agent-added designs: {', '.join(new)} "
              f"({len(pending)} decision(s) waiting for the user)")
    if rec["verdict"] == "pass" and pending:
        state, nxt = "awaiting_decision", (
            "ask the user about each pending decision (`designs --pending`), then "
            "record each answer with `design`")
    elif rec["verdict"] == "pass":
        state, nxt = "passed", "merge it at the end of its phase"
    elif rec["verdict"] == "fail" or rnd >= maxr:
        state, nxt = "review_failed", "ask the user: re-plan, accept as-is, or drop"
    else:
        state, nxt = "changes_requested", f"run `rework`; {maxr - rnd} round(s) left"
        if pending:
            nxt = ("ask the user about the pending decisions first, so the rework "
                   "carries their answers; then " + nxt)
    save_feature(a.epic, a.feature, state=state)
    print(f"round {rnd}/{maxr}: {rec['verdict']} -> {state}. coordinator next: {nxt}")
    print("reviewer: round recorded. Send worker_done now, then stop; do not review again")


def cmd_designs(a):
    plan = load_plan(a.epic)
    rows = 0
    for ph in plan["phases"]:
        for f in ph["features"]:
            for x in load_designs(a.epic, f["id"]).values():
                if a.pending and x["status"] != "pending":
                    continue
                rows += 1
                print(f"{f['id']}.{x['id']} [{x['class']}/{x['kind']}] {x['status']}: "
                      f"{x['summary']} ({x['where']})")
                print(f"    why {x['class']}: {x['why']}; traces to: "
                      f"{x.get('traces_to') or 'nothing in the plan or ADR'}"
                      + ("" if x.get("declared") else "; NOT declared by the implementor"))
                if x.get("transitions"):
                    for y in x["transitions"]:
                        print(f"    {y['from']} --{y['on']}--> {y['to']}")
                if x["status"] == "pending" and x.get("settled_by"):
                    print(f"    settled by the user context: {x['settled_by']} (record it "
                          "with `design`, do not ask)")
                elif x["status"] == "pending" and x.get("question"):
                    print(f"    ask: {x['question']}  options: "
                          f"{', '.join(x.get('options') or DESIGN_ANSWERS)}")
                if x.get("answer"):
                    print(f"    user: {x['answer']}: {x.get('note', '')}")
    if not rows:
        print("no pending decisions" if a.pending else "no agent-added designs found")


def cmd_design(a):
    """Record the user's answer to one agent-added design decision."""
    items = load_designs(a.epic, a.feature)
    x = items.get(a.id)
    if not x:
        die(f"{a.feature} has no design {a.id}; see `designs --epic {a.epic}`")
    if x["status"] not in ("pending", "noted") and not a.force:
        die(f"{a.feature}.{a.id} is already answered ({x['status']}); --force to change")
    x.update(status={"keep": "kept", "change": "change", "remove": "remove"}[a.answer],
             answer=a.answer, note=a.note, answered=now())
    save_designs(a.epic, a.feature, items)
    f = load_feature(a.epic, a.feature)
    st = f.get("state")
    left = pending_decisions(a.epic, a.feature)
    redo = [y for y in items.values() if y["status"] in ("change", "remove")
            and not y.get("sent")]
    if redo and st in ("awaiting_decision", "passed"):
        save_feature(a.epic, a.feature, state="changes_requested",
                     design_reworks=f.get("design_reworks", 0) + 1)
        nxt = "run `rework`: the implementor gets the user's direction"
    elif not left and st == "awaiting_decision":
        save_feature(a.epic, a.feature, state="passed")
        nxt = "every decision kept: it passes and merges with its phase"
    else:
        nxt = (f"{len(left)} decision(s) still pending" if left else
               f"feature is {st}; continue as usual")
    print(f"{a.feature}.{a.id}: {a.answer}. next: {nxt}")


def cmd_rework(a):
    f = load_feature(a.epic, a.feature)
    if f.get("state") != "changes_requested":
        die(f"{a.feature} is {f.get('state')}; rework follows changes_requested")
    if not f.get("implementor"):
        die(f"no implementor dispatch recorded for {a.feature}")
    last = reviews_of(a.epic, a.feature)[-1]
    if pending_decisions(a.epic, a.feature):
        die(f"{a.feature} has design decisions waiting for the user; ask them and "
            "record the answers with `design` first")
    items = load_designs(a.epic, a.feature)
    redo = [y for y in items.values() if y["status"] in ("change", "remove")
            and not y.get("sent")]
    direction = read_direction(a) if a.direction else None
    if a.drop:
        found = last.get("findings") or []
        if not a.why:
            die("--drop needs --why: the plan ref showing the finding asks for more "
                "than the plan")
        bad = [n for n in a.drop if not 1 <= n <= len(found)]
        if bad:
            die(f"no finding number {bad}; round {last['round']} has {len(found)}")
        kept = [x for i, x in enumerate(found, 1) if i not in a.drop]
        dropped = [x for i, x in enumerate(found, 1) if i in a.drop]
        last.setdefault("dropped", []).extend(
            dict(x, dropped_by="coordinator", why=a.why, at=now()) for x in dropped)
        last["findings"] = kept
        print(f"dropped {len(dropped)} over-design finding(s): {a.why}")
        if not redo and not direction and not any(
                x.get("severity") in ("blocker", "major") for x in kept):
            if not a.dry_run:
                write_json(fdir(a.epic, a.feature) / f"review-{last['round']}.json", last)
                save_feature(a.epic, a.feature, state="passed")
            print(f"{a.feature}: no blocker or major finding left -> passed; it merges "
                  "with its phase")
            return
    lines = [f"Review round {last['round']} of feature {a.feature}: "
             f"{last['verdict']}. {last['summary']}", "",
             "Fix every blocker and major finding below, within the plan. Do only "
             "what each finding asks: add no other handling, options, checks or "
             "hardening. Commit, then report done again with worker_done. If a fix "
             "needs an architecture decision, ask instead of deciding.", ""]
    for x in last.get("findings") or []:
        lines.append(f"- [{x.get('severity')}] {x.get('file','')}: {x.get('summary','')}"
                     f" (plan {x.get('plan_ref','-')}"
                     + (f"; evidence: {x['evidence']}" if x.get("evidence") else "")
                     + f"). Fix: {x.get('fix','-')}")
    if redo:
        lines += ["", "The user decided on behaviour you added that the plan did not "
                  "specify. Follow their direction exactly; it is now part of the plan:"]
        for y in redo:
            lines.append(f"- {y['id']} {y['summary']} ({y['where']}): the user chose "
                         f"**{y['answer']}**. Their words: \"{y.get('note', '')}\"")
    if direction:
        lines += ["", *direction_lines(a.epic, a.feature, direction)]
    if last.get("plan_gaps"):
        lines += ["", "Plan gaps the reviewer saw (do not act on these; the "
                  "coordinator handles them):"] + [f"- {fmt_gap(g)}" for g in last["plan_gaps"]]
    body = write_brief(a.epic, f"rework-{a.feature}-r{last['round']}", "\n".join(lines))
    orca(["orchestration", "send", "--to", f"dispatch:{f['implementor']}",
          "--type", "handoff", "--subject", f"{a.feature}: review round "
          f"{last['round']} findings", "--body-file", str(body)], a.dry_run)
    if not a.dry_run:
        if a.drop:  # saved only once the send went through, so a retry sees the same numbers
            write_json(fdir(a.epic, a.feature) / f"review-{last['round']}.json", last)
        save_feature(a.epic, a.feature, state="rework")
        if direction:
            record_steer(a.epic, a.feature, direction, "rework", "changes_requested")
        for y in redo:
            y["sent"] = now()
        save_designs(a.epic, a.feature, items)
    release_reviewers(a.epic, a.feature, a.dry_run)
    print(f"sent {len(last.get('findings') or [])} finding(s) to dispatch "
          f"{f['implementor']}")


# ---------------------------------------------------------------- stepping in

def max_rounds(f):
    """Review rounds a feature may use: the limit, plus free re-reviews after a
    design answer, plus rounds the coordinator granted when it stepped in."""
    return (load_config()["limits"]["max_review_rounds"] + f.get("design_reworks", 0)
            + f.get("steer_rounds", 0))


def load_steers(epic, feature):
    return load_jsonl(fdir(epic, feature) / "steers.jsonl")


def steers_text(epic, feature):
    st = load_steers(epic, feature)
    if not st:
        return ""
    return ("\n\nThe coordinator stepped in and gave the implementor these "
            "directions. They are part of the plan for this feature: review against "
            "them, and cite them as plan_ref `steer-<n>`:\n" + "\n".join(
                f"- steer-{x['n']} ({x['plan_ref']}): {x['file']}" for x in st))


def read_direction(a):
    if not a.plan_ref:
        die("a direction needs --plan-ref: the plan task, acceptance or ADR section "
            "it serves (a direction decides how to build the plan, never what)")
    text = Path(a.direction).read_text().strip()
    if not text:
        die("the direction file is empty")
    return {"text": text, "plan_ref": a.plan_ref, "extra_round": bool(a.extra_round)}


def direction_lines(epic, feature, d):
    n = len(load_steers(epic, feature)) + 1
    return [f"## Coordinator's direction (steer-{n}, serves {d['plan_ref']})", "",
            "The coordinator looked at why this feature is struggling (or at what you "
            "asked advice on) and decided how "
            "to proceed. Follow it: it is part of the plan for this feature now, and "
            "the reviewer checks against it. It decides how to build the plan, not "
            "what: if it seems to change the plan's goal, scope or acceptance, ask "
            "(clarification) instead of guessing.", "", d["text"]]


def record_steer(epic, feature, d, via, state_before, asked=False):
    fd = fdir(epic, feature)
    n = len(load_steers(epic, feature)) + 1
    path = fd / f"steer-{n}.md"
    path.write_text(d["text"] + "\n")
    f = load_feature(epic, feature)
    rec = {"n": n, "at": now(), "via": via, "plan_ref": d["plan_ref"],
           "file": str(path), "state_before": state_before,
           "extra_round": d["extra_round"], "asked": asked,
           "rounds_used": len(reviews_of(epic, feature))}
    with open(fd / "steers.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    if d["extra_round"]:
        save_feature(epic, feature, steer_rounds=f.get("steer_rounds", 0) + 1)
    return n


def deliver_direction(dispatch, subject, body, reply_to, dry):
    """A direction answers the worker's `ask` when reply_to names it (Orca
    wakes the worker with the reply); otherwise it is a new message."""
    if reply_to:
        orca(["orchestration", "reply", "--id", reply_to, "--body-file", str(body)], dry)
    else:
        orca(["orchestration", "send", "--to", f"dispatch:{dispatch}", "--type",
              "handoff", "--subject", subject, "--body-file", str(body)], dry)


def send_steer(epic, log_dir, name, dispatch, subject, text, lines, rec, dry,
               reply_to=None):
    """Send a direction to a running worker and record it in log_dir
    (steer-<n>.md + steers.jsonl). Shared by plan-swarm and research-swarm."""
    log_dir = Path(log_dir)
    n = len(load_jsonl(log_dir / "steers.jsonl")) + 1
    body = write_brief(epic, f"steer-{name}-{n}", "\n".join(lines))
    deliver_direction(dispatch, subject, body, reply_to, dry)
    if not dry:
        path = log_dir / f"steer-{n}.md"
        path.write_text(text + "\n")
        with open(log_dir / "steers.jsonl", "a") as fh:
            fh.write(json.dumps(dict(rec, n=n, at=now(), file=str(path),
                                     asked=bool(reply_to))) + "\n")
    return n


def minutes_since(iso):
    try:
        return (dt.datetime.now().astimezone() - dt.datetime.fromisoformat(iso)
                ).total_seconds() / 60
    except (TypeError, ValueError):
        return None


def attention_reasons(epic, pf, st):
    """Why a feature needs the coordinator to step in; [] when it does not."""
    lim = load_config()["limits"]
    state = st.get("state", "planned")
    if state in ("planned", "passed", "merged", "accepted", "abandoned", "blocked"):
        return []
    why = []
    if state == "review_failed":
        why.append("failed review: no rounds left")
    est = pf.get("estimate_min") or lim["expected_feature_min"]
    took = minutes_since(st.get("started"))
    if took is not None and took > est:
        why.append(f"running {took:.0f} min, expected {est}"
                   f"{'' if pf.get('estimate_min') else ' (default)'}")
    reviews = reviews_of(epic, pf["id"])
    failed = [r for r in reviews if r.get("verdict") != "pass"]
    if len(failed) >= lim["attention_after_failed_reviews"]:
        why.append(f"{len(failed)} failed review rounds")
    if len(reviews) >= 2:
        key = lambda x: (x.get("file") or "", x.get("plan_ref") or "")
        again = {key(x) for x in reviews[-1].get("findings") or []} & \
                {key(x) for x in reviews[-2].get("findings") or []}
        if again:
            why.append("the same finding came back: " + ", ".join(
                f"{f or '?'} (plan {r or '-'})" for f, r in sorted(again)))
    gaps = load_jsonl(fdir(epic, pf["id"]) / "gaps.jsonl")
    if len(gaps) >= 2:
        why.append(f"{len(gaps)} gaps raised")
    steers = load_steers(epic, pf["id"])
    if why and steers:
        why.append(f"already stepped in {len(steers)} time(s); "
                   "the plan itself may be the problem")
    return why


def cmd_attention(a):
    plan = load_plan(a.epic)
    hits, later = 0, []
    for ph in plan["phases"]:
        for pf in ph["features"]:
            st = load_feature(a.epic, pf["id"])
            release_reviewers(a.epic, pf["id"], False)
            why = attention_reasons(a.epic, pf, st)
            if why and st.get("state") == "reviewing":
                # `steer` refuses here, so listing it as work invites a wait loop
                later.append((pf["id"], why))
            elif why:
                hits += 1
                print(f"{pf['id']} ({st.get('state')}): {pf['title']}")
                for w in why:
                    print(f"  - {w}")
    ic = load_jsonl(state_dir(a.epic) / "integration.jsonl")
    if ic and ic[-1].get("result") != "pass":
        hits += 1
        print(f"epic: the last integration check failed (phase {ic[-1].get('phase')})")
    for fid, why in later:
        print(f"{fid} (reviewing): nothing to do until its review is recorded, then "
              f"look at: {'; '.join(why)}")
    if not hits:
        print("nothing needs you to step in now. If nothing else is open, end your turn: "
              "Orca wakes you when a worker reports")


def cmd_steer(a):
    f = load_feature(a.epic, a.feature)
    state = f.get("state")
    if state == "changes_requested":
        die(f"{a.feature} has review findings waiting; send your direction with them: "
            "`rework --direction FILE --plan-ref REF`")
    if state == "reviewing":
        die(f"{a.feature} is being reviewed; step in when the review is recorded")
    if state not in ("implementing", "rework", "review_failed"):
        die(f"{a.feature} is {state}; nothing to steer")
    if state == "review_failed" and not a.extra_round:
        die(f"{a.feature} has no review rounds left; add --extra-round to grant one "
            "with your direction (or ask the user: re-plan, accept, or drop)")
    if not f.get("implementor"):
        die(f"no implementor dispatch recorded for {a.feature}")
    a.direction = a.file
    d = read_direction(a)
    lines = direction_lines(a.epic, a.feature, d)
    if state == "review_failed":
        last = reviews_of(a.epic, a.feature)[-1]
        lines += ["", f"The last review (round {last['round']}) failed: "
                  f"{last.get('summary', '')}. Its open findings:"] + [
            f"- [{x.get('severity')}] {x.get('file', '')}: {x.get('summary', '')}. "
            f"Fix: {x.get('fix', '-')}" for x in last.get("findings") or []]
    lines += ["", "Commit, then report done again with worker_done."]
    n = len(load_steers(a.epic, a.feature)) + 1
    body = write_brief(a.epic, f"steer-{a.feature}-{n}", "\n".join(lines))
    deliver_direction(f["implementor"], f"{a.feature}: coordinator direction", body,
                      a.reply_to, a.dry_run)
    if not a.dry_run:
        record_steer(a.epic, a.feature, d, "steer", state, asked=bool(a.reply_to))
        if state == "review_failed":
            save_feature(a.epic, a.feature, state="rework")
    print(f"{'answered the ask with' if a.reply_to else 'sent'} direction steer-{n} "
          f"to dispatch {f['implementor']}"
          + (" (+1 review round)" if d["extra_round"] else ""))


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
    record_adr(a.epic, ph, a.dry_run)
    integration_check(a, epic, plan, ph)
    in_phase = [f["id"] for f in ph["features"]  # includes merges of an earlier attempt
                if load_feature(a.epic, f["id"]).get("state") == "merged"] or merged
    orca(["orchestration", "task-update", "--id", tasks["merge"][a.phase],
          "--status", "completed", "--result",
          f"merged {', '.join(in_phase) or 'none'}"
          + (f"; left out {', '.join(unsettled)}" if unsettled else ""),
          "--run", epic["run"]], a.dry_run)
    print(f"phase {a.phase} done; the next phase's implement tasks are ready")
    if not a.keep_worktrees:
        for f in ph["features"]:
            if load_feature(a.epic, f["id"]).get("state") == "merged":
                cleanup_feature(a.epic, f["id"], a.dry_run)


def integration_check(a, epic, plan, ph):
    """Features pass review one by one; only the combined branch shows whether
    they work together. The next phase does not start on a broken base."""
    cmd = plan.get("check_command")
    d = state_dir(a.epic)
    if not cmd:
        print("integration check: the plan names no check_command; nothing run")
        return
    if a.skip_check:
        print(f"integration check of phase {ph['id']}: SKIPPED (--skip-check)")
        rec = {"phase": ph["id"], "command": cmd, "result": "skipped", "at": now()}
    else:
        print(f"+ {cmd}   (integration check on {epic['branch']})", file=sys.stderr)
        if a.dry_run:
            return
        r = subprocess.run(cmd, shell=True, cwd=epic["workspace"],
                           capture_output=True, text=True)
        tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-30:])
        rec = {"phase": ph["id"], "command": cmd, "at": now(),
               "head": git("rev-parse", "HEAD", cwd=epic["workspace"]),
               "result": "pass" if r.returncode == 0 else "fail", "tail": tail}
    with open(d / "integration.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    if rec["result"] == "fail":
        die(f"integration check FAILED on the combined epic branch after phase "
            f"{ph['id']} (`{cmd}`, exit {r.returncode}). Each feature passed alone; "
            f"together they do not. The phase stays open and the next phase waits.\n"
            f"{tail}\nFind which features collide, then ask the user: add a fix "
            "feature (relaunch the planner), or go on with --skip-check.", code=1)
    if rec["result"] == "pass":
        print(f"integration check of phase {ph['id']}: pass (`{cmd}`)")


def cmd_health(a):
    """What could hurt the epic from outside: the target moving on, and other
    active swarms touching the same files."""
    d = state_dir(a.epic)
    epic = read_json(d / "epic.json")
    ws, eb = epic["workspace"], epic["branch"]
    dl = epic.get("delivery") or {}
    remote, target = dl.get("remote"), dl.get("target")
    if remote and not a.no_fetch:
        git("fetch", "--quiet", remote, cwd=ws)
    ours = set()
    tref = (f"{remote}/{target}" if remote and git("rev-parse", "-q", "--verify",
            f"refs/remotes/{remote}/{target}", cwd=ws) else target) if target else None
    if tref:
        mb = git("merge-base", eb, tref, cwd=ws)
        ours = set(git("diff", "--name-only", f"{mb}..{eb}", cwd=ws).splitlines())
        behind = int(git("rev-list", "--count", f"{eb}..{tref}", cwd=ws) or 0)
        theirs = set(git("diff", "--name-only", f"{mb}..{tref}", cwd=ws).splitlines())
        both = sorted(ours & theirs)
        print(f"target {tref}: {behind} commit(s) the epic branch does not have"
              + (f"; {len(both)} file(s) changed on both sides" if both else ""))
        for f in both[:20]:
            print(f"  both: {f}")
        if both:
            print("  -> the delivery will likely conflict here; tell the user early")
    else:
        print("target: none recorded (epic created before delivery decisions)")
    repo = epic.get("repo")
    for root, kind in ((STATE_ROOT, "imple-swarm"), (PLAN_SWARM_STATE, "plan-swarm")):
        for ej in sorted(root.glob("*/epic.json")) if root.exists() else []:
            o = read_json(ej)
            if o.get("epic") == a.epic or (repo and o.get("repo") != repo):
                continue
            if (o.get("delivery") or {}).get("done") or not o.get("branch"):
                continue
            ob = o["branch"]
            if not git("rev-parse", "-q", "--verify", f"refs/heads/{ob}", cwd=ws):
                continue
            omb = git("merge-base", ob, tref or eb, cwd=ws)
            touched = set(git("diff", "--name-only", f"{omb}..{ob}", cwd=ws).splitlines())
            both = sorted(ours & touched)
            print(f"{kind} `{o.get('epic')}` on {ob}"
                  + (f" -> {(o.get('delivery') or {}).get('target')}" if o.get("delivery") else "")
                  + f": {len(both)} file(s) in common with this epic")
            for f in both[:20]:
                print(f"  both: {f}")
    runs = load_jsonl(d / "integration.jsonl")
    if runs:
        last = runs[-1]
        print(f"last integration check: phase {last['phase']} {last['result']} "
              f"({last['at'][:16]})")


# ---------------------------------------------------------------- ADR record
# Every agent-added design of a merged feature goes into the epic's ADR, one
# commit per phase on the epic branch. Without an ADR (imple-swarm run
# without plan-swarm), one is created the first time there is something to
# record.

ADR_DIRS = ("docs/adr", "doc/adr", "docs/decisions", "adr", "docs/architecture/decisions")


def find_adr_dir(ws):
    return next((r for r in ADR_DIRS if (Path(ws) / r).is_dir()), "docs/adr")


def next_adr_path(ws, title):
    d = Path(ws) / find_adr_dir(ws)
    d.mkdir(parents=True, exist_ok=True)
    nums = [int(m.group(1)) for x in d.iterdir() if (m := re.match(r"(\d{3,4})-", x.name))]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    return d / f"{num:04d}-{slug}.md", num


def add_to_section(text, heading, block):
    """Append block at the end of `## heading`, creating the section at the end."""
    m = re.search(rf"^## {re.escape(heading)}\s*$", text, re.M)
    if not m:
        return text.rstrip() + f"\n\n## {heading}\n\n{block.strip()}\n"
    nxt = re.search(r"^## ", text[m.end():], re.M)
    end = m.end() + nxt.start() if nxt else len(text)
    head = text[:end].rstrip()
    joint = ("\n" if head.splitlines()[-1].startswith("|") and block.lstrip().startswith("|")
             else "\n\n")  # continue a table instead of starting a new one
    return head + joint + block.strip() + "\n\n" + text[end:].lstrip()


def cell(s):
    return str(s or "-").replace("|", "\\|").replace("\n", " ")


def record_adr(epic_slug, ph, dry):
    d = state_dir(epic_slug)
    epic = read_json(d / "epic.json")
    todo = [(f, x) for f in ph["features"]
            if load_feature(epic_slug, f["id"]).get("state") == "merged"
            for x in load_designs(epic_slug, f["id"]).values() if not x.get("recorded")]
    if not todo:
        return
    ws = epic["workspace"]
    if epic.get("adr"):
        path = Path(ws) / epic["adr"]
    else:
        path, num = next_adr_path(ws, f"implementation behaviours {epic['title']}")
        path.write_text(
            f"# {num:04d}. Implementation behaviours: {epic['title']}\n\n"
            f"- **Status**: Accepted\n- **Date**: {now()[:10]}\n"
            f"- **Implementation run**: imple-swarm `{epic_slug}`\n\n"
            "## Context\n\nThis epic had no ADR. imple-swarm created this one to record "
            "behaviour the implementing agents added that its plan did not specify, and "
            "the user's decision on each.\n\n## Decision log\n\n"
            "| Date | Question | Answer (user's words) | Effect on the ADR |\n"
            "|---|---|---|---|\n\n## Implementation behaviours\n")
        epic["adr"] = str(path.relative_to(ws))
    text = path.read_text()
    rows = ["| ID | Behaviour | Where | Kind | Class | Outcome |", "|---|---|---|---|---|---|"]
    machines, log = [], []
    for f, x in todo:
        outcome = ({"kept": "kept by the user", "change": "changed per the user",
                    "remove": "removed per the user"}.get(x["status"], "noted (supplement)"))
        if x.get("note"):
            outcome += f": \"{x['note']}\""
        built = x.get("as_built") or {}
        if built:
            outcome += f". As built: {built.get('summary')}"
        rows.append(f"| {f['id']}.{x['id']} | {cell(x['summary'])} | "
                    f"`{cell(built.get('where') or x['where'])}` | "
                    f"{x['kind']} | {x['class']} | {cell(outcome)} |")
        sm = built if built.get("transitions") else x
        if sm.get("transitions") and x["status"] != "remove":
            machines += [f"#### {f['id']}.{x['id']} state machine"
                         f"{' (as built after the change)' if sm is built else ''}: "
                         f"{sm.get('summary') or x['summary']}", "",
                         f"States: {', '.join(map(str, sm.get('states') or []))}", "",
                         "| From | Event | To |", "|---|---|---|"] + [
                f"| {cell(y['from'])} | {cell(y['on'])} | {cell(y['to'])} |"
                for y in sm["transitions"]] + [""]
        if x.get("answer"):
            log.append(f"| {x['answered'][:10]} | Agent-added design {f['id']}.{x['id']}: "
                       f"{cell(x['summary'])} | {x['answer']}: {cell(x.get('note'))} | "
                       f"recorded under Implementation behaviours |")
    block = "\n".join([f"### Phase {ph['id']}: {ph.get('title', '')} ({now()[:10]})", "",
                        *rows, "", *machines])
    text = add_to_section(text, "Implementation behaviours", block)
    if log:
        text = add_to_section(text, "Decision log", "\n".join(log)) if re.search(
            r"^## Decision log", text, re.M) else text
    rel = str(path.relative_to(ws))
    print(f"ADR {rel}: recording {len(todo)} agent-added design(s) of phase {ph['id']}")
    if dry:
        return
    path.write_text(text)
    git("add", "--", rel, cwd=ws)
    out, err = git("commit", "-q", "-m", f"docs(adr): record implementation behaviours "
                   f"of {epic_slug} phase {ph['id']}", "--only", "--", rel, cwd=ws, check=True)
    if out is None:
        die(f"ADR commit failed: {err}", code=1)
    sha = git("rev-parse", "HEAD", cwd=ws)
    for f in {f["id"] for f, _ in todo}:
        items = load_designs(epic_slug, f)
        for x in items.values():
            x["recorded"] = sha
        save_designs(epic_slug, f, items)
    write_json(d / "epic.json", epic)
    print(f"committed {sha[:10]} on {epic['branch']}")


# ---------------------------------------------------------------- deliver

def cmd_deliver(a):
    """The only step that touches the target branch, and only the way the
    user chose at init."""
    d = state_dir(a.epic)
    epic, plan = read_json(d / "epic.json"), load_plan(a.epic)
    dl, ws = epic.get("delivery"), epic["workspace"]
    if not dl:
        die("this epic has no delivery decision (created before it); deliver by hand "
            "after asking the user")
    if dl.get("done") and not a.again:
        die(f"already delivered: {json.dumps(dl['done'])}")
    open_ = [f"{f['id']}={load_feature(a.epic, f['id']).get('state', 'planned')}"
             for ph in plan["phases"] for f in ph["features"]
             if load_feature(a.epic, f["id"]).get("state") not in ("merged", "abandoned")]
    if open_ and not a.accept_unmerged:
        die(f"not every feature is merged into the epic branch: {', '.join(open_)}. "
            "Pass --accept-unmerged once the user decided to deliver without them")
    waiting = [f"{f['id']}.{x['id']}" for ph in plan["phases"] for f in ph["features"]
               if load_feature(a.epic, f["id"]).get("state") == "merged"
               for x in load_designs(a.epic, f["id"]).values() if not x.get("recorded")]
    if waiting:
        die(f"agent-added designs not yet in the ADR: {', '.join(waiting)}. They are "
            "recorded when their phase merges; re-run `merge` for that phase")
    if git("status", "--porcelain", cwd=ws) and not a.dry_run:
        die(f"epic workspace {ws} has uncommitted changes")
    eb, target, remote = dl["epic_branch"], dl["target"], dl.get("remote")
    head = git("rev-parse", eb, cwd=ws)
    report = d / "report.md"
    title = f"{epic['title']} ({a.epic})"
    done = {"method": dl["method"], "epic_head": head, "at": now()}

    def run(cmd, cwd=ws):
        print("+ " + shlex.join(cmd), file=sys.stderr)
        if a.dry_run:
            return ""
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f"`{shlex.join(cmd[:3])}` failed:\n{(r.stdout + r.stderr).strip()}", code=1)
        return r.stdout.strip()

    if dl["method"] == "branch":
        print(f"delivered as a branch: {eb} at {head}; nothing pushed or merged")
    elif dl["method"] == "pr":
        if not remote:
            die("no git remote to push to")
        if not report.exists():
            die(f"run `report --epic {a.epic}` first; it becomes the PR/MR description")
        run(["git", "push", "-u", remote, eb])
        if dl["forge"] == "github":
            url = run(["gh", "pr", "create", "--base", target, "--head", eb,
                       "--title", title, "--body-file", str(report)])
        elif dl["forge"] == "gitlab":
            url = run(["glab", "mr", "create", "--source-branch", eb, "--target-branch",
                       target, "--title", title, "--description", report.read_text(),
                       "--yes"])
        else:
            url = ""
            print(f"pushed {eb}; this forge is unknown, so open the PR/MR to {target} by hand")
        done["url"] = (url.splitlines() or [""])[-1]
        print(f"PR/MR {eb} -> {target}: {done['url'] or '(open it by hand)'}")
    else:  # merge
        wts = git("worktree", "list", "--porcelain", cwd=ws).split("\n\n")
        holder = next((blk.split("\n")[0][9:] for blk in wts
                       if f"branch refs/heads/{target}" in blk), None)
        tmp = None
        if holder:
            if git("status", "--porcelain", cwd=holder) and not a.dry_run:
                die(f"{target} is checked out in {holder} with uncommitted changes")
            where = holder
        else:
            tmp = str(STATE_ROOT / a.epic / "deliver-wt")
            if not git("rev-parse", "-q", "--verify", f"refs/heads/{target}", cwd=ws):
                run(["git", "branch", "--track", target, f"{remote}/{target}"])
            run(["git", "worktree", "add", tmp, target])
            where = tmp
        if remote:
            run(["git", "pull", "--ff-only", remote, target], cwd=where)
        run(["git", "merge", "--no-ff", "--no-edit", "-m",
             f"merge({a.epic}): {epic['title']}", eb], cwd=where)
        done["merge_commit"] = git("rev-parse", "HEAD", cwd=where) if not a.dry_run else "<merge>"
        if a.push:
            run(["git", "push", remote, target], cwd=where)
            done["pushed"] = True
        if tmp:
            run(["git", "worktree", "remove", tmp])
        print(f"merged {eb} into {target} at {done['merge_commit']}"
              + (" and pushed" if a.push else "; not pushed (pass --push once the user says so)"))
    if not a.dry_run:
        dl["done"] = done
        epic["delivery"] = dl
        write_json(d / "epic.json", epic)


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


def release_reviewers(epic, fid, dry):
    """Close reviewer sessions whose round is recorded, so a finished reviewer
    cannot start another. One that has not reported to Orca yet (worker_done) is
    left alone until the next call: closing it early would look like a lost
    worker. Each release is logged, so Orca is asked about a session only once."""
    st = load_feature(epic, fid)
    if st.get("cleaned"):
        return
    log = state_dir(epic) / "releases.jsonl"
    gone = {x["dispatch"] for x in load_jsonl(log)}
    recorded = len(reviews_of(epic, fid))
    for l in launches_for(epic, f"{epic}/{fid}: review "):
        if l["dispatch"] in gone or int(l["title"].rsplit(" ", 1)[1]) > recorded:
            continue
        if dry:
            continue
        w = orca(["orchestration", "worker-show", "--dispatch", l["dispatch"]],
                 allow_fail=True)
        if find_key(w, "stage") != "settled":
            continue
        if release(l, dry):
            with open(log, "a") as fh:
                fh.write(json.dumps({"at": now(), "dispatch": l["dispatch"],
                                     "title": l["title"]}) + "\n")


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
    e = read_json(state_dir(epic) / "epic.json")
    dl = e.get("delivery") or {}
    if a.feature or not dl.get("done") or kept or e.get("epic_worktree_removed"):
        if not a.feature and dl and not dl.get("done"):
            print(f"epic worktree {e['workspace']} kept: not delivered yet")
        return
    res = orca(["worktree", "rm", "--worktree", f"path:{e['workspace']}", "--run-hooks"],
               a.dry_run, allow_fail=True)
    if a.dry_run or res.get("ok"):
        print(f"epic worktree {e['workspace']}: removed (branch {dl['epic_branch']} kept)")
        if not a.dry_run:
            e["epic_worktree_removed"] = now()
            write_json(state_dir(epic) / "epic.json", e)
    else:
        print(f"epic worktree {e['workspace']}: NOT removed: "
              f"{json.dumps(res.get('error') or res)[:300]}")


# ---------------------------------------------------------------- report

def load_jsonl(p):
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] \
        if p.exists() else []


def cmd_status(a):
    plan = load_plan(a.epic)
    for ph in plan["phases"]:
        for f in ph["features"]:
            st = load_feature(a.epic, f["id"])
            ds = load_designs(a.epic, f["id"]).values()
            pend = sum(1 for x in ds if x["status"] == "pending")
            print(f"{ph['id']:<6} {f['id']:<10} {st.get('state','planned'):<18} "
                  f"rounds {len(reviews_of(a.epic, f['id']))}  designs {len(ds)}"
                  f"{f' ({pend} pending)' if pend else ''}  {f['title']}")


def cmd_report(a):
    d = state_dir(a.epic)
    epic, plan = read_json(d / "epic.json"), load_plan(a.epic)
    ws = epic["workspace"]
    rows, details, know = [], [], []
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
            steers = load_steers(a.epic, fid)
            if steers and trust == "high":
                trust = "medium"
            rows.append(f"| {ph['id']} | {fid} | {f['title']} | {state} | "
                        f"{len(reviews)}/{max_rounds(st)} | {last.get('verdict', '-')} | "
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
                    det.append(f"- [plan gap] {fmt_gap(g)}")
                for x in r.get("dropped") or []:
                    det.append(f"- [dropped as over-design] {x.get('summary', '')} "
                               f"({x.get('why', '')})")
            if steers:
                det += ["", "The coordinator stepped in:"] + [
                    f"- steer-{x['n']}{' (the implementor asked for advice)' if x.get('asked') else ''}"
                    f" after {x['rounds_used']} review round(s), while "
                    f"{x['state_before']} (serves {x['plan_ref']}"
                    f"{'; +1 round' if x.get('extra_round') else ''}): "
                    f"{cell(Path(x['file']).read_text().strip().splitlines()[0]) if Path(x['file']).exists() else x['file']}"
                    for x in steers]
            if gaps:
                det += ["", "Gaps raised:"] + [
                    f"- by {g['by']} at {g['plan_ref']}: plan says “{g['plan_says']}”, "
                    f"environment shows “{g['env_shows']}” → "
                    f"{g.get('resolution') or 'unresolved'}" for g in gaps]
            details += det + [""]
            for x in load_designs(a.epic, fid).values():
                know.append(f"| {fid}.{x['id']} | {cell(x['summary'])} | `{cell(x['where'])}` | "
                            f"{x['kind']} | {x['class']} | "
                            f"{cell(x.get('answer') or x['status'])}"
                            f"{': ' + cell(x.get('note')) if x.get('note') else ''}"
                            f"{'. As built: ' + cell(x['as_built'].get('summary')) if x.get('as_built') else ''} | "
                            f"{'yes' if x.get('declared') else '**no**'} | "
                            f"{(x.get('recorded') or '-')[:10]} |")
    know_sec = (["## What you should know", "",
                 "Behaviour the agents added that the plan did not specify. *decision* "
                 "items were put to you; *supplement* items fill in detail without "
                 "changing your design. All are recorded in the ADR"
                 + (f" (`{epic['adr']}`)" if epic.get("adr") else "") + " when their phase "
                 "merges. *Declared* = the implementor reported it itself.", "",
                 "| ID | Behaviour | Where | Kind | Class | Outcome | Declared | ADR commit |",
                 "|---|---|---|---|---|---|---|---|", *know, ""] if know else
                ["## What you should know", "", "The reviewers found no behaviour beyond "
                 "the plan.", ""])
    integ = ["## Integration checks", "",
             "The project check run on the combined epic branch after each phase merge.",
             "", "| Phase | Command | Result | When |", "|---|---|---|---|"] + [
        f"| {r['phase']} | `{cell(r['command'])}` | {r['result']} | {r['at'][:16]} |"
        for r in load_jsonl(d / "integration.jsonl")] + [""]
    if len(integ) == 6:
        integ = []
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
             "but after rework, with gaps, after the coordinator stepped in, or with a same-model reviewer; *low* = did not "
             "pass review; *-* = not reviewed yet.", "", *integ, *know_sec,
             "## Per feature", "", *details]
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
    c = cmd("delivery-scan", cmd_delivery_scan, epic=False)
    c.add_argument("--json", action="store_true")
    c.add_argument("--no-fetch", action="store_true")
    c = cmd("init", cmd_init, dry=True)
    c.add_argument("--title")
    add_delivery_args(c)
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
    c.add_argument("--again", action="store_true",
                   help="reviewer: replace a lost reviewer, or review again although "
                        "nothing was committed since the last round")
    c = cmd("rework", cmd_rework, feature=True, dry=True)
    c.add_argument("--drop", type=int, action="append", default=[],
                   help="1-based number of a finding that asks for more than the "
                        "plan; it is not sent (repeatable)")
    c.add_argument("--why", help="with --drop: the plan ref that shows it is over-design")
    c.add_argument("--direction", help="file with the coordinator's direction on how "
                   "to fix it (see `steer`)")
    c.add_argument("--plan-ref", help="with --direction: the plan task, acceptance or "
                   "ADR section the direction serves")
    c.add_argument("--extra-round", action="store_true",
                   help="with --direction: grant one more review round")
    cmd("attention", cmd_attention)
    c = cmd("steer", cmd_steer, feature=True, dry=True)
    c.add_argument("--file", required=True, help="the direction, as markdown")
    c.add_argument("--plan-ref", required=True, help="the plan task, acceptance or "
                   "ADR section it serves")
    c.add_argument("--extra-round", action="store_true",
                   help="grant one more review round (required after a failed review)")
    c.add_argument("--reply-to", help="the message id of the implementor's `ask` this "
                   "answers (it is woken with the direction)")
    c = cmd("review", cmd_review, feature=True)
    c.add_argument("--file", required=True)
    c.add_argument("--round", type=int, help="the round you were launched for; any "
                   "other round is refused")
    c = cmd("gap", cmd_gap, feature=True)
    c.add_argument("--by", required=True, choices=["implementor", "reviewer", "coordinator"])
    c.add_argument("--plan-ref", required=True)
    c.add_argument("--plan-says", required=True)
    c.add_argument("--env-shows", required=True)
    c.add_argument("--kind", default="fact", choices=["clarification", "fact"],
                   help="clarification: the plan reads two ways; fact: the code or "
                        "environment contradicts the plan (evidence in --env-shows)")
    c.add_argument("--resolution")
    c = cmd("feature-status", cmd_feature_status, feature=True)
    c.add_argument("--status", required=True, choices=["blocked", "abandoned", "accepted"])
    c.add_argument("--note", required=True)
    c = cmd("merge", cmd_merge, dry=True)
    c.add_argument("--phase", required=True)
    c.add_argument("--accept-unmerged", action="store_true")
    c.add_argument("--keep-worktrees", action="store_true",
                   help="skip cleanup of the merged features")
    c.add_argument("--skip-check", action="store_true",
                   help="go on although the integration check fails (the user's call)")
    cmd("health", cmd_health).add_argument("--no-fetch", action="store_true")
    c = cmd("designs", cmd_designs)
    c.add_argument("--pending", action="store_true")
    c = cmd("design", cmd_design, feature=True)
    c.add_argument("--id", required=True, help="design id, e.g. D2")
    c.add_argument("--answer", required=True, choices=DESIGN_ANSWERS)
    c.add_argument("--note", required=True, help="the user's words")
    c.add_argument("--force", action="store_true", help="change an earlier answer")
    c = cmd("deliver", cmd_deliver, dry=True)
    c.add_argument("--accept-unmerged", action="store_true")
    c.add_argument("--push", action="store_true",
                   help="merge method: also push the target (only when the user said so)")
    c.add_argument("--again", action="store_true")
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
