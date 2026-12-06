---
name: orca-hello
description: Demo skill for the orca-bots plugin. Greets the user and reports the environment the agent runs in (date, OS, current repo and branch) by running a bundled script. Use when the user says "orca hello", "/orca-hello", "say hello orca", or asks to check that the orca-bots plugin is installed and working. Do NOT use for any real task; it is a smoke test.
---

# Orca Hello

A smoke test for the orca-bots plugin. It proves three things: the skill was
discovered, its bundled script runs, and a reference file can be loaded on
demand.

## Steps

1. Run the bundled script from this skill's directory, passing the user's
   name if they gave one:

   ```sh
   bash <skill-dir>/scripts/hello.sh [name]
   ```

   `<skill-dir>` is the directory holding this SKILL.md
   (`${CLAUDE_PLUGIN_ROOT}/skills/orca-hello` under Claude Code).

2. Show the script's output to the user verbatim, in a code block.

3. If the user asks what this plugin is, or how to add a skill to it, read
   `references/layout.md` and answer from it.

## Rules

- Change nothing in the user's repo. The script only reads.
- If the script fails, report its exit code and output. Do not retry with a
  different command.
