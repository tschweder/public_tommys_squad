-- 0009_skill_stocktake_verdict.sql — the skill stocktake in the panel.
--
-- A stocktake is a human review: the human gives a verdict on every
-- active skill — keep, revise, retire or merge into another — and the
-- verdict is *recorded* while acting on it stays the ordinary human flow.
-- This file is the storage for that record: one row per verdict, and
-- the one function the panel's role may execute to write it. No role is granted
-- INSERT, UPDATE or DELETE on the table — the function is the only writer, and
-- it only inserts — so a recorded verdict is not rewritten behind the human.
--
-- Why a table rather than an existing row: a ``skill_suggestions`` row cannot
-- name the skill it is about — it has no ``skill_id``, only a project — so a
-- verdict stored there would carry a synthetic signature namespace in place of
-- the skill and the merge target, and it would be visible to the detector's
-- window, to the promotor (which groups every open project suggestion by its
-- signature's core) and to the five-open-suggestions cap, all of which mean
-- something else. A verdict is a review of an existing skill, and this table
-- says so with a foreign key.
--
-- Ownership: the panel's role is the one that may record a
-- verdict, but owning the function would need INSERT on ``skill_stocktake``
-- for a role that is otherwise read-only outside the functions, and a
-- SECURITY DEFINER function owned by a role without the DML it performs cannot
-- work. The function therefore runs as the migration's own owner, exactly as
-- every function in 0002, 0005 and 0008 does, and the
-- role it is *for* is expressed where it matters: the EXECUTE grant at the end,
-- which only ``tomsquad_panel`` receives. The Planner's and the builder's roles
-- are granted nothing here.
--
-- What this function does *not* do is a hard rule: it writes one row
-- and touches nothing else. It never updates ``skills`` (recording ``retire``
-- leaves the skill active — retiring is ``tomsquad_retire_skill`` in 0005, the
-- deliberate human function), never writes a ``skill_versions`` or a
-- ``skill_proposals`` row, and **never writes a ``skill_suppressions`` key**,
-- so a verdict can never silently suppress a signature or a name.

-- 1. The verdict, and its one writer --------------------------------------------

-- One recorded verdict: the skill it is about, the human's keep/revise/retire/
-- merge, the skill a merge names (NULL otherwise), the human's note and who
-- recorded it. Nothing acts on this row; it is evidence the panel shows later.
CREATE TABLE skill_stocktake (
    id bigserial PRIMARY KEY,
    skill_id bigint NOT NULL REFERENCES skills,
    verdict text NOT NULL CHECK (verdict IN ('keep', 'revise', 'retire', 'merge')),
    into_skill bigint REFERENCES skills,
    note text NOT NULL,
    actor text,
    "at" timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION tomsquad_record_verdict(
    skill bigint, verdict text, into_skill bigint, note text, actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_skill bigint := skill;
    v_verdict text := verdict;
    v_into bigint := into_skill;
    v_note text := note;
    v_actor text := actor;
    v_id bigint;
BEGIN
    IF v_verdict IS NULL
       OR v_verdict NOT IN ('keep', 'revise', 'retire', 'merge') THEN
        RAISE EXCEPTION 'a verdict is keep, revise, retire or merge, not %',
            v_verdict;
    END IF;
    IF v_note IS NULL OR btrim(v_note) = '' THEN
        RAISE EXCEPTION 'a verdict needs a note';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM skills s WHERE s.id = v_skill) THEN
        RAISE EXCEPTION 'unknown skill %', v_skill;
    END IF;
    IF v_into IS NOT NULL THEN
        IF v_into = v_skill THEN
            RAISE EXCEPTION 'a skill cannot be merged into itself';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM skills s WHERE s.id = v_into) THEN
            RAISE EXCEPTION 'unknown skill %', v_into;
        END IF;
    END IF;

    INSERT INTO skill_stocktake (skill_id, verdict, into_skill, note, actor)
    VALUES (v_skill, v_verdict, v_into, btrim(v_note), v_actor)
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

-- 2. Privileges -----------------------------------------------------------------

-- Missing capability is the lock: recording the human's
-- verdict is the panel's act and no other role's. The panel reads the table
-- (its own record) and writes it only through the function; the Planner and the
-- builder are granted neither.
REVOKE EXECUTE ON FUNCTION
    tomsquad_record_verdict(bigint, text, bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    tomsquad_record_verdict(bigint, text, bigint, text, text) TO tomsquad_panel;
GRANT SELECT ON skill_stocktake TO tomsquad_panel;
