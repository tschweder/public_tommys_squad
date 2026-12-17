-- 0090_starter_pulls.sql — the starter pull request of a new project.
--
-- The number stands above every migration other branches of this round took;
-- whoever merges them renumbers it, and EXPECTED_SCHEMA_VERSION follows the
-- highest file.
--
-- A project created from now on keeps documentation and an Architecture Model,
-- and it needs their files: the docs directory and one Structurizr workspace at
-- the model's path. Creating the project asks for one pull request that adds
-- them; the builder opens it with the Bot Account, and the owner merges it or
-- closes it. Nothing here merges.
--
-- A row is that request and what came of it, the pattern of the Decision
-- Record proposals (0063): the owner's connection that learns a new project
-- inserts it, and the builder answers it. `state` is what the builder did and
-- what the forge said of the pull request:
--
--   pending   asked for and not opened yet; `error` says why the last try failed
--   opened    the pull request is open (or merged: the files decide that)
--   closed    the owner closed it without merging it
--   present   the default branch already held the files, so none was opened
--
-- Whether the files are on the default branch is never a flag set once. The
-- builder reads it at each new default-branch head from the export it renders
-- the Project Outline from (`read_commit`, `docs_present`, `model_present`),
-- and the Scheduler reads it at each claim from the Task's own starting
-- commit. Until they are there the project runs as one without documentation
-- and without a model.
--
-- **The grants are the lock.** The owner inserts (the panel's create holds the
-- owner's password for that one connection). The builder reads every row and
-- updates the answer and reading columns and nothing else. The panel reads, for
-- the Task view, and the Planner reads. No role deletes a row; a project removed from the queue takes
-- its row with it.

CREATE TABLE starter_pulls (
    project_id bigint PRIMARY KEY REFERENCES projects ON DELETE CASCADE,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'opened', 'closed', 'present')),
    branch text,
    base_commit text,
    pr_number integer,
    pr_url text,
    error text,
    read_commit text,
    docs_present boolean,
    model_present boolean,
    read_at timestamptz,
    requested_at timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz,
    CONSTRAINT starter_pulls_opened_names_its_pull
        CHECK (state NOT IN ('opened', 'closed')
               OR (pr_number IS NOT NULL AND branch IS NOT NULL))
);

GRANT SELECT ON starter_pulls TO tomsquad_builder;
GRANT UPDATE (state, branch, base_commit, pr_number, pr_url, error, read_commit,
              docs_present, model_present, read_at, answered_at)
    ON starter_pulls TO tomsquad_builder;

GRANT SELECT ON starter_pulls TO tomsquad_panel;

-- The Planner reads, so that a section whose starter files are missing is off
-- for it too: no Docs Task and no new unit while documentation waits.
GRANT SELECT ON starter_pulls TO tomsquad_planner;
