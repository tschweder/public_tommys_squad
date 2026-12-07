-- 0044_worker_rejection.sql — a worker bundle the human refused, and the reason.
--
-- A skill proposal has had a refusal of its own since 0005:
-- `tomsquad_reject_skill(proposal, reason, actor)` records the human's reason
-- and keeps the row as evidence. A **worker bundle** is the same object one
-- level up (0039), and until this file it had only half a decision: 0039's
-- `tomsquad_approve_worker` flips a pending bundle, and nothing could refuse
-- one — the table held `state`, `decided_by` and `decided_at` and no reason
-- column at all. The review surface needs the other half, and the reason is
-- the half a person reads ("why was this specialist refused?").
--
-- This file adds exactly two things and grants nothing else:
--
--   * a nullable `reason text` column, so an approval keeps it NULL and a
--     refusal records the human's own words;
--   * `tomsquad_reject_worker(bundle, reason, actor)`, which refuses a blank
--     reason in the **database's own words** — the same sentence
--     `tomsquad_reject_skill` raises for the same fact, so the panel's surface
--     and the function agree — refuses an unknown bundle and one that is no
--     longer pending, and moves a pending row to `rejected`.
--
-- **It is `SECURITY DEFINER`, revoked from PUBLIC and granted to the panel's
-- role alone**: the builder's and the Planner's roles are
-- refused by the database rather than by a sentence in the route, which
-- proves the rule. Like 0039's approval it writes no file, loads
-- no skill and creates no profile: the row is a record and the files a refusal
-- does *not* write are the profile and the prompt nobody approved.

ALTER TABLE worker_proposals
    ADD COLUMN reason text;

-- What a decision's reason is worth as a column: nothing is enforced here
-- beyond the shape a refusal's own function checks, because an approval's
-- reason stays NULL and a refusal's is the human's sentence, which no CHECK can
-- judge.

CREATE FUNCTION tomsquad_reject_worker(bundle bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_bundle bigint := bundle;
    v_reason text := reason;
    v_actor text := actor;
    v_state text;
BEGIN
    -- The sentence `tomsquad_reject_skill` (0005) raises for the same fact: a
    -- refusal without a reason is not a decision a later reader can act on.
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a rejection needs a reason';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'a rejection needs the human it is recorded under';
    END IF;

    SELECT state INTO v_state FROM worker_proposals WHERE id = v_bundle;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'unknown worker bundle %', v_bundle;
    END IF;
    IF v_state <> 'pending' THEN
        RAISE EXCEPTION 'worker bundle % is already %', v_bundle, v_state;
    END IF;

    UPDATE worker_proposals
    SET state = 'rejected',
        reason = v_reason,
        decided_by = v_actor,
        decided_at = now()
    WHERE id = v_bundle AND state = 'pending';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'worker bundle % is no longer pending', v_bundle;
    END IF;
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_reject_worker(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_reject_worker(bigint, text, text)
    TO tomsquad_panel;
