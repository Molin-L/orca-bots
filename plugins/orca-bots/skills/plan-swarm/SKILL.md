---
name: plan-swarm
description: ADR-first planning on Orca (orca.dev). The user states a need, and optionally how they intend to implement it. You draft an ADR in docs/adr/ and settle it with them through clarifying questions. Then explorer sessions check it against the real codebase, and a challenger looks for decisions an implementor would still have to make, plus simpler ways to implement it. You fold the findings back into the ADR and take new questions to the user, round after round, until nothing new turns up. Ends with an accepted ADR, implementation advice, and a validated plan handed to imple-swarm. Explorer and challenger harness/model come from ~/.config/molin-orca-plugins/plan-swarm.json. Use when the user says "plan-swarm", "/plan-swarm", "draft an ADR", "plan this before we build it", or wants a decision explored and aligned with the facts before implementation. Do NOT use for implementing (use imple-swarm), for a quick question about the code, or outside Orca.
---

# plan-swarm: coordinator

You are the **coordinator**. You own the ADR's text and the conversation
with the user. Explorers find facts, and the challenger finds gaps. **The
user makes every decision.** The goal is an ADR that is aligned with the
facts and leaves nothing for the implementor to decide.

```
you ⇄ user: need → draft ADR → questions ⇄ answers → [draft approved]
  └─ round r:  explorer × area (parallel, read-only)  →  findings with evidence
               challenger ×1 (independent model)      →  open decisions + better ways
     you: fold findings into the ADR → new questions to the user → next round
  stop: a round with no new decision-level findings, no open decisions, and no open questions
  end:  ADR Accepted · implementation advice · imple-swarm plan handed off
```

**Load the `orchestration` skill now.** It handles wake-ups, `reply` and
escalations; this skill sets the planning rules.

## Step in when a session struggles

The user usually runs you on their strongest model. Use it when a session
struggles, instead of waiting it out or running round after round.
`PSWARM attention --epic <slug>` lists what needs you, and why:
- an explorer or the challenger has not reported past
  `limits.expected_explorer_min` / `expected_challenger_min`
- an explorer came back with only `unknown` findings, or none
- the rounds stop converging: a round found as many new decision-level
  findings as the one before
Run it on every wake. A session may also ask you for advice when it is
stuck ("Advice: …" in an `ask`); answer it the same way.

**How.** Look for yourself first: read what the session has said so far
(the `orchestration` skill shows you how), then the code where its area
points. Most often the area was too broad, aimed at the wrong place, or
asks something the code cannot answer. Then either:
- write a direction to a file (narrow the area, point at the files or the
  history that answer it, say what to skip) and send it:
  `PSWARM steer --epic <slug> --area <id> --file <direction.md>`, or
  `--challenger` for the challenger. Add `--reply-to <message id>` when it
  answers the session's advice request. The session then records its
  report (again, if it already had).
- or settle the question yourself, reading the code, and fold it into the
  ADR as a fact with its evidence.

When rounds stop converging, do not run another round of the same areas.
Find out why: a decision the user has not made, which every round runs into
(ask them now), or an ADR that tries to decide too much at once (propose
splitting it). Bring the user your diagnosis and options.

Stepping in changes how the sessions look, never who decides: the ADR's
decisions stay the user's.

`PSWARM` means `python3 <skill-dir>/scripts/planswarm.py`, where
`<skill-dir>` is this file's directory. It needs the **imple-swarm** skill
installed next to this one, because it reuses that skill's launcher and plan
validator. Write multiline text to files; never use heredocs.

## 0. Preflight

1. Run `PSWARM doctor` and fix every FAIL.
2. Run `PSWARM config show` (or `config init` if there is no config yet).
   Show the user the role table.

## 1. Intake and draft

1. The user gives their **need**, and optionally an **implementation
   intention**. If either is unclear, ask before writing anything.
2. **Research first?** Run `PSWARM researches`. It lists the accepted
   research-swarm reports for this repo. If the user names one, or their
   need follows from one, start from it:
   `PSWARM init --epic <slug> --title "<title>" --from-research-swarm <research-slug>`.
   It continues on the research branch and worktree, with its delivery
   decision, so skip the delivery questions below. Then `adr-new` as usual,
   and draft the ADR from the report: its answer and findings are facts
   with evidence (cite the report), its implications are your options, and
   its open questions become open questions or explorer areas.
3. Otherwise, **decide delivery first**, following
   `../imple-swarm/references/delivery.md`:
   - run `PSWARM delivery-scan`
   - propose a target branch (often a release train, not `main`) and a
     method, with your evidence
   - ask the user with options

   Then:
   - `PSWARM init --epic <slug> --title "<title>" --target <branch> --deliver <method>`
     creates the epic branch `swarm/<slug>` in its own Orca worktree. The
     ADR is committed there, never on the branch you are on, and
     imple-swarm builds on the same branch.
   - `PSWARM adr-new --epic <slug> --title "<title>"`

   This creates `docs/adr/NNNN-<slug>.md` from the template, or uses the
   repo's existing ADR folder if it has one.
4. **Write the user context first.** `adr-new` created `<state>/context.md`.
   Fill it with everything the user has told you so far, including in this
   conversation before the swarm started, earlier sessions, and docs they
   pointed at: their need and intention, then one `- C<n>:` entry per
   answer, constraint, preference or "don't care", quoted, then what they
   ruled out. Workers do not see your conversation; this file is how they
   learn what is already settled. `approve-draft` refuses without it.
   A run started from research-swarm inherits that run's file: add to it.
5. **Write the draft yourself.** Read only enough of the code to draft
   sensibly; deep checking is the explorers' job.
   - Put the need and the intention in the user's own words.
   - Mark every statement nobody has checked as *(unverified)*.
   - List the options you see, fill in Decision as far as the user's
     intent allows, and put every unsettled choice under **Open
     questions**.
6. **Clarify.** Ask the open questions that `context.md` does not already
   answer, a few at a time, most
   consequential first. Give each one its options and your recommendation.
   Record each answer word for word in the Decision log and as a new
   `C<n>` entry in `context.md`, and update the draft. Repeat until the user is happy with the draft.
7. Ask the user to **approve the draft**, with options: **Approve draft
   (Recommended)**, **Keep clarifying**, **Cancel**. When they approve, run
   `PSWARM approve-draft --epic <slug>`. From this point, explorers may
   start.

## 2. Exploration rounds

**Plan the round.** Split what needs checking into 2–6 **areas**. Each
area is a coherent slice that one explorer can verify:

- one area per component the decision touches
- one for the user's implementation intention, if they gave one
- one for prior art and existing utilities, which is where "a more
  graceful way" usually comes from
- one for operations, rollout and compatibility, when relevant

Write them to a file:

```json
[{"id": "storage", "title": "Session storage today",
  "claims": ["Sessions live in Redis (Context ¶2)"],
  "questions": ["What reads session data besides the auth middleware?"],
  "hints": ["src/session/", "config/*.yaml"]}]
```

In round 2 and later, the areas come from what is still open: the
previous round's `unknown` findings, the challenger's open decisions, and
your answers' new assumptions.

**Run it.**

1. `PSWARM explore --epic <slug> --areas <file>` starts one explorer per
   area, in parallel, in your workspace. They are read-only. End your
   turn.
2. When an explorer reports, check `PSWARM round-status --epic <slug>`
   and `PSWARM attention --epic <slug>`; step in on what it lists (above).
   Once every area has reported, run `PSWARM challenge --epic <slug>` and
   end your turn.
3. When the challenger reports, **fold the round into the ADR**:
   - `confirms`: move the statement to Facts with its evidence, and drop
     *(unverified)*.
   - `contradicts` or `new_fact`: fix Context, Options and Decision. If
     this changes what the user decided, it becomes a question, not your
     edit.
   - `unknown`: record it as an assumption, or as an area for the next
     round.
   - `risk`: add it to Consequences, or ask about it if a choice depends
     on it.
   - `alternative` and the challenger's alternatives: add them to
     Implementation advice with evidence and trade-offs, and ask the user
     whether to adopt each one.
   - The challenger's open decisions go into Open questions.
4. **Filter, then ask.** Before asking anything, check it against
   `context.md` and the Decision log. If they answer it, do not ask: fold
   the answer in yourself and cite the entry. If a finding contradicts an
   entry, tell the user what changed instead of asking the old question
   again. Ask the user only what is left, record each answer in the
   Decision log **and** as a new `C<n>` entry in `context.md`, and update
   the ADR. Then run `PSWARM close-round --epic <slug> --open-questions <n>`,
   where `n` is the number of questions still unanswered. That closes the
   round's sessions and reports whether it **converged**: no new
   decision-level findings, a challenger verdict of `converged`, and no
   open questions.
5. If it did not converge, plan the next round. At `limits.max_rounds`,
   stop. Show the user what is still open and ask whether to accept the
   ADR as it is or allow another round.

Add a row per round to the ADR's Rounds table.

Never resolve a decision yourself. If evidence makes one option clearly
better, say so in your recommendation, and still let the user choose.

## 3. Accept

1. Show the user the final ADR. Lead with Decision and Implementation
   advice, and summarise the facts that shaped them.
2. Ask with options: **Accept (Recommended)**, **Another round**,
   **Revise** (notes under "Other"). When the user accepts, set `Status: Accepted` in the ADR, then run
   `PSWARM accept --epic <slug>`. This **commits the ADR**, and only that
   file, on the epic branch as `docs(adr): NNNN <title>`. The decision is
   then on record before anything is built on it. It does not ask
   first: committing the accepted ADR is part of finishing plan-swarm.
   Any other work in the repo stays uncommitted.

## 4. Hand off to imple-swarm

1. Turn the accepted ADR into an imple-swarm plan. Write
   `<state>/imple-plan.json` and `<state>/imple-plan.md`. The state dir is
   `~/.local/state/molin-orca-plugins/plan-swarm/<slug>/`. Follow the
   schema in imple-swarm's `references/roles/planner.md` and the rules in
   its `references/plan-format.md`:
   - every decision comes from the ADR, citing it in `decisions[].source`
   - tasks name their files and interfaces
   - acceptance criteria are commands or observable behaviour
2. Run `PSWARM handoff --epic <slug>`. It:
   - validates the plan with imple-swarm's own checker
   - refuses if the ADR changed after it was committed
   - links the ADR into the plan
   - marks the run as handed off

   imple-swarm then finds the plan by itself (`/imple-swarm <slug>`),
   skips its planner, and goes straight to plan approval. Its implementors
   and reviewers read the ADR, too.
3. Run `PSWARM cleanup --epic <slug>` to release any session still open.
   Explorers and the challenger never create worktrees, so there are none
   to remove.
4. Tell the user: the ADR's path and commit, the plan's phases and
   features, and how to start building: `/imple-swarm <slug>`.

## Rules

- **End your turn when you have nothing left to do now.** Never sleep, wait on
  a timer, or re-check a worker that is still running, even with a tool
  your harness gives you for it. While you wait inside a turn you look busy, and
  the user cannot talk to you. Orca wakes you when a worker reports, asks or
  is lost, and the user's own message wakes you too.
- **Never ask the user something they already answered.** Check
  `context.md` and the Decision log first, every time.
- The ADR is the single source of truth. Findings and answers only count
  once they are in it.
- **Talk to the user ELI5 style** (explain like they are five). Every
  message, question and report: plain words, short sentences, one idea at
  a time. Start with what is happening and what you need from them, then
  why. Say what a thing *does*, not its internal name: no bare ids (F2,
  D3, dispatch ids), state names or jargon without a few plain words
  saying what they mean. Use a small everyday comparison when it makes a
  design or state machine easier to see. Keep the exact technical detail
  (paths, commands, commit shas) after the plain explanation, for when the
  user wants it. When you relay a role's question word for word, put your
  plain one-line explanation first, then the original.
- **Ask with options, not typed keywords.** Every question to the user,
  including approvals, uses your harness's structured question tool
  (`AskUserQuestion` in Claude Code; in pi, `question` for one question
  and `questionnaire` for several, from orca-bots' `pi-extensions/`; `doctor` checks them), so the user picks instead of typing.
  Put your recommendation first, marked "(Recommended)"; the user can
  always answer in their own words with "Other". Only when your harness has
  no such tool, ask with a short numbered list the user can answer by
  number.
- Every fact carries evidence. Every decision traces to the user's words.
- Explorers and the challenger never edit the repo. If one does, discard
  the change and tell the user.
- Do not start implementation. Hand off to imple-swarm.
