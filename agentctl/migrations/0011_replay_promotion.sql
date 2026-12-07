-- 0011_replay_promotion.sql — the replay runner and the promotion
-- gate.
--
-- A configuration change is measured before it is kept: a candidate's
-- runs over the cases a human curated are compared with the active baseline's,
-- and a candidate replaces the baseline **only when the human says so**, through
-- the panel's function, and only when it meets thresholds the human set.
-- 0010_replay.sql holds the corpus, the registry and the runs; this file holds
-- what a promotion needs — the single mutable active-baseline pointer row, the
-- append-only audit of every promotion, and the one function that writes both —
-- and completes the grants 0010 deliberately deferred to the runner.
--
-- **An applied migration is immutable.** The promotion function is not added
-- to ``0010_replay.sql``:
-- ``agentctl/db.py``'s ``migrate()`` records each applied file in
-- ``schema_migrations`` **keyed by version number** and skips any version
-- already present (``if already: continue``). Editing 0010_replay.sql would
-- therefore never re-run on an already-migrated deployment: a fresh test
-- database migrates from scratch and looks green while the real database
-- silently lacks the function, the pointer and the grants.
--
-- Ownership: the function is for ``tomsquad_human``, but owning it
-- would need INSERT on ``replay_baseline`` and
-- ``replay_promotions`` for a NOLOGIN role that is otherwise granted nothing,
-- and a SECURITY DEFINER function owned by a role without the DML it performs
-- cannot work. The function therefore runs as the migration's own owner,
-- exactly as every function in 0002, 0005, 0007, 0008 and 0009
-- does — there is deliberately **no ``OWNER TO`` clause** — and the role it is
-- *for* is expressed where it matters: the EXECUTE grant at the end, which only
-- ``tomsquad_panel`` receives. The builder measures and never promotes; the
-- Planner decides nothing here and is granted nothing.
--
-- The pointer is a single mutable row, so its write is an upsert.
-- PostgreSQL refuses an upsert (and a WHERE-qualified
-- UPDATE) to a role without SELECT on the table, so every write granted here
-- carries the SELECT it needs: the builder's ``INSERT`` on ``replay_runs``
-- arrives beside the ``SELECT`` 0010 already granted it, and the panel's own
-- reads arrive beside the EXECUTE grant rather than in place of it. A table
-- that only a route reads gets SELECT and nothing more.

-- 1. The baseline pointer and the promotion audit --------------------------------

-- One row, mutable: the candidate configuration in force. ``id`` is pinned to 1
-- by its CHECK, so "the active baseline" is one row and the function below can
-- only ever move it, never accumulate a history here — the history is the audit
-- table, and every promotion is one row of it.
CREATE TABLE replay_baseline (
    id int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    sha256 text NOT NULL REFERENCES replay_candidates (sha256),
    actor text NOT NULL,
    promoted_at timestamptz NOT NULL DEFAULT now()
);

-- One promotion, append-only: the candidate that was made the baseline and who
-- made it so. "Why did we switch prompts?" has an answer here and nowhere else,
-- and the trigger below makes that answer unalterable.
CREATE TABLE replay_promotions (
    id bigserial PRIMARY KEY,
    sha256 text NOT NULL REFERENCES replay_candidates (sha256),
    actor text NOT NULL,
    promoted_at timestamptz NOT NULL DEFAULT now()
);

-- The audit is evidence and never changes: the same guard 0010 defined for the
-- cases, the candidates and the runs refuses UPDATE and DELETE on a promotion
-- to every role, the superuser included, exactly as 0005's
-- ``tomsquad_skill_versions_guard`` refuses them on an approved version. It is
-- reused rather than redefined — one rule, one definition. TRUNCATE is not a
-- row operation and is deliberately not covered: the test fixtures reset a
-- throwaway database with it. ``replay_baseline`` is deliberately *not* under
-- this trigger: the active baseline is a pointer the human moves, not evidence.
CREATE TRIGGER tomsquad_replay_promotions_guard_trigger
    BEFORE UPDATE OR DELETE ON replay_promotions
    FOR EACH ROW EXECUTE FUNCTION tomsquad_replay_append_only_guard();

-- 2. The human's promotion ------------------------------------------------------

-- The one writer of both rows, and the human's act: it
-- validates that the sha256 addresses a stored candidate, moves the single
-- baseline pointer and records the promotion. It reads no score, computes no
-- threshold and touches nothing else — the thresholds are the panel's and the
-- deployment's, and a replay's numbers are already evidence in
-- ``replay_runs``. A refusal raises, so a caller can never mistake "no" for
-- "promoted".
CREATE FUNCTION tomsquad_promote_baseline(sha256 text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_sha text := lower(btrim(coalesce(sha256, '')));
    v_actor text := btrim(coalesce(actor, ''));
BEGIN
    IF v_sha = '' THEN
        RAISE EXCEPTION 'a promotion names the candidate it promotes';
    END IF;
    IF v_actor = '' THEN
        RAISE EXCEPTION 'a promotion records who performed it';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM replay_candidates c WHERE c.sha256 = v_sha) THEN
        RAISE EXCEPTION 'no candidate %', v_sha;
    END IF;

    -- The pointer is one row: the first promotion inserts it, every later one
    -- moves it. The history is the audit insert below.
    INSERT INTO replay_baseline AS b (id, sha256, actor, promoted_at)
    VALUES (1, v_sha, v_actor, now())
    ON CONFLICT (id) DO UPDATE
        SET sha256 = EXCLUDED.sha256,
            actor = EXCLUDED.actor,
            promoted_at = now();

    INSERT INTO replay_promotions (sha256, actor) VALUES (v_sha, v_actor);
    RETURN true;
END;
$$;

-- 3. Privileges -----------------------------------------------------------------

-- 0010 left ``replay_runs`` with no INSERT; the grant belongs with the
-- runner. The role that runs a replay is the **builder**: it is the
-- process that holds the Docker socket for the fresh Sandboxes, the Workers'
-- model client and the repository access the runner needs,
-- and it is already the role that records the corpus (0010). The panel shows
-- runs and promotes; it runs nothing, because a replay spends compute and a
-- Sandbox, and the panel has neither. The INSERT arrives with the SELECT 0010
-- already granted, which is the upsert rule stated above; the sequence needs its
-- own USAGE, and the baseline pointer is read by both the role that measures
-- against it and the role that shows it.
GRANT INSERT ON replay_runs TO tomsquad_builder;
GRANT USAGE ON SEQUENCE replay_runs_id_seq TO tomsquad_builder;
GRANT SELECT ON replay_baseline TO tomsquad_builder, tomsquad_panel;

-- Missing capability is the lock: promotion is the
-- human's, and the panel's role is how the human performs it. EXECUTE is
-- revoked from PUBLIC (every function has it by default) and granted to
-- ``tomsquad_panel`` alone, so the builder that measures a candidate cannot
-- keep it and the Planner cannot propose one. The audit is written only by this
-- function; no role is granted INSERT, UPDATE or DELETE on it, and no role is
-- granted SELECT on it either — it is read by the owner until a panel view that
-- shows promotions is built, at which point that route's own grant arrives with
-- it rather than in advance.
REVOKE EXECUTE ON FUNCTION tomsquad_promote_baseline(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_promote_baseline(text, text) TO tomsquad_panel;
