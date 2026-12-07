-- 0018_pass_records.sql — the pass records its own facts in the queue.
--
-- The public-source pass measures the software with real work nobody here wrote,
-- and the point of it is what it teaches the system about itself. The
-- lessons are computed from the Queue's own facts, and the pass's
-- sharpest lesson — a case graded ``not-solved`` or ``regressed`` while its own
-- gates were green — reads a held-back verdict no queue row held: ``tasks`` and
-- ``attempts`` carry no pass, ``public_source.author`` recorded the Task only in
-- the evidence directory, and ``grade`` wrote the verdict only to ``grade.json``.
--
-- This table is the missing link. One row names the pass, the case and the Task,
-- and records the grade and the head SHA when the pass computed them, so
-- ``detect`` reads the queue and nothing else. ``pass_id`` is the case's slug
-- unless the operator names one with ``--pass``: one pass runs one case, and the
-- row is what makes "the pass's facts" a query rather than a convention.
--
-- **A record decides nothing**. Nothing reads this table to compute a
-- verdict, a retry, a Task state or a draft status; the detector reads it
-- to write a lesson, and a lesson decides nothing either. Missing capability is
-- the lock: no role receives INSERT, UPDATE or DELETE on the table at all — the
-- one writer is the SECURITY DEFINER function below — and its grants are SELECT
-- to the three roles plus EXECUTE to the builder and the panel.
--
-- Insert-only, stated exactly. A row is written once per ``(pass, case_slug,
-- task_id)`` and its identity — the pass, the case, the Task and the created_at —
-- can never change; ``DELETE`` is refused to every role, the owner included
-- (0017_lessons.sql's guard, 0005's ``tomsquad_skill_versions_guard`` and 0010's
-- ``tomsquad_replay_append_only_guard`` set the same rule). The one thing that
-- may change is the grade the pass computed **later**: ``author`` writes the row
-- with no grade, and ``grade`` fills the grade and the head SHA into the row that
-- already exists — a second call
-- returns the existing row rather than a duplicate, and a grade is recorded only
-- when the pass computed one — and a record whose fill could not happen could
-- not make the held-back verdict a queue fact. So the guard
-- permits an UPDATE only while it adds a NULL grade or head SHA and changes
-- nothing else, and refuses any UPDATE that would rewrite a recorded value. The
-- recorder below uses COALESCE, so the first recorded value always stands; that
-- is what "insert-only" means for this store: a recorded fact is never rewritten.
--
-- ``task_id`` references ``tasks(id)``, and is NOT NULL: the
-- row's whole purpose is the link between a pass and the Task it observed, and a
-- row naming no Task would link nothing.
--
-- Ownership: like 0017_lessons.sql, and for the same reason, the function runs as
-- the migration's own owner — there is deliberately **no ``OWNER TO`` clause** —
-- and the roles it is *for* are expressed where it matters: the EXECUTE grant at
-- the end.

-- 1. The table ---------------------------------------------------------------

CREATE TABLE pass_records (
    id bigserial PRIMARY KEY,
    pass text NOT NULL,
    case_slug text NOT NULL,
    task_id bigint NOT NULL REFERENCES tasks(id),
    grade text,
    head_sha text,
    created_at timestamptz NOT NULL DEFAULT now(),
    -- One row per (pass, case, Task): the identity the recorder is idempotent on.
    -- Named, so the upsert below can target it without naming a column
    -- the function's own parameters shadow.
    CONSTRAINT pass_records_identity UNIQUE (pass, case_slug, task_id)
);

-- 2. Insert-only, enforced ----------------------------------------------------

-- A guard refusing DELETE to every role and permitting an UPDATE only while it
-- adds a NULL grade or head SHA: the pass's own author-then-grade sequence is the
-- one fill this store allows, and once a value is recorded it can never change.
-- TRUNCATE is not a row operation and is deliberately not covered: the test
-- fixtures reset a throwaway database with it.
CREATE FUNCTION tomsquad_pass_records_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'pass records are insert-only: DELETE refused';
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.pass IS DISTINCT FROM OLD.pass
       OR NEW.case_slug IS DISTINCT FROM OLD.case_slug
       OR NEW.task_id IS DISTINCT FROM OLD.task_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'pass records are insert-only: only the grade and the head SHA may be added, once';
    END IF;
    IF (OLD.grade IS NOT NULL AND NEW.grade IS DISTINCT FROM OLD.grade)
       OR (OLD.head_sha IS NOT NULL AND NEW.head_sha IS DISTINCT FROM OLD.head_sha) THEN
        RAISE EXCEPTION 'pass records are insert-only: a recorded grade cannot be rewritten';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER tomsquad_pass_records_guard_trigger
    BEFORE UPDATE OR DELETE ON pass_records
    FOR EACH ROW EXECUTE FUNCTION tomsquad_pass_records_guard();

-- 3. The one writer -----------------------------------------------------------

-- The builder's and the panel's roles record the pass's facts; nobody writes the
-- table directly. The row is created once per (pass, case, task) — a second call
-- returns the existing id rather than a duplicate — and the grade and the head
-- SHA are filled in with COALESCE, so the first recorded value stands and a later
-- call can only add what was still missing. A fact the record cannot do without
-- is refused by name rather than stored empty.
CREATE FUNCTION tomsquad_record_pass(
    pass_id text, case_slug text, task_id bigint, grade text, head_sha text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_pass text := btrim(coalesce(pass_id, ''));
    v_case text := btrim(coalesce(case_slug, ''));
    v_grade text := nullif(btrim(coalesce(grade, '')), '');
    v_head text := nullif(btrim(coalesce(head_sha, '')), '');
    v_id bigint;
BEGIN
    IF v_pass = '' THEN
        RAISE EXCEPTION 'a pass record names the pass it was drawn from';
    END IF;
    IF v_case = '' THEN
        RAISE EXCEPTION 'a pass record names its case';
    END IF;
    IF task_id IS NULL THEN
        RAISE EXCEPTION 'a pass record names the Task it observed';
    END IF;

    INSERT INTO pass_records (pass, case_slug, task_id, grade, head_sha)
    VALUES (v_pass, v_case, task_id, v_grade, v_head)
    ON CONFLICT ON CONSTRAINT pass_records_identity DO UPDATE
        SET grade = COALESCE(pass_records.grade, EXCLUDED.grade),
            head_sha = COALESCE(pass_records.head_sha, EXCLUDED.head_sha)
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

-- 4. Privileges ---------------------------------------------------------------

-- The builder records the pass's own facts and the panel shows them; both read
-- the record back. The Planner reads and decides nothing. No role receives
-- INSERT, UPDATE or DELETE: the function is the one writer, and the guard is the
-- second lock. EXECUTE is revoked from PUBLIC (every function has it by default)
-- and granted to the two recording roles alone.
GRANT SELECT ON pass_records TO tomsquad_builder, tomsquad_panel, tomsquad_planner;

REVOKE EXECUTE ON FUNCTION
    tomsquad_record_pass(text, text, bigint, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    tomsquad_record_pass(text, text, bigint, text, text)
    TO tomsquad_builder, tomsquad_panel;
