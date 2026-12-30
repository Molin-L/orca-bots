# imple-swarm config and internals

## Prerequisites

- Orca, with its CLI on PATH (`orca status`).
- Orca's own skills, installed for every harness in the config:
  `orca skills install --skill orchestration --skill orca-cli`. The skill
  copy matches your Orca build; use this rather than
  `npx skills add github.com/stablyai/orca`, which tracks their main branch
  and can drift from the CLI you have.
- `swarm.py doctor` checks all of this.

## Config

File: `~/.config/molin-orca-plugins/imple-swarm.json`. Override the
directory with `MOLIN_ORCA_PLUGINS_CONFIG_DIR`. Create it with
`swarm.py config init`; inspect the result with `swarm.py config show`.

Defaults written by `config init`:

```json
{
  "defaults": {"harness": "claude", "model": "opus", "effort": "high",
               "surface": "chat", "mode": "yolo", "start_args": []},
  "roles": {
    "coordinator":    {"harness": "claude", "model": "opus", "effort": "high"},
    "planner":        {"harness": "claude", "model": "opus", "effort": "high"},
    "implementor":    {"harness": "claude", "model": "opus", "effort": "medium"},
    "reviewer":        {"harness": "agy", "model": "gemini-4-neon", "effort": "high"},
    "decision-maker":  {"harness": "claude", "model": "opus", "effort": "high"},
    "explorer":        {"harness": "claude", "model": "opus", "effort": "medium"},
    "better-reviewer": {"harness": "agy", "model": "gemini-4-neon", "effort": "high"}
  },
  "limits": {"max_review_rounds": 3, "max_parallel_features": 4,
             "max_decision_explorers": 4}
}
```

Each role takes `defaults`, then its own keys on top. `null` means the
harness's own default. `opus` is Claude Code's alias for the latest Opus.
Pin a full id such as `claude-opus-5-5` for reproducible runs.

The `coordinator` entry applies when you open the coordinator with
`swarm.py start --request "<epic>"`. That opens an Orca terminal running
the configured harness with the skill prompt. If you instead run
`/imple-swarm` in a session you already have open, that session is the
coordinator, whatever its harness.

| Key | Values |
|---|---|
| `harness` | `claude` (Claude Code), `codex` (Codex CLI), `agy` (Antigravity CLI), `pi` (pi coding agent) |
| `model` | a provider model id; `orca agent models --agent <claude\|codex\|antigravity\|pi>` lists them; pi takes `provider/id` |
| `effort` | `low` `medium` `high` `xhigh` `max` (codex receives it as `-c model_reasoning_effort=…`, pi as `--thinking …`, which also takes `off` and `minimal`) |
| `surface` | `chat` (default; Orca launches the agent as a chat) or `terminal` (swarm launches the CLI) |
| `mode` | terminal surface only: `yolo` (default), `default` (the harness prompts as usual), or a harness-native mode |
| `start_args` | extra CLI flags for the harness, appended as given: a list (`["-e", "~/x.ts"]`), or `{harness: list}` so `defaults` can hold flags for each harness. **Terminal surface only**: Orca's chat launch takes no CLI flags, and `config show` names any it ignores. `extra_args`, the old name, still works |

| mode | claude | codex | agy | pi |
|---|---|---|---|---|
| `yolo` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | `--dangerously-skip-permissions` | `--approve` (pi never asks before acting; this only trusts project files) |
| `default` | none | none | none | none |
| other | `--permission-mode <m>` | `--ask-for-approval <m>` | `--mode <m>` | refused: pi has no permission modes |

In yolo mode, no role asks before running commands or editing files. The
safeguards are the plan gate, the review loop, and the coordinator's
merge.

A reviewer on a different harness or model from the implementor counts as
**independent**. Only an independent reviewer can earn a feature a *high*
trust rating.

## How a role is launched (`surface`)

Each role has `"surface": "chat"` (default) or `"terminal"`.

**chat**: Orca starts the agent itself, as a chat view:
`orca orchestration worker-start --agent <claude|codex|antigravity|pi> --model <m> --effort <e> --worktree <…>`.
Orca chooses the permission mode, so `mode` does not apply. A test chat worker
ran shell commands with no approval prompt. Orca handles folder trust itself.

**terminal**: swarm starts the CLI with the exact flags from the config, so
`mode` (yolo) is guaranteed:

1. `orca terminal create --worktree <…> --command "<harness argv>"`
2. `orca terminal wait --for tui-idle`; a folder-trust prompt in a folder
   the swarm owns (the epic workspace, or a worktree it created) is accepted
   (`limits.auto_trust_swarm_folders`, default true)
3. `orca orchestration worker-start --terminal <handle>`

For implementors, both surfaces start with
`orca worktree create --parent-worktree <epic workspace> --base-branch <epic branch>`.

Add `--dry-run` to any `swarm.py` command that calls Orca to print the
commands without running them. Every launch is logged to
`<state>/launches.jsonl`.

## Cleanup

A merged feature is cleaned up as part of `merge`, and `cleanup` catches
anything left at the end:

| What | How |
|---|---|
| chat sessions | `orca orchestration worker-release --dispatch <id>` |
| terminal sessions swarm started | `orca terminal close` (Orca keeps terminals it did not open) |
| worktree, dev container or VM | `orca worktree rm --run-hooks` (the repo's archive hooks tear down per-workspace environments) |
| branch | `--delete-branch`: Orca deletes it only if it can prove it is merged |

The planner's session is released when the plan is approved. Features that
failed review, are blocked, or are unfinished are never cleaned
automatically. An abandoned feature is cleaned only with
`cleanup --feature <F> --force`; its branch is kept. A failed archive hook
stops that one removal. It is reported, not overridden.

## Orca task graph (`swarm.py gate` + `approve`)

```
approve plan  ──gate──►  P1: implement F1, F2 …  ──►  merge P1  ──►  P2: implement F3 …  ──►  merge P2
 (checkpoint)                                         (checkpoint)
```

`gate` creates only the approval checkpoint and its gate, so the plan can be
revised while the gate is pending. `approve` resolves the gate, snapshots
the plan to `plan.approved.json`, and creates the implement tasks and merge
checkpoints. Checkpoints are never dispatched. The coordinator completes
them with `approve` and `merge`. Reviewer tasks are created at launch, as children of
the feature's implement task. Rework reuses the implementor's dispatch
(`orchestration send --to dispatch:<id>`), so the implementor keeps its
context between rounds.

## Feature states

`planned → implementing → reviewing → passed | changes_requested | review_failed`,
`changes_requested → rework → reviewing`, `passed | accepted → merged`.
A pass with agent-added design decisions open goes to `awaiting_decision`.
It moves to `passed` when the user keeps every one, or to
`changes_requested` when they change or remove any.
The user may also set `accepted`, `abandoned` or `blocked`
(`feature-status`).

## State dir

`~/.local/state/molin-orca-plugins/imple-swarm/<epic>/` (override with
`IMPLE_SWARM_STATE_DIR`):

```
epic.json                    workspace, epic branch, base commit, Orca run, config snapshot
work-items.json              attached GitLab project ID, epics, issues, and MRs (cached facts)
context.md                   direct user statements and constraints (`C<n>`)
plan.json / plan.md          the planner's plan
plan.approved.json           the plan as approved
planner/                     planner request.json, script-assembled prompt.md, explorers/
tasks.json                   Orca task and gate ids
briefs/                      every rendered brief, rework message, checkpoint spec
launches.jsonl               every launch: role, harness, command, terminal, dispatch
decisions/index.jsonl        summary index of every independent decision (`DEC-<n>`)
decisions/DEC-N/             request.json, script-assembled prompt.md, decision.json, explorers/
decisions.md                 full-context decision document (also committed to docs/decisions/<epic>.md)
better-review/               fresh pre-delivery better-decision audit request.json & report.json
features/<F>/feature.json    state, worktree, branch, base commit, dispatch, harnesses, cleaned
features/<F>/gaps.jsonl      plan-vs-environment gaps and their resolution
features/<F>/review-N.json   one file per review round
report.md                    the final trust report
```

## Known limits

- Only tested with `--dry-run` so far. The first real run checks two
  assumptions about Orca: how ids appear in its JSON replies (the script
  stops with the reply if it cannot find one), and whether a checkpoint
  task set to `blocked` stays blocked while its dependencies complete.
- Everything runs on this machine. Remote Orca servers (`--on`) are not
  wired in.
