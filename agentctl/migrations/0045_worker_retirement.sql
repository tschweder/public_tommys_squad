-- 0045_worker_retirement.sql — a Worker profile a human retired, and the reason.
--
-- A skill has been retired by a human function with a reason since 0005
-- (`tomsquad_retire_skill`). A **Worker profile** had no equivalent: a profile
-- that stopped earning its place was either left in `profiles/` forever or
-- deleted by hand from git — and deleting the file changes what every parked
-- Task naming it will do, silently, under the Task's feet.
--
-- This file makes retirement a **record** instead:
--
--   * one insert-only row per act — `profile`, whether that act retired or
--     un-retired it (`retired`), the human's `reason`, the `actor` and the time;
--   * the profile stays a file. Nothing here deletes, renames or rewrites
--     `profiles/<name>.yaml` or the prompt it names; the folder stays readable
--     and the registry projection reports the name as `retired`;
--   * no Task is moved. Retirement changes what may be **planned**, never what
--     may **finish**: an already-released Task naming the profile runs
--     to its end, and a Task in the queue is the human's to cancel or let
--     complete;
--   * the history is a **sequence**. Un-retiring writes its own row with its own
--     reason; no row is ever updated, so "why was this retired?" and "why was it
--     brought back?" are both answerable. The current state is the newest row's.
--
-- `retired` is a boolean rather than a state column because there are exactly
-- two acts, and the newest row answers the question the plan validator asks.
-- A nullable `reason` was the 0044 shape; a retirement has no approval half, so
-- the column is NOT NULL and the CHECK is the database's own floor beneath the
-- function's sentence.
--
-- **The function is the panel's alone**. `SECURITY DEFINER` with
-- `SET search_path = pg_catalog, public`, EXECUTE revoked from PUBLIC and
-- granted to `tomsquad_panel` and to no one else: the builder's and the
-- Planner's roles are refused by the database, which
-- proves a rule rather than reading it. The functions write no file; the route
-- owns the one 404 the database cannot make (it does not know the folder).
--
-- **Reading is granted where the seam is read.** `agentctl.worker_registry.
-- retired_names` is asked through `stages.refused_names` by the Planner's own
-- `create_task` and by the panel's profile read, and through
-- `worker_registry.registry` by the Planner's `board_status`; a missing SELECT
-- would make the seam fail silently and let a retired name back onto a plan, so
-- both roles read the table and the builder does not.
--
-- **No role updates or deletes a row**, and no role inserts one directly either:
-- the only door is the function, whose body is the owner's. That is the same
-- absence 0039 and 0044 use for their decisions.
--
-- Numbering: 0044 is the recorded maximum, so this file is
-- **0045**, the next free prefix above it. It exceeds the recorded maximum, so
-- ``agentctl/db.py``'s ``EXPECTED_SCHEMA_VERSION`` rises 44 → 45 with this file
-- (``schema_version()`` is ``MAX(version)``, not a count, and gaps below are
-- legal).

CREATE TABLE worker_retirements (
    id bigserial PRIMARY KEY,

    -- A profile's name is the stem of its file: the same pattern the profile
    -- editor and the plan validator use. The database cannot see the folder, so
    -- it holds the shape and leaves existence to the route.
    profile text NOT NULL
        CONSTRAINT worker_retirements_profile_check
        CHECK (profile ~ '^[a-z0-9][a-z0-9-]{0,62}$'),

    -- Which act this row records: `true` retires, `false` brings the name back.
    -- The newest row per profile is the state `retired_names` reports.
    retired boolean NOT NULL,

    -- The human's own sentence. Un-retiring needs one too: the history is read
    -- by a person asking why, and "no reason given" is not an answer.
    reason text NOT NULL
        CONSTRAINT worker_retirements_reason_check
        CHECK (btrim(reason) <> ''),

    actor text NOT NULL
        CONSTRAINT worker_retirements_actor_check
        CHECK (btrim(actor) <> ''),

    at timestamptz NOT NULL DEFAULT now()
);

-- The two reads: the newest row for one profile (the editor's detail) and the
-- newest row per profile (the whole seam). Both are this index's own order.
CREATE INDEX worker_retirements_profile ON worker_retirements (profile, id DESC);

-- The roles that must read, and no write for anyone. The
-- builder never asks the seam, so it is not granted: its absence is the proof
-- that a retirement is not a build fact.
GRANT SELECT ON worker_retirements TO tomsquad_panel, tomsquad_planner;

-- 1. The human's act: retire ------------------------------------------------------

CREATE FUNCTION tomsquad_retire_worker(worker_profile text, reason text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_profile text := worker_profile;
    v_reason text := reason;
    v_actor text := actor;
    v_retired boolean;
    filed bigint;
BEGIN
    IF v_profile IS NULL OR btrim(v_profile) = '' THEN
        RAISE EXCEPTION 'a retirement needs a worker profile';
    END IF;
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a retirement needs a reason';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'a retirement needs the human it is recorded under';
    END IF;

    SELECT retired INTO v_retired FROM worker_retirements
     WHERE profile = v_profile ORDER BY id DESC LIMIT 1;
    IF v_retired IS TRUE THEN
        RAISE EXCEPTION 'worker profile % is already retired', v_profile;
    END IF;

    INSERT INTO worker_retirements (profile, retired, reason, actor)
    VALUES (v_profile, true, v_reason, v_actor)
    RETURNING id INTO filed;
    RETURN filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_retire_worker(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_retire_worker(text, text, text)
    TO tomsquad_panel;

-- 2. The human's act: un-retire ---------------------------------------------------

-- Its own function rather than a parameter on the first: the two are different
-- sentences a person reads, and the grant is the same one role's. It refuses a
-- profile that is not retired, so the history cannot open with a `false` that
-- explains nothing.

CREATE FUNCTION tomsquad_unretire_worker(worker_profile text, reason text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_profile text := worker_profile;
    v_reason text := reason;
    v_actor text := actor;
    v_retired boolean;
    filed bigint;
BEGIN
    IF v_profile IS NULL OR btrim(v_profile) = '' THEN
        RAISE EXCEPTION 'an un-retirement needs a worker profile';
    END IF;
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'an un-retirement needs a reason';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'an un-retirement needs the human it is recorded under';
    END IF;

    SELECT retired INTO v_retired FROM worker_retirements
     WHERE profile = v_profile ORDER BY id DESC LIMIT 1;
    IF v_retired IS NOT TRUE THEN
        RAISE EXCEPTION 'worker profile % is not retired', v_profile;
    END IF;

    INSERT INTO worker_retirements (profile, retired, reason, actor)
    VALUES (v_profile, false, v_reason, v_actor)
    RETURNING id INTO filed;
    RETURN filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_unretire_worker(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_unretire_worker(text, text, text)
    TO tomsquad_panel;
