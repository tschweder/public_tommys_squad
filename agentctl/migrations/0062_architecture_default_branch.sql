-- 0062_architecture_default_branch.sql — an Architecture Snapshot of the default branch.
--
-- A snapshot was taken only when a Task was claimed, from that Task's starting
-- commit, so the Planner's `architecture` tool had nothing to read while a
-- project was being planned — before its first Task, when the model matters
-- most. The builder now also records one at each new default-branch head of an
-- opted-in project, in the same pass and from the same export as the Project
-- Outline and the Decision Record (agentctl/outline_refresh.py).
--
-- Such a row belongs to no Task and no claim: `task_id` and `epoch` are NULL
-- together, and a claim's row names both, as it always did. Nothing else
-- changes — the table stays insert-only and its grants are 0015's.

ALTER TABLE architecture_snapshots
    ALTER COLUMN task_id DROP NOT NULL,
    ALTER COLUMN epoch DROP NOT NULL,
    ADD CONSTRAINT architecture_snapshots_task_and_epoch
        CHECK ((task_id IS NULL) = (epoch IS NULL));
