-- 0027_acceptance_probes.sql — the Acceptance Probe.
--
-- Even with an Acceptance convention written down (0026), the Planner cannot
-- know whether the command it proposes **runs** until a gate runs it — after the
-- human released the Task and a Worker spent tokens. A probe closes that gap:
-- the builder runs the proposed command in a fresh Sandbox on a clean export of
-- the Project Outline's commit, under the gate's own deadline, and records the
-- exit code, whether a JUnit report was written, its counts and the output's
-- tail.
--
-- The Planner holds no repository, no checkout and no Docker socket,
-- so a probe is a **row**: the Planner inserts the request and waits,
-- and the builder answers it — the same pattern as a capped file read
-- (0025_planner_reads.sql) and the endpoint probe in the panel.
--
-- **The probe decides nothing.** It writes no branch, no commit, no pull request
-- and no Task state, and no gate reads this table: the row is a fact the Planner
-- reads while it plans, never an input to a verdict.
--
-- **The grants are the lock, and they mirror ``planner_reads``' exactly.** The
-- Planner may insert a request and read it back, and may never write an answer;
-- the builder may read every row and may update the answer columns — ``state``,
-- ``exit_code``, ``junit_written``, ``tests_total``, ``tests_failed``,
-- ``tests_errors``, ``output_tail`` and ``answered_at`` — and nothing else, so
-- the request itself is immutable to it; and it may not ask for a probe. No role
-- may delete a row, because the row is the record of what was asked and what
-- came back.
--
-- ``output_tail`` carries two different things, and only one of them at a time:
-- the last 2 KiB of the command's own output, screened and redacted, when the
-- probe ran; and the builder's one-line reason when it could not run at all
-- (``state`` is ``refused`` there). The contract's columns carry no ``refused``
-- column, which is why the reason lives in the tail rather than nowhere.
--
-- ``commit_sha`` is not null: a probe is always answered *at a commit* — the one
-- the project's latest Project Outline was rendered at — and a project with no
-- outline yet is refused by the Planner's own tool before a row exists.
-- ``session`` is nullable because the MCP door holds no session
-- (``ToolContext.session`` is ``None`` there); its probes share one bucket for
-- the per-session cap.

CREATE TABLE acceptance_probes (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,
    session text,
    command text NOT NULL,
    commit_sha text NOT NULL,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'answered', 'refused')),
    exit_code integer,
    junit_written boolean,
    tests_total integer,
    tests_failed integer,
    tests_errors integer,
    output_tail text,
    requested_at timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz
);

-- The Planner asks, and reads its own answer back. It may not write the answer
-- and may not change or remove the request: the request is the record.
GRANT SELECT, INSERT ON acceptance_probes TO tomsquad_planner;
GRANT USAGE ON SEQUENCE acceptance_probes_id_seq TO tomsquad_planner;

-- The builder answers: it reads the pending rows, runs each command through the
-- gate's own runner, and it updates the answer columns and only those (the claim
-- writes ``state``, which is one of them).
GRANT SELECT ON acceptance_probes TO tomsquad_builder;
GRANT UPDATE (state, exit_code, junit_written, tests_total, tests_failed,
              tests_errors, output_tail, answered_at)
    ON acceptance_probes TO tomsquad_builder;
