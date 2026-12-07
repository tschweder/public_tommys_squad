-- 0016_project_max_changed_files.sql — the project's file cap.
--
-- A project file may name how many files one implementation attempt is allowed
-- to change. The cap is deliberately not a rule for every project:
-- a file that does not name one has no limit, and that is every project that
-- existed before this migration, so nothing they do changes.
--
-- The bootstrap copies the value into the `projects` cache beside the `docs`
-- columns 0006 added and the `architecture` columns 0015 added, and
-- the Scheduler reads it there when it judges an implementation attempt's diff
-- against the commit the attempt started from.
--
-- The column and nothing else. "Over the cap" is an ORDINARY failed attempt:
-- the Scheduler refuses it with the gate `size`, the Task ends in the draft
-- pull request carrying its Failure Report, and the human answers with requeue
-- or cancel. So this migration adds no lifecycle state and
-- no transition — the table in 0002 is unchanged — and it defines no SQL
-- function and grants nothing new: `projects` is already read by the services
-- that need it, and only the bootstrap, as the owner, writes it.

-- 1. The cap, on the project cache --------------------------------------------

-- Nullable on purpose: NULL is "no limit", which is a different answer from
-- any integer and the one every existing project already has. The check keeps
-- a value the file did name honest at the schema's own level: a cap of zero
-- files would refuse every attempt, and a negative one would refuse nothing.
ALTER TABLE projects ADD COLUMN max_changed_files integer
    CONSTRAINT projects_max_changed_files_positive
    CHECK (max_changed_files IS NULL OR max_changed_files >= 1);
