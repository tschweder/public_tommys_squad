-- 0074_missing_programs.sql — a program Workers keep calling and the Sandbox
-- does not have becomes a suggestion for the owner.
--
-- A Worker can only call the programs its project's overlay image holds. When
-- a command asks for one the image lacks, the Sandbox's shell ends it with exit
-- code 127 and names the program in its own message. That is a fact of the
-- Sandbox, not model text, and three things here make it reach the owner:
--
-- 1. every attempt records the programs it asked for and did not find, as the
--    shell named them (the Scheduler writes the column; `agentctl/sandbox.py`
--    reads the names and keeps only what a program name can be);
-- 2. the suggestion detector raises a suggestion of the new kind
--    `missing_program` when one program was missing in at least three attempts
--    across at least two Tasks of one project within thirty days;
-- 3. dismissing such a suggestion suppresses its signature until the owner
--    reopens it. A dismissal of any other kind still suppresses nothing: a
--    repeated failure the owner dismissed may be raised again later, as the
--    panel tells him.
--
-- Accepting the suggestion installs nothing: the owner adds the program to the
-- project's overlay image himself. No table but these two changes, and no
-- grant: the builder already writes `attempts`, and the function below keeps
-- the owner and the EXECUTE grants 0005 gave it (CREATE OR REPLACE).

-- 1. The record -----------------------------------------------------------------

ALTER TABLE attempts ADD COLUMN missing_programs text[] NOT NULL DEFAULT '{}';

-- 2. The kind -------------------------------------------------------------------

ALTER TABLE skill_suggestions DROP CONSTRAINT skill_suggestions_kind_check;
ALTER TABLE skill_suggestions ADD CONSTRAINT skill_suggestions_kind_check
    CHECK (kind IN ('gate_repeat', 'retry_lesson', 'planner', 'human',
                    'missing_program'));

-- 3. The dismissal --------------------------------------------------------------

CREATE OR REPLACE FUNCTION tomsquad_dismiss_suggestion(suggestion bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_suggestion bigint := suggestion;
    v_reason text := reason;
    v_actor text := actor;
    v_kind text;
    v_signature text;
BEGIN
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a dismissal needs a reason';
    END IF;
    UPDATE skill_suggestions
    SET state = 'dismissed', decided_by = v_actor, reason = v_reason, updated_at = now()
    WHERE id = v_suggestion AND state = 'open'
    RETURNING kind, signature INTO v_kind, v_signature;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'suggestion % is not open', v_suggestion;
    END IF;

    -- A missing program the owner dismissed is not suggested again until he
    -- reopens its signature.
    IF v_kind = 'missing_program' THEN
        INSERT INTO skill_suppressions (key, reason, "by", "at")
        VALUES (v_signature, v_reason, v_actor, now())
        ON CONFLICT (key) DO UPDATE
            SET reason = EXCLUDED.reason, "by" = EXCLUDED."by", "at" = now();
    END IF;
    RETURN true;
END;
$$;
