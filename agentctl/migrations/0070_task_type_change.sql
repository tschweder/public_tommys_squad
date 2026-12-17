-- 0070_task_type_change.sql — a fourth Task type: `change`.
--
-- A rule the owner replaces makes existing tests wrong. Until now any Task
-- could change an existing test that was red first, and remove one its
-- Specification listed. Now exactly one type may retire a test: a `change`
-- Task has the Stages of a `feature`, proves what a `feature` proves, and may
-- besides change or remove an existing test; a `feature` leaves every existing
-- test as it is. The rules are the Scheduler's; the queue holds the word, and
-- the word is part of the Specification the owner approves.

ALTER TABLE tasks DROP CONSTRAINT tasks_task_type_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_task_type_check
    CHECK (task_type IN ('feature', 'change', 'refactor', 'protected'));
