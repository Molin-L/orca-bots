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
               "mode": "yolo", "extra_args": []},
  "roles": {
    "coordinator": {"harness": "claude", "model": "opus", "effort": "high"},
    "planner":     {"harness": "claude", "model": "opus", "effort": "high"},
    "implementor": {"harness": "claude", "model": "opus", "effort": "medium"},
    "reviewer":    {"harness": "agy", "model": "gemini-4-neon", "effort": "high"}
  },
  "limits": {"max_review_rounds": 3, "max_parallel_features": 4}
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
| `harness` | `claude` (Claude Code), `codex` (Codex CLI), `agy` (Antigravity CLI) |
| `model` | a provider model id; `orca agent models --agent <claude\|codex\|antigravity>` lists them |
| `effort` | `low` `medium` `high` `xhigh` `max` (codex receives it as `-c model_reasoning_effort=…`) |
| `mode` | `yolo` (default), `default` (the harness prompts as usual), or a harness-native mode |
| `extra_args` | extra CLI args, appended as given |

| mode | claude | codex | agy |
|---|---|---|---|
| `yolo` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | `--dangerously-skip-permissions` |
| `default` | none | none | none |
| other | `--permission-mode <m>` | `--ask-for-approval <m>` | `--mode <m>` |

In yolo mode, no role asks before running commands or editing files. The
safeguards are the plan gate, the review loop, and the coordinator's
merge.

A reviewer on a different harness or model from the implementor counts as
**independent**. Only an independent reviewer can earn a feature a *high*
trust rating.

## How a role is launched

Orca's `--agent` launch cannot set a permission mode. So `swarm.py launch`
starts the configured CLI in a terminal itself, then hands the task to that
terminal:

1. `orca worktree create --parent-worktree <epic workspace> --base-branch <epic branch>` (implementor only)
2. `orca terminal create --worktree <…> --command "<harness argv>"`
3. `orca terminal wait --for tui-idle`
4. `orca orchestration worker-start --terminal <handle> --run <epic run>`,
   with `--task <implement task>` for an implementor, or `--spec-file <brief>`
   for the planner and reviewers

Add `--dry-run` to any `swarm.py` command that calls Orca to print the
commands without running them. Every launch is logged to
`<state>/launches.jsonl`.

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
The user may also set `accepted`, `abandoned` or `blocked`
(`feature-status`).

## State dir

`~/.local/state/molin-orca-plugins/imple-swarm/<epic>/` (override with
`IMPLE_SWARM_STATE_DIR`):

```
epic.json                    workspace, epic branch, base commit, Orca run, config snapshot
plan.json / plan.md          the planner's plan
plan.approved.json           the plan as approved
tasks.json                   Orca task and gate ids
briefs/                      every rendered brief, rework message, checkpoint spec
launches.jsonl               every launch: role, harness, command, terminal, dispatch
features/<F>/feature.json    state, worktree, branch, base commit, dispatch, harnesses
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
