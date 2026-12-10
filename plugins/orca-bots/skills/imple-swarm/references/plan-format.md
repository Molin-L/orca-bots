# plan.json format

The planner's brief (`roles/planner.md`) has the full schema and an
example. `swarm.py plan-check` enforces:

- `epic`, `goal` and at least one phase are present.
- Phase and feature ids are unique and match `[A-Za-z0-9._-]+`.
- Every feature has `title`, `goal`, `acceptance` and `tasks`.
- `estimate_min` (optional, a positive integer): minutes one implementor
  should take, review included. The coordinator steps in when a feature
  runs past it (default: `limits.expected_feature_min`).
- `depends_on` names only features in **earlier** phases. Features in the
  same phase run in parallel, so they never depend on each other.
- Overlapping `scope` paths inside one phase cause a warning. The planner
  treats it as an error unless the overlap is read-only.

How the plan runs:

- Phases run in order. Each phase ends with the coordinator merging its
  passed features into the epic branch, and only then is the next phase
  ready.
- Each feature gets one implementor in its own child worktree, branched
  from the epic branch at the moment it starts. That implementor does all
  of the feature's tasks in order, one commit per task.
- Each feature then gets up to `max_review_rounds` reviews. Every
  `changes_requested` goes back to the same implementor.
