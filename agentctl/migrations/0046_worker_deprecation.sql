-- 0046_worker_deprecation.sql — a Worker profile a human deprecated, and why.
--
-- 0045 made **retirement** a recorded human act: one insert-only row per act,
-- and the profile stays a file. A retirement is permanent — the name comes back
-- only by another named act recording why. What a human also needs, and what the
-- request named, is the **softer** act: keep the plans that exist, refuse the new
-- ones, for a profile that is being replaced rather than withdrawn. That state
-- did not exist, in the queue or on the surface.
--
-- This file makes deprecation a **record** of its own, and deliberately not a
-- second boolean on `worker_retirements`:
--
--   * **two acts, two tables, two rows.** A retirement row and a deprecation row
--     are different sentences a person reads, and a deprecation stored as
--     `retired = false` would read as an *un-retirement* — `retired_names` would
--     take it as one and quietly restore the name. So this is its own table,
--     in 0045's shape: `profile`, whether that act deprecated or un-deprecated
--     it (`deprecated`), the human's `reason`, the `actor` and the time;
--   * **the history is a sequence.** Un-deprecating writes its own row with its
--     own reason; no row is ever updated, so "why was this deprecated?" and "why
--     was it brought back?" are both answerable. The current state is the newest
--     row's;
--   * **the profile stays a file.** Nothing here deletes, renames or rewrites
--     `profiles/<name>.yaml` or the prompt it names; the folder stays readable,
--     the plans already filed keep running, and the registry keeps its record;
--   * **no Task is moved**. Deprecation changes what may be **planned**,
--     never what may **finish**: an already-released Task naming the profile runs
--     to its end.
--
-- **The functions are the panel's alone**. `SECURITY DEFINER`
-- with `SET search_path = pg_catalog, public`, EXECUTE revoked from PUBLIC and
-- granted to `tomsquad_panel` and to no one else: the builder's and the
-- Planner's roles are refused by the database, which
-- proves a rule rather than reading it. The functions write no file; the route
-- owns the one 404 the database cannot make (it does not know the folder).
--
-- **Reading is granted where the seam is read.** `stages.refused_names` — asked
-- by the Planner's own plan-time calls — reads `worker_registry.deprecated_names`
-- from this table, so the Planner's role selects it; the panel reads it for the
-- review surface's history. The builder does not: a deprecation is not a build
-- fact, and its absence is the same proof 0045 makes for retirement.
--
-- **No role updates or deletes a row**, and no role inserts one directly either:
-- the only door is the function, whose body is the owner's.
--
-- Numbering: 0045 is the recorded maximum, so this file is **0046**, the next
-- free prefix above it. It exceeds the recorded maximum, so
-- ``agentctl/db.py``'s ``EXPECTED_SCHEMA_VERSION`` rises 45 → 46 with this file
-- (``schema_version()`` is ``MAX(version)``, not a count, and gaps below are
-- legal).

CREATE TABLE worker_deprecations (
    id bigserial PRIMARY KEY,

    -- A profile's name is the stem of its file: the same pattern the profile
    -- editor, the plan validator and 0045 use. The database cannot see the
    -- folder, so it holds the shape and leaves existence to the route.
    profile text NOT NULL
        CONSTRAINT worker_deprecations_profile_check
        CHECK (profile ~ '^[a-z0-9][a-z0-9-]{0,62}$'),

    -- Which act this row records: `true` deprecates, `false` brings the name
    -- back. The newest row per profile is the state `deprecated_names` reports.
    deprecated boolean NOT NULL,

    -- The human's own sentence. Un-deprecating needs one too: the history is
    -- read by a person asking why, and "no reason given" is not an answer.
    reason text NOT NULL
        CONSTRAINT worker_deprecations_reason_check
        CHECK (btrim(reason) <> ''),

    actor text NOT NULL
        CONSTRAINT worker_deprecations_actor_check
        CHECK (btrim(actor) <> ''),

    at timestamptz NOT NULL DEFAULT now()
);

-- The two reads: the newest row for one profile (the review surface's detail)
-- and the newest row per profile (the whole seam). Both are this index's order.
CREATE INDEX worker_deprecations_profile ON worker_deprecations (profile, id DESC);

-- The roles that must read, and no write for anyone.
GRANT SELECT ON worker_deprecations TO tomsquad_panel, tomsquad_planner;

-- 1. The human's act: deprecate ----------------------------------------------------

CREATE FUNCTION tomsquad_deprecate_worker(worker_profile text, reason text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_profile text := worker_profile;
    v_reason text := reason;
    v_actor text := actor;
    v_deprecated boolean;
    filed bigint;
BEGIN
    IF v_profile IS NULL OR btrim(v_profile) = '' THEN
        RAISE EXCEPTION 'a deprecation needs a worker profile';
    END IF;
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a deprecation needs a reason';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'a deprecation needs the human it is recorded under';
    END IF;

    SELECT deprecated INTO v_deprecated FROM worker_deprecations
     WHERE profile = v_profile ORDER BY id DESC LIMIT 1;
    IF v_deprecated IS TRUE THEN
        RAISE EXCEPTION 'worker profile % is already deprecated', v_profile;
    END IF;

    INSERT INTO worker_deprecations (profile, deprecated, reason, actor)
    VALUES (v_profile, true, v_reason, v_actor)
    RETURNING id INTO filed;
    RETURN filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_deprecate_worker(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_deprecate_worker(text, text, text)
    TO tomsquad_panel;

-- 2. The human's act: un-deprecate --------------------------------------------------

-- Its own function rather than a parameter on the first: the two are different
-- sentences a person reads, and the grant is the same one role's. It refuses a
-- profile that is not deprecated, so the history cannot open with a `false` that
-- explains nothing. It reads no retirement and a retirement reads no deprecation:
-- the two acts are not folded into one another.

CREATE FUNCTION tomsquad_undeprecate_worker(worker_profile text, reason text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_profile text := worker_profile;
    v_reason text := reason;
    v_actor text := actor;
    v_deprecated boolean;
    filed bigint;
BEGIN
    IF v_profile IS NULL OR btrim(v_profile) = '' THEN
        RAISE EXCEPTION 'an un-deprecation needs a worker profile';
    END IF;
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'an un-deprecation needs a reason';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'an un-deprecation needs the human it is recorded under';
    END IF;

    SELECT deprecated INTO v_deprecated FROM worker_deprecations
     WHERE profile = v_profile ORDER BY id DESC LIMIT 1;
    IF v_deprecated IS NOT TRUE THEN
        RAISE EXCEPTION 'worker profile % is not deprecated', v_profile;
    END IF;

    INSERT INTO worker_deprecations (profile, deprecated, reason, actor)
    VALUES (v_profile, false, v_reason, v_actor)
    RETURNING id INTO filed;
    RETURN filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_undeprecate_worker(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_undeprecate_worker(text, text, text)
    TO tomsquad_panel;