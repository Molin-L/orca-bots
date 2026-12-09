# {{NUMBER}}. {{TITLE}}

- **Status**: Proposed
- **Date**: {{DATE}}
- **Planning run**: plan-swarm `{{EPIC}}`

## Need

The user's need, in their own words. Do not paraphrase it into a solution.

## Implementation intention

The user's intended approach, if they gave one, in their words. Write "None
given" if they did not. Exploration may confirm it, refine it, or argue
against it with evidence.

## Context

What exists today, as it bears on this decision. In the draft, mark each
statement that nobody has checked yet with *(unverified)*. Exploration
replaces those marks with links to findings.

## Decision drivers

The constraints and qualities that decide between options: correctness,
compatibility, performance budgets, operational limits, team conventions.

## Options considered

### Option A: …

How it works, what it touches, pros, cons, evidence.

### Option B: …

## Decision

The chosen option, stated so that an implementor has nothing left to
decide. Cover:

- interfaces and signatures
- data shapes, schemas and wire formats
- files and modules touched
- error behaviour
- migration and rollout
- what is explicitly out of scope

## Consequences

What becomes easier, what becomes harder, and the follow-up work this
creates.

## Facts

Statements exploration checked, each with its evidence.

| # | Fact | Evidence | Round |
|---|---|---|---|

## Assumptions

Statements still unverified, and why each is acceptable. The ADR is not
accepted while an assumption affects a decision.

## Open questions

Questions for the user. Each one names the options and the coordinator's
recommendation. A question is removed from this list once the user answers
it, and the answer is recorded in the Decision log.

## Decision log

| Date | Question | Answer (user's words) | Effect on the ADR |
|---|---|---|---|

## Implementation advice

Advice from exploration and the challenge reviews: ways to implement the
decision that are simpler or fit the codebase better than the user's
intention. Each item carries its evidence, its trade-offs, and whether the
user adopted it.

## Implementation behaviours

Filled in by imple-swarm when each phase merges. It lists behaviour the
implementing agents added that this ADR did not decide: implicit state
machines, fallbacks, unstated choices. Each one shows its class, and for a
decision, the user's answer. Do not write here during planning.

## Rounds

| Round | Areas | New decision findings | Challenge | Converged |
|---|---|---|---|---|
