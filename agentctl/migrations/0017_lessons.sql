-- 0017_lessons.sql — the lesson store.
--
-- The public-source pass measures the software with work nobody here wrote, and
-- the point of it is what it teaches the system about itself. A
-- lesson that lives in a log decays into an impression, so it is a row: one
-- insert-only record per lesson, naming the pass run, the case, the Task and
-- its execution, the Stage, the gate and its reason, a stable signature of the
-- failure, and the evidence excerpt it was read from.
--
-- **A lesson decides nothing**. Nothing reads this
-- table to compute a verdict, a retry, a Task state or a draft status; the
-- panel lists it, the Planner reads it through its own read-only tool, and an
-- improvement reaches the software only as a change the human writes or a skill
-- proposal the human approves. Missing capability is the lock: no
-- role receives INSERT, UPDATE or DELETE on the table at all — the one writer
-- is the SECURITY DEFINER function below — and the trigger refuses UPDATE and
-- DELETE to every role, the owner included, so a record can never be rewritten.
--
-- No foreign keys: a lesson outlives the Task it describes, and a cascade would
-- let a later delete rewrite the record of what the software did.
--
-- Ownership: owning the function with a NOLOGIN role
-- would need INSERT on ``lessons``
-- for a role that is otherwise granted nothing — a SECURITY DEFINER function
-- owned by a role without the DML it performs cannot work. The function
-- therefore runs as the migration's own owner, exactly as every function
-- in 0002, 0005 and 0011 does — there is deliberately **no
-- ``OWNER TO`` clause** — and the roles it is *for* are expressed where it
-- matters: the EXECUTE grant at the end. 0011_replay_promotion.sql
-- records the same reasoning.

-- 1. The table ---------------------------------------------------------------

-- ``task_id``, ``epoch`` and ``stage`` are nullable on purpose: a pass has a
-- lesson before a Task exists (a refused prompt, an unattributable failure),
-- and a lesson drawn outside a Stage has no Stage to name. ``evidence`` is the
-- excerpt read from the Queue's own fact, and its default keeps a lesson with
-- none well-formed rather than absent.
CREATE TABLE lessons (
    id bigserial PRIMARY KEY,
    pass text NOT NULL,
    case_slug text NOT NULL,
    task_id bigint,
    epoch bigint,
    stage text,
    gate text NOT NULL,
    reason text NOT NULL,
    signature text NOT NULL,
    evidence text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 2. Insert-only, enforced ----------------------------------------------------

-- The record is evidence and never changes: one guard refusing both UPDATE and
-- DELETE to every role, the superuser included, exactly as 0005's
-- ``tomsquad_skill_versions_guard`` and 0010's ``tomsquad_replay_append_only_guard``
-- do. TRUNCATE is not a row operation and is deliberately not covered: the test
-- fixtures reset a throwaway database with it.
CREATE FUNCTION tomsquad_lessons_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'lessons are insert-only: % refused', TG_OP;
END;
$$;

CREATE TRIGGER tomsquad_lessons_guard_trigger
    BEFORE UPDATE OR DELETE ON lessons
    FOR EACH ROW EXECUTE FUNCTION tomsquad_lessons_guard();

-- 3. The one writer -----------------------------------------------------------

-- The builder's and the panel's roles record a lesson; nobody writes the table
-- directly. Every required fact is refused by name rather than stored empty, so
-- a row can never be a shapeless one: the signature is what makes the same
-- failure on two cases one signature, and a reason is what the excerpt is the
-- evidence for.
CREATE FUNCTION tomsquad_record_lesson(
    pass_id text, case_slug text, task_id bigint, epoch bigint, stage text,
    gate text, reason text, signature text, evidence text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_pass text := btrim(coalesce(pass_id, ''));
    v_case text := btrim(coalesce(case_slug, ''));
    v_stage text := nullif(btrim(coalesce(stage, '')), '');
    v_gate text := btrim(coalesce(gate, ''));
    v_reason text := btrim(coalesce(reason, ''));
    v_signature text := btrim(coalesce(signature, ''));
    v_evidence text := coalesce(evidence, '');
    v_id bigint;
BEGIN
    IF v_pass = '' THEN
        RAISE EXCEPTION 'a lesson names the pass it was drawn from';
    END IF;
    IF v_case = '' THEN
        RAISE EXCEPTION 'a lesson names its case';
    END IF;
    IF v_gate = '' THEN
        RAISE EXCEPTION 'a lesson names the gate it was read from';
    END IF;
    IF v_reason = '' THEN
        RAISE EXCEPTION 'a lesson records the reason it was read from';
    END IF;
    IF v_signature = '' THEN
        RAISE EXCEPTION 'a lesson needs a signature';
    END IF;

    INSERT INTO lessons (pass, case_slug, task_id, epoch, stage, gate, reason,
                         signature, evidence)
    VALUES (v_pass, v_case, task_id, epoch, v_stage, v_gate, v_reason,
            v_signature, v_evidence)
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

-- 4. Privileges ---------------------------------------------------------------

-- The builder records the pass's own facts and the panel shows them; both read
-- the record back. The Planner reads and decides nothing. No role receives
-- INSERT, UPDATE or DELETE: the function is the one writer, and the trigger is
-- the second lock. EXECUTE is revoked from PUBLIC (every function has it by
-- default) and granted to the two recording roles alone.
GRANT SELECT ON lessons TO tomsquad_builder, tomsquad_panel, tomsquad_planner;

REVOKE EXECUTE ON FUNCTION
    tomsquad_record_lesson(text, text, bigint, bigint, text, text, text, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    tomsquad_record_lesson(text, text, bigint, bigint, text, text, text, text, text)
    TO tomsquad_builder, tomsquad_panel;
