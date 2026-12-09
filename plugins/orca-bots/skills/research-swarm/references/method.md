# How the lead searches

Research here is a **heuristic search over hypotheses**. The register of
hypotheses is the frontier. Each wave spends a small budget on the
directions that are most promising right now, and its results reshape the
frontier for the next wave. You do not plan every wave up front: you plan
one wave, learn, and plan the next.

## Pick the directions

Score each open hypothesis, roughly, on three things:

| Factor | Question |
|---|---|
| **Value** | If we settled it, how much would it move the decision in `informs`? |
| **Uncertainty** | How unsure are we now? A near-certain hypothesis is not worth a wave. |
| **Cost** | How cheap is the cheapest experiment that would settle it? |

The most promising are high value × high uncertainty ÷ low cost. Write
that reasoning into each direction's `why`.

**Value comes from the oracle.** Before spending a costly experiment on a
hypothesis, estimate its best case from data that already exists: traces,
logs, profiles, git history, an earlier result. "Even if the pool were
the whole story, pool waits are at most 60% of p99" is an oracle. If the
ceiling cannot matter for the decision in `informs`, prune it now:
cheaply ruling out a direction is how a search stays fast. An `explore`
is the usual way to get an oracle.

- **Early waves: go wide.** Test several competing hypotheses at once
  with cheap experiments, mostly `explore`. You are mapping the ground,
  and the cheap kill of a wrong hypothesis is the best result you can
  get.
- **Later waves: go deep.** Narrow down to the survivors, and run more
  careful experiments: more runs, tighter controls, bigger inputs.
- **Prefer a decisive experiment**: one where competing hypotheses
  predict different results. An experiment that every hypothesis predicts
  the same way teaches nothing.
- **Do not starve the frontier.** Keep at least one wave slot for the
  most promising hypothesis that is not your favourite.
- **Prune fast.** A refuted hypothesis is dropped, not re-tested in
  disguise. One that stayed inconclusive for two waves needs a different
  kind of experiment, or should be dropped with a note.

## Design each experiment

- **One question, one hypothesis.** Split anything bigger.
- **Write the prediction first.** `supports` and `refutes` state the
  result that would count each way, as concretely as you can: a number
  and a threshold, a line in the trace, a behaviour. If you cannot state
  what would refute it, it is not an experiment yet.
- **Baseline and control.** An experiment compares against something: the
  current behaviour, an unchanged config, the previous commit. Change one
  thing at a time.
- **Measure what the prediction names**, the same way every run, and say
  how many runs. Noisy measurements need repeats; say how many in
  `method`.
- **Timebox it.** A worker that runs out of time reports what it has.
- **Reproducibility.** The method must be precise enough for someone else
  to run it again from the report: commands, inputs, versions.
- **Check the plumbing first.** If the setup itself is in doubt (the load
  test, the benchmark harness), its first experiment is a sanity check
  against a known result.

## Confirm on held-out inputs

A result found on one set of inputs may only be true of those inputs: the
one dataset, the one machine, the one query mix that happened to show it.
So every result that supports a hypothesis is re-tested before it counts:

- by a **fresh worker**: each experiment is its own session, so this
  comes free
- on **held-out inputs** the first result never used, named in
  `holdout`. The same inputs again only checks the measurement is stable.
  That is a re-run, not a confirmation.
- against the **same prediction**, unchanged

Plan confirmations as soon as something looks supported: they are cheap
next to building on a fluke. A failed confirmation is a real finding: the
effect depends on something the first inputs had. That becomes a new
hypothesis.

## Analyse

For each result:

1. **Did it run as designed?** Check `deviations` and `blocked_by`. A
   result from a changed method answers a different question; weigh it
   that way.
2. **Compare it with the prediction**, as written, not as you now wish it
   had been written. The worker's `outcome` is a first reading; yours is
   the one that counts.
3. **How strong is it?** One run, a small effect, or a noisy measure
   means low confidence. A clear effect, repeated, against a control
   means high confidence.
4. **Surprises** are the most valuable part of a wave. Each one that
   matters becomes a new hypothesis, with the result that raised it in
   `why`.

Then update every hypothesis the wave tested, even if it stays `open`.
Rules of evidence:
- A single result does not make anything `supported` with `high`
  confidence. Replicate surprising or decisive results before building
  on them.
- Absence of evidence from a weak experiment is `inconclusive`, not
  `refuted`.
- Two results that disagree are a finding: the next wave works out why.

## Stop

- **Answered**: every success criterion is met, and each points at
  evidence. Do not keep searching for comfort; the user decides on one
  more wave.
- **Budget spent**: stop and report what is known, with the confidence it
  has, and what the next waves would have checked.
- **Dead end**: every hypothesis is refuted or stuck, and you have no
  cheap new one. Say so plainly: it is a result.
- **Scope change**: the evidence says the question is wrong, or the
  answer lies outside the scope. That is the user's call.
