# Delivery: where the work lands

The coordinator owns delivery. Before anything is planned or built, decide
with the user **where the work lands and how it gets there**. Record that
decision at `init`. Many repos never take work directly on their default
branch: they use a release train, a `develop` branch, or merge requests
only. Landing on whatever branch happens to be checked out is the mistake
this step prevents.

`SWARM` is imple-swarm's `swarm.py`; plan-swarm's `planswarm.py` takes the
same commands and flags.

## 1. Find the repo's convention

Run `SWARM delivery-scan` from the repo. It fetches, then prints:

- the default branch and the branch you are on
- **release-train and integration branches**, newest first: `release/*`,
  `rc/*`, `develop`, `next`, version branches, and similar
- recent other branches
- **written conventions**: lines in CONTRIBUTING, CLAUDE.md, AGENTS.md,
  README, PR/MR templates and CI config that mention branches, trains or
  merge requests

Also read the user's own instructions in this session, and any skill they
have for shipping changes. A written rule ("branch off the latest
pre-release train", "everything goes through an MR") beats any guess from
branch names.

## 2. Propose, then ask

Propose three things, with the evidence for each:

| Decision | Flag | Typical answer |
|---|---|---|
| **target**: the branch the work is finally delivered to | `--target` | the newest release-train branch the conventions name; the default branch only if the repo really works that way |
| **method**: how it gets there | `--deliver` | `pr`: push the epic branch and open a PR/MR to the target (default for shared repos). `merge`: merge into the target locally. `branch`: leave the epic branch for the user |
| **base**: where the epic branch starts | `--base` | omit it: the remote tip of the target |

Ask the user with options. Put your proposal first, marked
(Recommended), and offer the most plausible alternatives, such as the
previous train or `branch`. If the scan found no convention and no train,
say so, and still ask: never assume the default branch.

## 3. Record it

```
SWARM init --epic <slug> --title "<title>" --target <branch> --deliver <pr|merge|branch>
```

`init` creates the **epic branch** `swarm/<slug>` (`--epic-branch` to
rename it) from the base, in **its own Orca worktree**. The user's
checkout is never written to. Feature worktrees branch off the epic
branch, and phases merge back into it.

`init` refuses:

- without `--target` and `--deliver`
- a target equal to the default branch when the repo has release-train
  branches, and `--deliver merge` into the default branch, unless you pass
  `--allow-default-target`. Pass it only after the user chose that
  explicitly.
- a target branch that does not exist, or an epic branch that already
  exists

## 4. Deliver

After the last phase and the report, run `SWARM deliver --epic <slug>`.
It is the **only** step that touches the target branch.

- `pr`: pushes the epic branch and opens the PR/MR (`gh` on GitHub, `glab`
  on GitLab), with `report.md` as its description. On another forge it
  pushes the branch and says to open the PR/MR by hand.
- `merge`: merges the epic branch into the target with `--no-ff`. It uses
  the worktree that has the target checked out, or a temporary one.
  It pushes only with `--push`, which needs the user's go-ahead.
- `branch`: changes nothing and records the epic branch's head.

It refuses while a feature is not merged into the epic branch; pass
`--accept-unmerged` once the user decided to ship without it. After
delivery, `cleanup` removes the epic worktree and keeps the epic branch.

## Rules

- Never commit, merge or push to the target or the default branch
  yourself, and never with plain git. `deliver` is the only way there.
- Delivery changes after `init` (a new train was cut, the user changes
  their mind) need the user's word. Say what changes, then re-run with a
  new epic, or deliver by hand as they direct.
- plan-swarm makes this decision at its own `init`. The ADR is committed
  on the epic branch, and imple-swarm, started with `--from-plan-swarm`,
  inherits the epic branch, worktree and delivery as they are.
