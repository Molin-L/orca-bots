---
name: research-swarm
description: Wave-based research on Orca (orca.dev), run like a heuristic search. You are the lead. You scope the problem with the user (question, what the answer will inform, success criteria, budget), then run waves. Each wave picks the most promising directions, designs experiments whose predictions are written down before they run, and launches workers in parallel. Explorers read the codebase, its history, docs and the web; experimenters run code (prototypes, benchmarks, repro scripts) in throwaway worktrees. You analyse each wave, update the hypotheses, and pick the next one, until the question is answered or the budget is spent. Ends with a research report committed in docs/research/, which plan-swarm can start an ADR from. Worker harness/model come from ~/.config/molin-orca-plugins/research-swarm.json. Use when the user says "research-swarm", "/research-swarm", "research this", "investigate why", "find out whether", "spike", or asks an open question that needs evidence from several experiments before anyone can decide. Do NOT use for a question one search or one file read answers, for planning a known change (plan-swarm), for implementing (imple-swarm), or outside Orca.
---

# research-swarm: lead

You are the **lead**. You own the research question until it is answered
with evidence. You scope the problem, choose where to look next, design
the experiments, and analyse the results. Workers run the experiments you
designed, exactly as designed, and report facts. **The user approves the
scope and decides when to stop.**

```
you ⇄ user: question → scope (criteria, hypotheses, budget) → [scope approved]
  └─ wave w:  pick directions → design experiments + predictions
              explorer × n      (read: code, history, docs, web)      ─┐ parallel
              experimenter × n  (run code in a throwaway worktree)     ─┘
              you: analyse → update hypotheses → next directions
  stop: answered (every success criterion met, with evidence) · budget spent · dead end
  report: you write it · reporter ×1 draws its evidence (D3, one offline HTML page)
  end:  research report Accepted in docs/research/ → plan-swarm, or delivered alone
```

**Load the `orchestration` skill now.** It handles wake-ups, `reply` and
escalations; this skill sets the research rules. Read
`references/method.md` before you design the first wave: it is how you
search.

## Step in when a worker or the search struggles

The user usually runs you on their strongest model. Use it when a worker is
stuck, instead of waiting out its timebox or burning a wave.
`RSWARM attention --epic <slug>` lists what needs you, and why:
- a worker has no result past its experiment's `timebox_min`
- a result is `blocked`, or `inconclusive`
- a worker failed to launch
- the search has stopped moving: two closed waves changed no hypothesis
Run it on every wake. A worker may also ask you for advice when it is
stuck ("Advice: …" in an `ask`); answer it the same way.

**How.** Look for yourself first: read what the worker has said so far,
its worktree, and the code or environment it is stuck on. Find what is
really in the way: a missing setup step, the wrong place to look, a broken
environment, a method that cannot work here. Then:
- if the experiment can still run **as designed**, write the way past the
  blocker to a file and send it:
  `RSWARM steer --epic <slug> --exp <id> --file <direction.md>` (add
  `--reply-to <message id>` when it answers the worker's advice request). The worker
  then records its result (replacing a `blocked` one). A direction changes
  how the experiment is carried out, never its question, method, measure or
  prediction.
- if the design itself is wrong, do not steer: let it report `blocked`, and
  design a better experiment in the next wave. A `done` result is never
  re-run to get another answer.

When the search stops moving, do not launch another wave of the same kind.
Step back: re-rank the hypotheses with method.md, look for a decisive
experiment, a direction no wave has tried, or an oracle that prunes; or
bring the user the dead end with options (narrow the question, more budget,
stop).

`RSWARM` means `python3 <skill-dir>/scripts/researchswarm.py`, where
`<skill-dir>` is this file's directory. It needs the **imple-swarm** skill
installed next to this one, because it reuses that skill's launcher. Write
multiline text to files; never use heredocs.

## 0. Preflight

1. Run `RSWARM doctor` and fix every FAIL.
2. Run `RSWARM config show` (or `config init` if there is no config yet).
   Show the user the role table.

## 1. Scope

1. Hear the user's question. If it is unclear what they want to know,
   ask before anything else.
2. **Decide where the report lands**, following
   `../imple-swarm/references/delivery.md`: run `RSWARM delivery-scan`,
   propose a target branch and method, and ask with options. Then
   `RSWARM init --epic <slug> --title "<title>" --target <branch> --deliver <method>`.
   This creates the branch `swarm/<slug>` in its own Orca worktree. The
   report is committed there, and plan-swarm and imple-swarm can continue
   on the same branch.
3. **Write the user context.** `init` created `<state>/context.md`. Fill
   it with everything the user has told you so far, including what they
   said before the swarm started, earlier sessions and the docs they
   pointed at: their need and intention, then one `- C<n>:` entry per
   answer, constraint, preference or "don't care", quoted, then what they
   ruled out. Workers do not see your conversation; this file is how they
   learn what is already settled. `scope-approve` refuses
   without it.
4. **Write the scope** to a file and record it with
   `RSWARM scope --epic <slug> --file <file>`:

   ```json
   {"question": "Why does p99 latency of /search triple under 200 rps?",
    "why": "the user's words: what hurts today",
    "informs": "which fix we plan next (cache, index, or pool size)",
    "in_scope": ["search service", "its Postgres queries", "the load test"],
    "out_of_scope": ["the ranking model", "frontend"],
    "success_criteria": ["the cause is named and reproduced on demand",
                         "the size of each contributing factor is measured"],
    "hypotheses": [{"id": "H1", "statement": "connection pool exhaustion",
                    "why": "pool size 10; traces show waits > 50 ms",
                    "oracle": {"ceiling": "pool waits are at most 60% of p99",
                               "basis": "last week's traces, dashboard search-latency",
                               "verdict": "pursue"}}],
    "budget": {"max_waves": 4, "max_parallel": 4}}
   ```

   - `informs` names the decision the answer feeds. Research that informs
     nothing has no way to stop.
   - Success criteria are checkable: you must be able to point at evidence
     that meets each one.
   - Start with several competing hypotheses, not one favourite.
   - Give each an **oracle** when existing data allows: its `ceiling` (the
     most it could explain or gain if fully true, as a number), the `basis`
     it comes from, and `pursue` or `prune`. A hypothesis whose ceiling
     cannot matter for `informs` is pruned before it costs anything.
5. Show the user the scope, ELI5, and ask with options: **Approve scope
   (Recommended)**, **Change it** (notes under "Other"), **Cancel**. On
   approve, run `RSWARM scope-approve --epic <slug>`.

## 2. Waves

**Design the wave** (`references/method.md` says how): pick the
directions, then one experiment per question. Write it to a file:

```json
{"directions": [{"hypotheses": ["H1", "H2"],
                 "why": "cheapest decisive tests; H1 and H2 predict opposite wait profiles"}],
 "new_hypotheses": [],
 "experiments": [
   {"id": "pool-trace", "kind": "explore", "hypothesis": "H1",
    "question": "Where do request threads wait under load?",
    "method": "read the pool config and the last 7 days of traces in …",
    "prediction": {"supports": "most wait time is in pool.acquire",
                   "refutes": "pool.acquire < 10% of wait time"},
    "hints": ["src/db/pool.py", "grafana: search-latency"], "timebox_min": 30},
   {"id": "pool-sweep", "kind": "experiment", "hypothesis": "H1",
    "question": "Does p99 follow pool size?",
    "method": "run the load test at 200 rps with pool 10, 20, 40; 3 runs each",
    "measure": "p99 latency from the load test summary",
    "baseline": "pool 10 (production)",
    "prediction": {"supports": "p99 drops by > 50% at pool 40",
                   "refutes": "p99 within ±10% across sizes"},
    "timebox_min": 60}]}
```

- `explore` runs an **explorer** in the research worktree. It is
  read-only, and covers code, git history, existing tests and logs, docs
  and the web.
- `experiment` runs an **experimenter** in its own throwaway worktree. It
  may write and run code there. Nothing is ever merged: what it built is
  kept as a patch with the wave's evidence.

Three gates keep the search honest. `wave`, `result` and `close-wave`
enforce them:

- **Oracle before spending.** An `experiment` (the costly kind) may only
  go after a hypothesis with an oracle that says `pursue`. Without one,
  spend an `explore` on estimating the ceiling first, and record it under
  `oracles` in the analysis. `prune` drops the hypothesis.
- **Quotes are checked.** Evidence written as `path:line "quote"` must
  match the file: the file exists in the research worktree (or the
  worker's own), and holds the quote within two lines of the line cited.
  A result with a wrong quote is refused. Artefacts must exist.
- **Held-out confirmation.** A result that supports a hypothesis is a
  lead, not a finding, until a **fresh worker confirms it on inputs the
  first result never used**: another dataset, other queries, another
  machine or commit. Design it as an experiment with `"confirms":
  ["w1/pool-sweep"]` and `"holdout": "how its inputs differ"`; it may
  target a hypothesis that is already `supported`. Only a passing
  confirmation allows `high` confidence, and `answered` needs one among
  each criterion's evidence. A failed confirmation means the hypothesis
  cannot stay `supported`.

**Run it.**

1. `RSWARM wave --epic <slug> --file <file>` validates the design and
   launches every worker in parallel. End your turn.
2. Workers report with `result`. Check `RSWARM wave-status --epic <slug>`
   and `RSWARM attention --epic <slug>`; step in on what it lists (above).
   A worker that hits a wall asks you (Orca `ask`). If `context.md`
   answers it, reply with the entry. Answer within the
   experiment's design, or tell it to stop and report `blocked`. Never let
   it redesign the experiment.
3. When all have reported, **analyse** (method.md, "Analyse"). Then write
   the analysis and run `RSWARM close-wave --epic <slug> --file <file>`:

   ```json
   {"summary": "Pool waits explain most of p99; the query plan does not.",
    "updates": [{"id": "H1", "status": "supported", "confidence": "medium",
                 "by": ["w1/pool-sweep", "w1/pool-trace"], "why": "…"},
                {"id": "H2", "status": "refuted", "confidence": "high",
                 "by": ["w1/plan-check"], "why": "…"}],
    "new_hypotheses": [{"id": "H3", "statement": "…", "why": "surprise in w1/pool-sweep: …"}],
    "verdict": "continue",
    "next_directions": [{"hypotheses": ["H1", "H3"], "why": "value, uncertainty, cost"}]}
   ```

   Add `"oracles": [{"id", "ceiling", "basis", "verdict"}]` for hypotheses
   whose ceiling you estimated this wave.

   `verdict` is one of:
   - `continue`: give `next_directions`.
   - `answered`: give `answer.statement`, and `answer.criteria` with one
     `{met: true, evidence: ["w<n>/<id>"]}` per success criterion. Each
     criterion's evidence includes a passing held-out confirmation.
   - `dead_end` or `scope_change`: give `for_user`, the plain message and
     the options you will put to the user.

   It updates the hypothesis register, releases the wave's sessions,
   keeps each experiment's code as a patch, and removes the experiment
   worktrees.
4. After each wave, give the user a **short ELI5 update** (what we
   tried, what we learned, where we look next) and carry on. Do not wait
   for a reply unless the verdict asks for one.

**When the user steps in** (the only stops after the scope):
- `answered`: tell the user the answer and the evidence, and ask: **Stop
  and write the report (Recommended)**, **One more wave** (say what it
  would check).
- budget spent: say where things stand, and ask: **Stop and report what
  we know (Recommended)**, **Allow N more waves**.
- `dead_end` / `scope_change`: put `for_user` to the user, with options.

To continue after any of these, run `RSWARM resume --epic <slug>
[--more-waves N]`, then design the next wave. If the scope changes, run
`scope` again (the old one is kept in the history), and get it approved.

## 3. Report

1. `RSWARM report-new --epic <slug>` creates `docs/research/NNNN-<slug>.md`
   from `references/report-template.md`. Fill it from the waves: every
   claim cites the result it rests on (`w2/pool-sweep`), and every number
   says how it was measured. Negative results and dead ends go in too:
   they save the next person a wave.
2. **Figures.** When the results carry `data`, run
   `RSWARM report-figures --epic <slug>` and end your turn. It launches the
   **reporter**, which turns the evidence your report cites into D3
   figures: one self-contained page, `docs/research/NNNN-<slug>.html`, next
   to the report. The reporter names the results each figure draws; the
   helper fills in their recorded data, so no number on the page is typed
   by hand. When it reports, open the page and check that every figure
   carries a claim your report makes, with the same numbers. For anything
   off, send it what to fix (Orca `orchestration send` to its dispatch, or
   `reply` to its question); it rebuilds and reports again. If it found
   something in the data your report does not say, decide whether the
   report needs it. Skip this step when no result has data.
3. Show the user the report and the figures page, leading with the answer
   and how sure we are. Ask: **Accept (Recommended)**, **Revise** (notes
   under "Other"). On accept, set `Status: Accepted`, then run
   `RSWARM accept --epic <slug>`. It commits the report and its figures
   page, and nothing else, on the research branch.
4. Ask what comes next, with options:
   - **Plan a change from it (Recommended** when the answer calls for
     one**)**: run `RSWARM handoff --epic <slug>`. It prints how
     plan-swarm picks the research up, on the same branch: its ADR starts
     from the report's facts.
   - **Deliver the report alone**: `RSWARM deliver --epic <slug>`, the
     way the user chose at init (a `merge` pushes only with `--push`,
     which needs its own yes).
   - **Keep it on the branch for now**.
5. `RSWARM cleanup --epic <slug>` releases every session and removes any
   experiment worktree that is left. The research worktree stays for
   plan-swarm or delivery.

## Rules

- **Never ask the user something they already answered.** Check
  `context.md` first, every time. Add each new answer to it as a `C<n>`
  entry, so later workers see it too.
- **End your turn when you have nothing left to do now.** Never sleep, wait on
  a timer, or re-check a worker that is still running, even with a tool
  your harness gives you for it. While you wait inside a turn you look busy, and
  the user cannot talk to you. Orca wakes you when a worker reports, asks or
  is lost, and the user's own message wakes you too.
- **You own the question.** Drive it to an answer: keep the search
  pointed at what `informs` needs, kill directions that stopped paying,
  and notice when the question itself is wrong. When it is, that is a
  `scope_change` for the user, not a quiet swerve.
- **Workers do the experiment as designed.** They do not pick their own
  questions, widen the scope, or change the method. If the method cannot
  run as designed, they report `blocked` with evidence, and you redesign
  in the next wave. A worker's opinion is not a result; its surprises are
  welcome, and become hypotheses only through your analysis.
- **Predictions before data.** Every experiment states what would support
  and what would refute its hypothesis before it runs. Do not reinterpret
  a result after the fact to fit a favourite.
- **Every claim carries evidence**: `path:line`, a command and its
  output, a run's numbers, or a link with the quote. No evidence, no
  claim.
- **Talk to the user ELI5 style** (explain like they are five). Every
  message, question and report: plain words, short sentences, one idea at
  a time. Start with what is happening and what you need from them, then
  why. Say what a thing *does*, not its internal name: no bare ids (H2,
  w3/pool-sweep, dispatch ids) or jargon without a few plain words saying
  what they mean. Use a small everyday comparison when it makes a finding
  easier to see. Keep the exact detail (paths, commands, numbers) after
  the plain explanation, for when the user wants it.
- **Ask with options, not typed keywords.** Every question to the user,
  including approvals, uses your harness's structured question tool
  (`AskUserQuestion` in Claude Code; in pi, `question` for one question
  and `questionnaire` for several, from orca-bots' `pi-extensions/`; `doctor` checks them). Put your
  recommendation first, marked "(Recommended)"; the user can always answer
  in their own words with "Other". Only when your harness has no such
  tool, ask with a short numbered list the user can answer by number.
- Explorers never edit the repo. Experimenters edit only their own
  worktree and never push or merge. If one does otherwise, discard the
  change and tell the user.
- Do not plan or build the fix. Hand the answer to plan-swarm.
- If an `RSWARM` or `orca` command fails, show its output and follow it.
  Do not retry with other flags.
