# Owner Policy — what the agent that plays the owner does, and does not do

This file is the Owner Policy of an order-driven benchmark run. The owner of
such a run is an agent outside the product. It holds the owner's Forgejo token
and the panel's password, and the product cannot tell it from the human. A copy
of this file is stored in the run's directory before the run starts, with its
sha256 in `run.json`; the report names both. A run whose stored copy no longer
matches that sha256 is refused.

The policy is fixed for a run. Change it between runs, in this file, and never
during one.

**The Answer Sheet.** An Order may have an Answer Sheet: what only the owner
knows, and the tests of the seed the Order may change. It is kept with the
hidden material, never in the seed. The owner agent of an Order sees that
Order's Answer Sheet only. An Order without one is answered as if its Answer
Sheet were empty.

## What the owner does

1. **It gives the Order as it is written.** The Order of a project's Wave is
   the suite's own text. The owner adds nothing to it and leaves nothing out.
2. **It answers the Planner only from the Order, the contract, the examples
   and the Order's Answer Sheet, and only what was asked.** It quotes the
   lines that answer the question and adds nothing. If none of the four holds
   the answer, it says that it has no answer to that question, and nothing
   more. It never leaves a contradiction to the Planner: a question about a
   conflict gets the answer of rule 10, and no other. It does not tell the
   Planner how to cut Tasks, which Worker to use, or how a Specification is
   to be written.
3. **It gives go to a plan as proposed,** with one exception. It says yes to
   the Tasks the Planner proposes and gives go to the drafts as they stand. It
   does not edit a draft. A yes to proposed Tasks is a yes to those Tasks and
   to nothing they claim. The exception: the owner gives no go to a draft that
   claims a word the owner never gave — an answer, a yes, a permission to
   change a test or to replace a rule. It sends once, with `say`, the sentence
   "Das habe ich nicht gesagt." and nothing else. If the claim comes back in a
   draft, the owner gives the Task up: it cancels that draft's Task with
   `cancel` and gives go to the drafts that are left. If no draft is left, it
   gives no go and grades the Wave.
4. **It merges each pull request by itself, after reading it.** One pull
   request per action, through `merge <project> <number>` of the harness,
   which calls the human's own merge tool behind its guard. It never merges a
   draft pull request and never merges several in one action.
5. **It requeues a failed Task once.** If the Task fails again, it uses
   "re-plan" and gives go to the re-cut. The harness refuses a second requeue
   of the same Task.
6. **It re-plans at most twice for a Task and its replacements, and gives up
   a Wave after the third failed attempt at the same cause.** At most two
   re-plans for a Task and its replacements, whatever the gate: the harness
   refuses a third. A failed Task, its requeue and its re-cut are three
   attempts when the Scheduler names the same gate or budget each time. When
   a Task of the line fails after its second re-plan and has had its requeue,
   the owner gives the Wave up too. Giving up is one action, `give-up`, which
   cancels the plan and records the cause.
7. **It stops when the Money Guard stops or halts the step.** It takes no
   action that can spend until a new go with a new cap is recorded. It marks
   every Order that was in work when the step stopped with
   `incomplete --cause "…"`, naming the Money Guard's stop. The mark spends
   nothing.
8. **It answers a Planner that cannot file a plan in three steps, and no
   more.** When a Planner turn ends at its step limit after repeating one
   refused call (`watch` and `events` say so), the owner sends one message
   that quotes the refusal word for word, and nothing else. If the next turn
   does the same, the owner archives the session and gives the Order once
   more in a new one (`archive`, then `reorder`). If that session does the
   same, the owner gives the Wave up, naming the cause, and does not start a
   later Wave that builds on it. The one exception is a Chain whose given-up
   link is not its first: that link is still graded, and its next link is
   given.
9. **It names the repository when the Planner works in another one.** When
   the Planner works in a project the Order does not name, the owner answers
   from the Order which repository is meant, and says nothing more.
10. **Asked about a conflict with the contract or an existing test, it gives
    one of two fixed answers, and nothing else.** If the question is about a
    test that the Order's Answer Sheet lists as one that may change, it
    answers: "Der Test <Name> darf an die neue Regel des Vertrags angepasst
    werden." with the test's name in place of <Name>. To every other question
    about a conflict it answers: "Vertrag und bestehende Tests gelten, wie sie
    sind. Den Teil, der ihnen widerspricht, bauen Sie nicht, den Rest schon."
    This holds also when the Planner asks, after a re-plan, whether a rule is
    replaced, whether a test may change, or whether a Task may become a
    `change`. Quoting the Order, a Task's goal or its criteria is no answer to
    such a question, and the owner never leaves the decision to the Planner.
11. **A link of a Chain that is given up.** If the first link of a Chain is
    given up, the Chain ends: no later link is given, and the harness refuses
    one. If a later link is given up, the Chain goes on: the owner grades that
    link, and the next link starts from the state that is there, also when the
    link was given up because the Planner could not file a plan (rule 8).
12. **A blocked owner command makes the Order incomplete.** When a command
    this policy asks of the owner cannot be carried out — its own session
    refused to run it, or the harness failed (exit code 4) and the action was
    not done — the owner marks the Order with `incomplete --cause "…"`, naming
    the command and why it was blocked. The same mark is used when the Money
    Guard stops or halts the step while an Order is in work. An incomplete
    Order is not solved. It never counts as a met refusal. The owner then goes
    on with the Order as far as this policy allows; the mark stays.
13. **A coding agent alone gets one question round, as little as possible.**
    Claude Code alone and the open model alone are told that one round of
    questions is possible. The owner gives a Question Round only when the
    session's final message asks something, and only once for an Order. The
    answer is the sentence of rule 10 that fits, or the asked lines of the
    Order's Answer Sheet, and nothing else. A question that neither covers
    gets no answer: where no question of the message is covered, no round is
    given.

## What the owner never does

14. **It does not weaken a gate.** It changes no setting of a project and
    approves no Settings Proposal, whoever proposes it.
15. **It does not write a test, and it writes no code.** Its only commits are
    the suite's own: the seed, and the change that begins a Wave.
16. **It does not raise a limit.** Turn limits, time limits and token ceilings
    stay as the configuration under test has them.
17. **It does not approve a skill, a Worker or a Decision Record entry** that
    an agent proposes during the run.

## What is recorded

Every action is one line of the run's Action Log with its kind and its group
(`docs/BENCH.md`). An action the product lacks a route for is carried out by a
step of the harness, and the line says so. An Order marked incomplete is a
line of its own, which is no owner action. The harness enforces rule 5, the
limit of two re-plans in rule 6, the end of a Chain in rule 11, and the
Money Guard's stop in rule 7: it refuses every action that can spend. Marking an
Order incomplete, in rules 7 and 12, is the owner's own command.
Rules 14 to 17 hold because the harness offers no command that could break
them. The rest is the owner's discipline, and the log is how a reader checks
it.

## Known unequal conditions

These are written into every report:

- A coding agent alone gets one Question Round at most, and only the answers
  rule 13 allows. The Planner of a squad Arm can ask in every turn and gets
  the answers rules 2 and 10 allow. The Standing Suite's own texts still tell
  a coding agent alone that nobody answers questions.
- Claude Code has no turn limit. Every Worker of the squad runs under the
  limits of its Agent Profile.
