-- 0071_planner_unlinks_parked.sql — the Planner unlinks a Blocking Relation only
-- while the blocked Task is parked.
--
-- `0060_unlink_blocking.sql` let the Planner's role unlink while the blocked
-- Task was `parked` or `queued`. A queued Task with no blocker left is workable
-- at once, so an unlink is a release by another name. On 2026-12-16 the owner
-- cancelled Task 148, and five minutes later the Planner unlinked Task 149
-- from it; 149 was queued and started. The same happened to Task 151 when its
-- blocker 150 failed. Release is the human's act (AGENTS.md §4), and whether a
-- queued Task still makes sense without its blocker is the owner's question.
--
-- This file replaces the function and changes nothing else; 0060 stays as it
-- was written. What changes:
--
-- - the Planner's role may unlink only while the blocked Task is `parked`. For a
--   queued Task the refusal tells the Planner what it may do instead: file a
--   replacement that names what it replaces, or leave the relation to the
--   owner. For any other state the refusal names the state, as before;
-- - the panel's role keeps its right to unlink any relation, and a superuser
--   session that assumes no service role is still recorded as `owner`.
--
-- Everything 0060 says about how the role is read (`session_user`, or the
-- `role` setting under `SET ROLE`, never the `actor` text), the row lock on the
-- blocked Task and the one `events` row per unlink holds unchanged. A refused
-- call raises and writes nothing.

CREATE OR REPLACE FUNCTION tomsquad_unlink_blocking(blocked bigint, blocker bigint, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    acting_role text := current_setting('role', true);
    acted_as text;
    blocked_project bigint;
    blocked_state text;
    blocker_state text;
BEGIN
    IF session_user = 'tomsquad_planner' OR acting_role = 'tomsquad_planner' THEN
        acted_as := 'planner';
    ELSIF session_user = 'tomsquad_panel' OR acting_role = 'tomsquad_panel' THEN
        acted_as := 'panel';
    ELSIF (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)
          AND COALESCE(acting_role, 'none') = 'none' THEN
        acted_as := 'owner';
    ELSE
        RAISE EXCEPTION 'only the panel and the Planner may unlink a Blocking Relation';
    END IF;

    SELECT project_id, state INTO blocked_project, blocked_state
    FROM tasks WHERE id = blocked FOR UPDATE;
    SELECT state INTO blocker_state FROM tasks WHERE id = blocker;
    IF blocked_project IS NULL OR blocker_state IS NULL THEN
        RAISE EXCEPTION 'Task % or % does not exist', blocked, blocker;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM task_dependencies d
                   WHERE d.blocked_id = blocked AND d.blocker_id = blocker) THEN
        RAISE EXCEPTION 'Task % is not blocked by Task %', blocked, blocker;
    END IF;
    IF acted_as = 'planner' AND blocked_state = 'queued' THEN
        RAISE EXCEPTION 'Task % is queued — unlinking its last blocker would start it; file a replacement that names what it replaces, or leave the relation to the owner', blocked;
    END IF;
    IF acted_as = 'planner' AND blocked_state <> 'parked' THEN
        RAISE EXCEPTION 'Task % is % — the Planner may unlink a Blocking Relation only while the blocked Task is parked', blocked, blocked_state;
    END IF;

    DELETE FROM task_dependencies d
    WHERE d.blocked_id = blocked AND d.blocker_id = blocker;

    INSERT INTO events (component, kind, project_id, task_id, payload)
    VALUES ('queue', 'blocking.unlinked', blocked_project, blocked,
            jsonb_build_object('blocked', blocked, 'blocker', blocker,
                               'blocked_state', blocked_state,
                               'blocker_state', blocker_state,
                               'actor', actor, 'role', acted_as));
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_unlink_blocking(bigint, bigint, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_unlink_blocking(bigint, bigint, text)
    TO tomsquad_panel, tomsquad_planner;
