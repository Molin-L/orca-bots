# orca-bots

Agent skills for Claude Code, Codex, and any agent that reads the
[Agent Skills](https://agentskills.io) standard.

## Skills

| Skill | What it does |
| --- | --- |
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
