-- 0068_specification_hint.sql — a failed Task may carry the hint "possible
-- Specification problem".
--
-- A Task whose Specification cannot be met fails like any other: its attempts
-- are model failures, and a failed Task keeps that class. When every failed
-- attempt of the position whose budget ran out shows the same one of three
-- patterns — a `feature` whose test attempt changed or removed an existing
-- test, an implementation attempt with every test of the Task green and the
-- same existing tests red, the criteria gate naming the same criterion without
-- a test — the Scheduler adds a hint, computed from the gates' own results and
-- never from a model's words, worded as a possibility.
--
-- The hint is kept on the Task with what it rests on: the pattern, the tests or
-- the criteria it names, the attempts, the position, the execution's epoch and
-- the words. The builder writes it, fenced by its claim, when the Task ends
-- failed — the hint or NULL, so a later failure without one clears an earlier
-- one. Nothing reads it to decide a retry, a budget, a state or a verdict; a
-- requeue leaves it in place, because the next execution's Workers are told it.

ALTER TABLE tasks ADD COLUMN specification_hint jsonb;

-- The builder's column-level grant on `tasks` (0002) names every column it may
-- write; this one joins the list. Every role that reads `tasks` reads it.
GRANT UPDATE (specification_hint) ON tasks TO tomsquad_builder;
