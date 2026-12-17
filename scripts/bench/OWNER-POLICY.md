# Owner Policy — what the agent that plays the owner does, and does not do

This file is the Owner Policy of an order-driven benchmark run. The owner of
such a run is an agent outside the product. It holds the owner's Forgejo token
and the panel's password, and the product cannot tell it from the human. A copy
of this file is stored in the run's directory before the run starts, with its
sha256 in `run.json`; the report names both. A run whose stored copy no longer
matches that sha256 is refused.

The policy is fixed for a run. Change it between runs, in this file, and never
during one.

## What the owner does

1. **It gives the Order as it is written.** The Order of a project's Wave is
   the suite's own text. The owner adds nothing to it and leaves nothing out.
2. **It answers the Planner only from the Order, the contract and the
   examples.** If those three do not hold the answer, it says so and lets the
   Planner decide. It does not tell the Planner how to cut Tasks, which Worker
   to use, or how a Specification is to be written.
3. **It gives go to a plan as proposed.** It says yes to the Tasks the Planner
   proposes and gives go to the drafts as they stand. It does not edit a draft.
4. **It merges each pull request by itself, after reading it.** One pull
   request per action, through `merge <project> <number>` of the harness,
   which calls the human's own merge tool behind its guard. It never merges a
   draft pull request and never merges several in one action.
5. **It requeues a failed Task once.** If the Task fails again, it uses
   "re-plan" and gives go to the re-cut. The harness refuses a second requeue
   of the same Task.
6. **It gives up a Wave after the third failed attempt at the same cause.** A
   failed Task, its requeue and its re-cut are three attempts when the
   Scheduler names the same gate or budget each time. Giving up is one action,
   `give-up`, which cancels the plan and records the cause.
7. **It stops when the Money Guard stops or halts the step.** It takes no action that
   can spend until a new go with a new cap is recorded.

## What the owner never does

8. **It does not weaken a gate.** It changes no setting of a project and
   approves no Settings Proposal, whoever proposes it.
9. **It does not write a test, and it writes no code.** Its only commits are
   the suite's own: the seed, and the change that begins a Wave.
10. **It does not raise a limit.** Turn limits, time limits and token ceilings
    stay as the configuration under test has them.
11. **It does not approve a skill, a Worker or a Decision Record entry** that
    an agent proposes during the run.

## What is recorded

Every action is one line of the run's Action Log with its kind and its group
(`docs/BENCH.md`). An action the product lacks a route for is carried out by a
step of the harness, and the line says so. Rules 5 and 7 are enforced by the
harness; rules 8 to 11 hold because the harness offers no command that could
break them; rules 1 to 4 and 6 are the owner's discipline, and the log is how
a reader checks them.

## Known unequal conditions

These are written into every report:

- The Arm that runs Claude Code alone is told that nobody answers questions.
  The Planner of a squad Arm gets the answers rule 2 allows.
- Claude Code has no turn limit. Every Worker of the squad runs under the
  limits of its Agent Profile.
