#!/usr/bin/env python3
"""Deterministic, fact-only prompt assembler shared by `decision-maker` and `planner`.

Both roles receive the exact same primary-fact view so neither inherits the
coordinator's uncontrolled chat context — only the role instructions and
output contract differ:
  1. Work items & primary repository anchors (fetched GitLab project ID,
     epics, issues, MRs + workspace, branch, ADR, plan, direct user context.md)
  2. Tools it can use (emitting read-only `explorer` subagents, fetching extra
     GitLab work items, plus the role-specific output/validation tool)
  3. Decision history (all prior recorded decisions from `<state>/decisions/index.jsonl`)
  4. Role-specific request (structured decision request OR planning request)
"""
import argparse
import importlib.util
import json
import shlex
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
ROLE_DIR = SKILL_DIR / "references" / "roles"


def _load_work_items():
    spec = importlib.util.spec_from_file_location(
        "imple_swarm_work_items", SCRIPT_DIR / "work_items.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text())


def _load_jsonl(path):
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text().splitlines() if ln.strip()]


def render_decision_history_md(state_dir, exclude_id=None):
    """Render prior recorded decisions as structured facts (no agent chatter),
    including planning decisions carried over from plan-swarm if present."""
    sd = Path(state_dir)
    plan_hist = _load_jsonl(sd / "decisions" / "plan-history.jsonl")
    idx = _load_jsonl(sd / "decisions" / "index.jsonl")
    prior = [d for d in idx if d.get("decision_id") != exclude_id]
    if not plan_hist and not prior:
        return "_No prior decisions recorded for this epic yet._\n"
    lines = []
    if plan_hist:
        lines += ["### Prior Planning Decisions (carried over from plan-swarm)", ""]
        for d in plan_hist:
            by = d.get("decided_by", "decision-maker")
            tag = " **[OVERRIDDEN BY USER]**" if by == "user" else ""
            if d.get("accepts_loss"):
                tag += " **[ACCEPTS LOSS]**"
            sup = (f" _(supersedes {', '.join(d['supersedes'])})_"
                   if d.get("supersedes") else "")
            lines += [
                f"- **{d.get('decision_id')} ({d.get('topic')})** [{d.get('kind')}]{tag}{sup}: "
                f"selected `{d.get('chosen_option')}` — {d.get('decision')}",
                f"  - Why/tradeoffs: {d.get('tradeoffs') or d.get('rationale')}",
            ]
            if d.get("override_note"):
                lines.append(f"  - User override note: \"{d['override_note']}\"")
        lines.append("")
    for d in prior:
        did = d.get("decision_id")
        loss_tag = " **[ACCEPTS LOSS]**" if d.get("accepts_loss") else ""
        sup = (f" · Supersedes: `{', '.join(d['supersedes'])}`"
               if d.get("supersedes") else "")
        src_tag = (f", `{d['option_source']}`" if d.get("option_source") else "")
        lines += [
            f"### {did} [{d.get('kind')}]{loss_tag} ({(d.get('recorded') or '')[:16]})",
            f"- Scope: `{d.get('scope') or d.get('feature') or d.get('phase') or 'epic'}`"
            + (f" · Plan ref: `{d['plan_ref']}`" if d.get("plan_ref") else "")
            + sup,
            f"- Question: {d.get('question')}",
            f"- Decision: **{d.get('decision')}** (chosen option: `{d.get('chosen_option')}`{src_tag})",
            f"- Answer applied: {d.get('answer')}",
            f"- Rationale: {d.get('rationale')}",
        ]
        facts = d.get("facts") or []
        if facts:
            lines.append("- Key facts:")
            for f in facts[:8]:
                if isinstance(f, dict):
                    lines.append(f"  - `{f.get('source', '-')}`: {f.get('statement', '')}")
        if d.get("file"):
            lines.append(f"- Full record: `{d['file']}`")
        lines.append("")
    return "\n".join(lines)


def render_tools_md(role, swarm_cmd, epic, state_dir, worktree, max_explorers,
                    decision_id=None):
    """Render the exact tool commands shared by decision-maker and planner,
    with only step 3 (output/record) tailored to the role."""
    state_dir = Path(state_dir)
    if role == "planner":
        scope_dir = state_dir / "planner"
        explore_flag = "--planner"
        step3 = f"""### 3. Validate your plan (`plan.json` + `plan.md`)

Write `{state_dir}/plan.json` and `{state_dir}/plan.md` (schema in the role
instructions above), then validate the plan:
```sh
{swarm_cmd} plan-check --epic {epic}
```
Fix every error (and any write-overlapping scope warning inside a phase), then
send `worker_done` with the phase and feature summary."""
    else:
        scope_dir = state_dir / "decisions" / decision_id
        explore_flag = f"--decision {decision_id}"
        step3 = f"""### 3. Record your final JSON decision

Write your decision JSON to `{scope_dir}/draft-decision.json` (schema in the role
instructions above), then record and validate it:
```sh
{swarm_cmd} decision-record --epic {epic} --id {decision_id} --file {scope_dir}/draft-decision.json
```
Once it succeeds, send `worker_done` with the decision ID, chosen option, and
a one-line summary, then stop."""

    return f"""You have three deterministic CLI tools via `{swarm_cmd}`:

### 1. Emit `explorer` subagents (read-only codebase & environment fact-finding)

When you need facts from the repository, git history, tests, schemas, or ADRs
before designing or deciding, spawn up to **{max_explorers}** parallel read-only
`explorer` subagents instead of guessing or relying on assumptions.

1. Write an areas JSON file to `{scope_dir}/areas.json`:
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
2. Launch the explorers in `{worktree}`:
```sh
{swarm_cmd} explore --epic {epic} {explore_flag} --areas {scope_dir}/areas.json
```
3. **End your turn.** Orca binds the explorers to your session's sub-Run and
   wakes you when they finish with `worker_done`. Each explorer writes
   evidence-backed findings to `{scope_dir}/explorers/findings-<area>.json`.
4. Check status and paths any time:
```sh
{swarm_cmd} explore-status --epic {epic} {explore_flag}
```
5. You may run another exploration wave with new area ids if the first wave
   uncovers new questions.

### 2. Fetch additional GitLab work items (issues, MRs, project ID, epics)

If the code, ADR, or an existing issue references another GitLab issue, MR,
project, or epic, fetch its primary facts directly:
```sh
{swarm_cmd} work-item add --epic {epic} --url <gitlab-issue-mr-or-epic-url>
# or by explicit IDs:
{swarm_cmd} work-item add --epic {epic} --project <id-or-path> --issue <iid> --mr <iid> --gitlab-epic <iid>
{swarm_cmd} work-item show --epic {epic}
```

{step3}
"""


def render_decision_request_md(req):
    """Render the structured decision request (raw facts only)."""
    lines = [
        f"- **Decision ID**: `{req['id']}`",
        f"- **Kind**: `{req['kind']}`",
    ]
    if req.get("feature"):
        lines.append(f"- **Feature**: `{req['feature']}`")
    if req.get("phase"):
        lines.append(f"- **Phase**: `{req['phase']}`")
    if req.get("plan_ref"):
        lines.append(f"- **Plan / ADR ref**: `{req['plan_ref']}`")
    if req.get("design_id"):
        lines.append(f"- **Agent-added design ID**: `{req['feature']}.{req['design_id']}`")
    lines += [
        f"- **Worktree for inspection**: `{req['worktree']}`",
        "",
        "### Question to decide",
        "",
        req["question"],
        "",
    ]
    opts = req.get("options") or []
    if opts:
        if req.get("kind") == "agent_design":
            lines += [
                "### Options (`agent_design` action; if `change`, specify your synthesized design in `answer`)",
                "",
            ] + [f"- `{o}`" for o in opts] + [""]
        else:
            lines += [
                "### Candidate options (framing from caller — NOT a closed menu)",
                "",
                "_If every option below relies on a lossy heuristic or accepts avoidable "
                "loss/races, inspect the relevant struct/schema/protocol fields and "
                "synthesize a better option (`\"option_source\": \"synthesized\"`)._",
                "",
            ] + [f"- `{o}`" for o in opts] + [""]
    if req.get("auto_facts"):
        lines += [
            "### Structured artifact facts (extracted directly by script)",
            "",
            "```json",
            json.dumps(req["auto_facts"], indent=2),
            "```",
            "",
        ]
    if req.get("evidence"):
        lines += [
            "### Raw evidence attached",
            "",
            req["evidence"].strip(),
            "",
        ]
    return "\n".join(lines)


def render_planner_request_md(req):
    """Render the planning request (same Section 4 slot as decision-maker)."""
    lines = [
        f"- **Worktree for inspection**: `{req['worktree']}`",
        "",
        "### Request to plan",
        "",
        (req.get("request") or "").strip() or "_No extra request text provided._",
        "",
    ]
    return "\n".join(lines)


def assemble_fact_prompt(role, state_dir, epic_slug, req, swarm_script, max_explorers=4):
    """Assemble the complete independent fact-based prompt for `decision-maker`
    or `planner` — identical primary-fact view, swapping only role & output."""
    if role not in ("decision-maker", "planner"):
        raise ValueError(f"unsupported role for fact prompt: {role!r}")
    state_dir = Path(state_dir)
    epic = _read_json(state_dir / "epic.json", default={}) or {}
    plan = _read_json(state_dir / "plan.json")
    wi_mod = _load_work_items()
    wi_store = wi_mod.load_store(state_dir / "work-items.json")
    swarm_cmd = f"python3 {shlex.quote(str(Path(swarm_script).resolve()))}"

    decision_id = req["id"] if role == "decision-maker" else "-"
    role_tmpl = (ROLE_DIR / f"{role}.md").read_text()
    for k, v in {
        "{{SWARM}}": swarm_cmd,
        "{{STATE}}": str(state_dir),
        "{{EPIC}}": epic_slug,
        "{{DECISION_ID}}": decision_id,
        "{{FEATURE}}": req.get("feature") or "-",
        "{{MAX_EXPLORERS}}": str(max_explorers),
    }.items():
        role_tmpl = role_tmpl.replace(k, v)

    # Repo primary facts (paths only — never coordinator conversation)
    repo_lines = [
        f"- **Epic**: `{epic_slug}` — {epic.get('title') or epic_slug}",
        f"- **Epic workspace**: `{epic.get('workspace') or '-'}` · branch `{epic.get('branch') or '-'}`",
    ]
    if epic.get("adr"):
        repo_lines.append(f"- **Accepted ADR**: `{Path(epic['workspace']) / epic['adr']}`")
    if plan:
        repo_lines.append(f"- **Current epic goal (`plan.json`)**: {plan.get('goal')}")
        repo_lines.append(f"- **Existing plan files**: `{state_dir / 'plan.json'}` · `{state_dir / 'plan.md'}`")
        if plan.get("check_command"):
            repo_lines.append(f"- **Project check command**: `{plan['check_command']}`")
    ctx = state_dir / "context.md"
    if ctx.exists():
        repo_lines.append(
            f"- **Direct user statements (`context.md`)**: `{ctx}` "
            "(read direct user `C<n>` constraints as primary facts)")

    work_items_md = wi_mod.render_work_items_md(wi_store)
    tools_md = render_tools_md(
        role, swarm_cmd, epic_slug, state_dir, req["worktree"], max_explorers,
        decision_id=req["id"] if role == "decision-maker" else None)
    history_md = render_decision_history_md(
        state_dir, exclude_id=req["id"] if role == "decision-maker" else None)
    if role == "planner":
        sec4_title = "## 4. Planning Request"
        sec4_body = render_planner_request_md(req)
    else:
        sec4_title = "## 4. Decision Request"
        sec4_body = render_decision_request_md(req)

    sections = [
        role_tmpl.rstrip(),
        "",
        "---",
        "",
        "# Assembled Fact Packet (generated by script)",
        "",
        "## 1. Work Items & Primary Repository Sources",
        "",
        "### Repository anchors",
        "",
        *repo_lines,
        "",
        "### GitLab work items",
        "",
        work_items_md.rstrip(),
        "",
        "## 2. Tools You Can Use",
        "",
        tools_md.rstrip(),
        "",
        "## 3. Decision History",
        "",
        history_md.rstrip(),
        "",
        sec4_title,
        "",
        sec4_body.rstrip(),
        "",
    ]
    return "\n".join(sections)


def assemble_prompt(state_dir, epic_slug, req, swarm_script, max_explorers=4):
    """Backward-compatible wrapper for decision-maker prompt assembly."""
    return assemble_fact_prompt(
        "decision-maker", state_dir, epic_slug, req, swarm_script,
        max_explorers=max_explorers)


def assemble_planner_prompt(state_dir, epic_slug, req, swarm_script, max_explorers=4):
    """Assemble the independent fact-based prompt for planner."""
    return assemble_fact_prompt(
        "planner", state_dir, epic_slug, req, swarm_script,
        max_explorers=max_explorers)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir", required=True, help="epic state directory")
    p.add_argument("--role", choices=["decision-maker", "planner"], default="decision-maker")
    p.add_argument("--decision", help="decision id, e.g. DEC-1 (required for decision-maker)")
    p.add_argument("--swarm-script", default=str(SCRIPT_DIR / "swarm.py"))
    p.add_argument("--max-explorers", type=int, default=4)
    p.add_argument("--out", help="optional output path (else stdout)")
    a = p.parse_args()
    sd = Path(a.state_dir)
    epic = _read_json(sd / "epic.json")
    if a.role == "planner":
        req = _read_json(sd / "planner" / "request.json")
    else:
        if not a.decision:
            print("decision_prompt: --decision is required for role decision-maker",
                  file=sys.stderr)
            sys.exit(1)
        req = _read_json(sd / "decisions" / a.decision / "request.json")
    if not epic or not req:
        print(f"decision_prompt: missing epic.json or request.json for {a.role}",
              file=sys.stderr)
        sys.exit(1)
    text = assemble_fact_prompt(
        a.role, sd, epic["epic"], req, a.swarm_script, a.max_explorers)
    if a.out:
        Path(a.out).write_text(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
