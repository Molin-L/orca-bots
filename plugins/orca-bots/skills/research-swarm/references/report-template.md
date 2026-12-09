# {{NUMBER}}. {{TITLE}}

- **Status**: Draft
- **Date**: {{DATE}}
- **Research run**: research-swarm `{{EPIC}}`

## Question

{{QUESTION}}

Why it matters, and the decision this answer informs, in the user's words.

## Answer

The answer in two or three plain sentences, and how sure we are (low,
medium or high confidence), and why.

| Success criterion | Met | Evidence | Confirmed on held-out inputs by |
|---|---|---|---|

## Findings

One subsection per finding that supports the answer. Each states the
fact, the numbers, and the results it rests on (`w2/pool-sweep`), with
the method in one line.

## What we ruled out

Hypotheses that were refuted or dropped, and the evidence. These save the
next person a wave.

## Open questions

What is still unknown, how much it matters, and the experiment that would
settle it.

## Hypotheses

| ID | Hypothesis | Oracle (ceiling) | Final status | Confidence | Evidence |
|---|---|---|---|---|---|

## Waves

| Wave | Directions and why | Experiments | What we learned |
|---|---|---|---|

## Method and reproducibility

The environment (commits, versions, machines), the tools, and how to run
each experiment again. Experiment code is kept as patches in the research
state dir; name the ones that matter.

## Implications

What this means for the decision in "Question": the options it opens or
closes. This is input for an ADR, not a decision.
