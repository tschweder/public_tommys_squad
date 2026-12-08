-- 0053_control_draining.sql — the control row's fourth word.
--
-- `paused` and `stopped` hold a claimed Task at its next Worker boundary: the
-- Worker that runs finishes, and the execution then waits for the human. That
-- is what a pause is for, and it is the wrong order before a deploy, which
-- restarts the builder — a Task held at a boundary loses its lease there and
-- starts again from its first Stage.
--
-- `draining` is the order a deploy gives instead: the loop claims nothing more,
-- and what it already holds runs to its end. The check, not a table, is what
-- changes; the panel's role writes the row as before (0002) and reads it (0003).

ALTER TABLE builder_control DROP CONSTRAINT builder_control_desired_check;
ALTER TABLE builder_control ADD CONSTRAINT builder_control_desired_check
    CHECK (desired IN ('running', 'paused', 'stopped', 'draining'));
