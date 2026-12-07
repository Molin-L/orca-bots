# orca-bots plugin layout

```
.claude-plugin/marketplace.json      marketplace: lists the plugins in this repo
plugins/orca-bots/
  .claude-plugin/plugin.json         plugin manifest: registers each skill
  commands/<name>.md                 optional thin slash commands
  skills/<name>/
    SKILL.md                         frontmatter (name, description) + instructions
    references/                      loaded on demand
    scripts/                         bundled executables
.agents/skills/<name>                symlink to the skill, for Codex and other agents
```

Skills: `orca-hello` (this demo), `imple-swarm` (Orca implementation swarm).

## Adding a skill

1. Create `plugins/orca-bots/skills/<name>/SKILL.md` with `name` and
   `description` frontmatter. The description decides when the skill fires:
   name the phrases users type, and say when NOT to use it.
2. Register it in `plugins/orca-bots/.claude-plugin/plugin.json` (`skills`).
3. Link it for other agents:
   `ln -s ../../plugins/orca-bots/skills/<name> .agents/skills/<name>`.
4. Bump `version` in both `plugin.json` and `marketplace.json`.
