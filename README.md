# orca-bots

Agent skills for Claude Code, Codex, and any agent that reads the
[Agent Skills](https://agentskills.io) standard.

## Skills

| Skill | What it does |
| --- | --- |
| `research-swarm` | Wave-based research on [Orca](https://orca.dev), run like a heuristic search. You agree a question, success criteria and a budget with the lead (your session). Each wave, the lead picks the most promising hypotheses, designs experiments with predictions written before they run, and launches workers in parallel: explorers read the code, history, docs and web; experimenters run code in throwaway worktrees. The lead analyses each wave and picks the next, until the question is answered or the budget is spent. Ends with a report in `docs/research/` that `plan-swarm` can start an ADR from, and a reporter session draws its evidence as D3 figures in one self-contained HTML page beside it (every number filled in from the recorded results). Config: `~/.config/molin-orca-plugins/research-swarm.json`. |
| `plan-swarm` | ADR-first planning on [Orca](https://orca.dev) with an autonomous `decision-maker` for single bulk human review. You align on the need and approve an initial draft ADR in `docs/adr/`; exploration rounds then run autonomously without interrupting you (explorers verify codebase facts, a challenger finds open decisions and simpler ways, and a script-prompted `decision-maker` settles each decision with explicit tradeoffs and non-selected options). At convergence you review one full design review document (`design-review.md` + ADR) and can accept or bulk-override decisions in a single sitting, committing the accepted ADR + `docs/decisions/<epic>-plan.md` and handing a validated plan (plus work items and decision history) to `imple-swarm`. Config: `~/.config/molin-orca-plugins/plan-swarm.json` (explorers Claude Opus medium, challenger agy Gemini 4 Neon high, decision-maker Claude Opus high). |
| `imple-swarm` | Implementation swarm on [Orca](https://orca.dev). You act as coordinator: a planner builds a consensus plan, which you approve through an Orca gate; an independent `decision-maker` (fed by a script-assembled prompt of GitLab work items, read-only `explorer` subagents, and decision history) takes over in-swarm user decisions and emits JSON decisions plus a full-context `docs/decisions/<epic>.md`; one implementor per feature builds it in its own worktree; reviewers check it in at most 3 rounds; the run ends with a trust report. Needs Orca's `orchestration` + `orca-cli` skills (`orca skills install --skill orchestration --skill orca-cli`). Per-role harness, model, effort and mode are set in `~/.config/molin-orca-plugins/imple-swarm.json`. Defaults: coordinator, planner and decision-maker on Claude Opus (high), implementor and explorer on Claude Opus (medium), reviewer on agy Gemini 4 Neon (high), all as Orca chats (`"surface": "terminal"` runs a role's CLI in yolo mode instead). Sessions, worktrees and dev containers are cleaned up after each merged phase. |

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

Then, from an Orca chat: `/orca-bots:research-swarm <question>` to research, `/orca-bots:plan-swarm <need>` to plan (from scratch or from a research report), and `/orca-bots:imple-swarm <epic>` to build (or hand it the plan that plan-swarm produced).

## pi extensions

For swarm roles run on the [pi](https://pi.dev) harness. From a checkout of
this repo, link them into pi's global extensions folder, which pi loads in
every session (`/reload` picks up changes); `doctor` of any swarm checks the
ones pi roles need:

```sh
mkdir -p ~/.pi/agent/extensions
ln -sf "$PWD"/plugins/orca-bots/pi-extensions/*.ts ~/.pi/agent/extensions/
```

| Extension | What it does |
| --- | --- |
| `question`, `questionnaire` | **Required for pi roles.** Ask the user one question, or several, as option lists to pick from; the swarm coordinators ask every question this way. Copied unchanged from pi's `examples/extensions` (MIT). |
| `bash-bg` | Background shell jobs, so a pi agent stays free to talk while a long command runs. Tools `bash_bg` (start, returns a job id), `bash_bg_output` (status and output tail, optional wait that Esc cuts short), `bash_bg_stop` (stops the whole process group) and `bash_bg_list`; `/bg` and `/bg stop <id>` for you. When a job ends, its exit code and output tail are sent to the agent. Jobs still running when pi exits are stopped. |

## Layout

See [CLAUDE.md](CLAUDE.md).
