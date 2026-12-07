# orca-bots

Agent skills for Claude Code, Codex, and any agent that reads the
[Agent Skills](https://agentskills.io) standard.

## Skills

| Skill | What it does |
| --- | --- |
| `imple-swarm` | Implementation swarm on [Orca](https://orca.dev). You act as coordinator: a planner builds a consensus plan, which you approve through an Orca gate; one implementor per feature builds it in its own worktree; reviewers check it in at most 3 rounds; the run ends with a trust report. Needs Orca's `orchestration` + `orca-cli` skills (`orca skills install --skill orchestration --skill orca-cli`). Per-role harness, model, effort and mode are set in `~/.config/molin-orca-plugins/imple-swarm.json`. Defaults: coordinator and planner on Claude Opus (high), implementor on Claude Opus (medium), reviewer on agy Gemini 4 Neon (high), all in yolo mode. |
| `orca-hello` | Demo / smoke test: greets you and reports the environment via a bundled script. |

## Install

**Any agent, via [`skills`](https://github.com/vercel-labs/skills)**

```sh
npx skills add Molin-L/orca-bots            # pick skills and agents interactively
npx skills add Molin-L/orca-bots --list     # list the skills in this repo
npx skills add Molin-L/orca-bots -g -y      # install all, globally, no prompts
```

The repo is private, so your git credentials (e.g. `gh auth login`) must be
able to clone it.

**Claude Code, as a plugin**

```
/plugin marketplace add Molin-L/orca-bots
/plugin install orca-bots
```

Then try it: *"orca hello"* or `/orca-bots:orca-hello`.

## Layout

See [CLAUDE.md](CLAUDE.md) and
[layout.md](plugins/orca-bots/skills/orca-hello/references/layout.md).
