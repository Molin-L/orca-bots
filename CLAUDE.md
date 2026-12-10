# orca-bots — agent plugin marketplace

This is a **plugin repo**: it ships skills, has no build, no tests, and no
release pipeline.

The skills are dual-agent: Claude Code loads them via the plugin manifest;
Codex and other Agent Skills agents via the `.agents/skills/` symlinks and
`npx skills`. Content lives in ONE place — `plugins/orca-bots/skills/` —
and everything else is a symlink; never duplicate skill content.

## Workflow

- Commit directly to `main`.
- Use conventional commits (`feat(imple-swarm): …`, `docs: …`).

## Layout

- `plugins/orca-bots/` — the plugin; register new skills in
  `.claude-plugin/plugin.json` (`skills` array).
- `plugins/orca-bots/skills/<name>/` — one skill each: `SKILL.md` +
  `references/` + optional `scripts/` (committed executable).
- `plugins/orca-bots/commands/<name>.md` — thin slash commands that point at
  a skill.
- `plugins/orca-bots/pi-extensions/<name>.ts` — extensions for the pi
  harness. Not loaded by the plugin; users symlink them into
  `~/.pi/agent/extensions/` (see README).
- `.agents/skills/<name>` — relative symlink to the skill dir. **Adding a
  skill means both registrations**: the `plugin.json` entry AND
  `ln -s ../../plugins/orca-bots/skills/<name> .agents/skills/<name>`.
  Removing one undoes both. Bump `version` in `plugin.json` and
  `marketplace.json` either way.
- `AGENTS.md` — symlink to `CLAUDE.md`.

## Verification

`bash -n` every shell script, `python3 -m py_compile` every Python script,
and `npx skills add . --list` must list every skill.
