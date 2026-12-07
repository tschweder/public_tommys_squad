-- 0052_settings_and_messages.sql — a Settings Proposal is a row, and the human's
-- note is an Agent Message.
--
-- Two things, and both are the same shape the queue already uses for a skill
-- and a worker bundle: **an agent may ask, and only the human's function
-- changes anything.**
--
-- 1. `setting_proposals`. A project's settings live in its project file,
--    and no model writes that file. What an agent may do is
--    file one row naming a project, one key of the settings catalog, the value
--    it proposes and its reason. The row is inert: nothing reads it to resolve
--    a setting, a claim, a gate or a retry. The human's decision is a function
--    only the panel's role may execute; on approval the panel then writes the
--    file through `projects.update_project_file`, which is where the catalog
--    validates the value. The checks below are the ones a database can make
--    without restating the catalog — the closed state set and the bounds.
--
-- 2. `tomsquad_task_note`. A human who requeues a Task may say why. The note
--    is an Agent Message of kind `answer`, owned by the Task, and the next
--    execution's Workers read it in their briefing. The panel's role holds
--    SELECT on `agent_messages` and nothing else (0033), and that stays true:
--    this function is the one row the human can add, it is SECURITY DEFINER,
--    and it can only ever write an `answer` with the source kind
--    `human_note` — it has no argument that could name another kind.

CREATE TABLE setting_proposals (
    id bigserial PRIMARY KEY,
    project_id bigint NOT NULL REFERENCES projects ON DELETE CASCADE,

    -- One key of the settings catalog, or one of the project file's own
    -- settable keys. The catalog is code (`agentctl/settings.py`); a database
    -- cannot call it, so the row only bounds the text.
    key text NOT NULL
        CONSTRAINT setting_proposals_key_check
        CHECK (length(key) BETWEEN 1 AND 200),

    -- The proposed value, as JSON. SQL NULL means "remove the project's own
    -- value", so the layer below answers again.
    value jsonb
        CONSTRAINT setting_proposals_value_check
        CHECK (value IS NULL OR octet_length(value::text) <= 32768),

    -- Why: the evidence a person reads before deciding. Untrusted model text.
    reason text NOT NULL
        CONSTRAINT setting_proposals_reason_check
        CHECK (length(reason) BETWEEN 1 AND 2000),

    state text NOT NULL DEFAULT 'pending'
        CONSTRAINT setting_proposals_state_check
        CHECK (state IN ('pending', 'approved', 'rejected')),

    created_by text NOT NULL,
    planner_session text,
    created_at timestamptz NOT NULL DEFAULT now(),

    decided_by text,
    decided_at timestamptz,
    decision_reason text,

    CONSTRAINT setting_proposals_decided_check
        CHECK ((state = 'pending') = (decided_at IS NULL))
);

CREATE INDEX setting_proposals_project_state
    ON setting_proposals (project_id, state, id DESC);

-- The rule is proved by the grant that is missing. The Planner
-- reads its own proposals and files through its function; the panel reads and
-- decides through its function; nobody UPDATEs or DELETEs a row.
GRANT SELECT ON setting_proposals TO tomsquad_planner;
GRANT SELECT ON setting_proposals TO tomsquad_panel;
GRANT SELECT ON setting_proposals TO tomsquad_builder;

-- The Planner's door. `state` is not a parameter, so a caller cannot name one:
-- a row arrives pending and stays so until the human's function moves it. An
-- identical pending proposal is returned rather than filed twice, and a project
-- holds at most 20 pending rows, so a model cannot flood the review list.
CREATE FUNCTION tomsquad_propose_setting(
    project text, setting_key text, proposed jsonb, why text, actor text,
    session text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project bigint;
    v_existing bigint;
    v_pending int;
    v_filed bigint;
BEGIN
    SELECT id INTO v_project FROM projects WHERE slug = project;
    IF v_project IS NULL THEN
        RAISE EXCEPTION 'unknown project %', project;
    END IF;
    IF actor IS NULL OR btrim(actor) = '' THEN
        RAISE EXCEPTION 'a proposal names who filed it';
    END IF;

    SELECT id INTO v_existing FROM setting_proposals
    WHERE project_id = v_project AND key = setting_key AND state = 'pending'
      AND value IS NOT DISTINCT FROM proposed
    ORDER BY id LIMIT 1;
    IF v_existing IS NOT NULL THEN
        RETURN v_existing;
    END IF;

    SELECT count(*) INTO v_pending FROM setting_proposals
    WHERE project_id = v_project AND state = 'pending';
    IF v_pending >= 20 THEN
        RAISE EXCEPTION 'project % already has 20 settings proposals waiting for the human', project;
    END IF;

    INSERT INTO setting_proposals (project_id, key, value, reason, created_by, planner_session)
    VALUES (v_project, setting_key, proposed, why, actor, session)
    RETURNING id INTO v_filed;
    RETURN v_filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_propose_setting(text, text, jsonb, text, text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_propose_setting(text, text, jsonb, text, text, text)
    TO tomsquad_planner;

-- The human's decision. Only the panel's role executes it; the builder and the
-- Planner are refused by the database. It writes no file: on an approval the
-- file is the panel's to write, in the same transaction's lifetime, and a write
-- the loader refuses rolls this back.
CREATE FUNCTION tomsquad_decide_setting(
    proposal bigint, decision text, why text, actor text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_state text;
BEGIN
    IF decision NOT IN ('approved', 'rejected') THEN
        RAISE EXCEPTION 'a decision is approved or rejected, got %', decision;
    END IF;
    IF actor IS NULL OR btrim(actor) = '' THEN
        RAISE EXCEPTION 'a decision needs the human it is recorded under';
    END IF;
    IF decision = 'rejected' AND (why IS NULL OR btrim(why) = '') THEN
        RAISE EXCEPTION 'a rejection gives its reason';
    END IF;

    SELECT state INTO v_state FROM setting_proposals WHERE id = proposal FOR UPDATE;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'unknown settings proposal %', proposal;
    END IF;
    IF v_state <> 'pending' THEN
        RAISE EXCEPTION 'settings proposal % is already %', proposal, v_state;
    END IF;

    UPDATE setting_proposals
    SET state = decision, decided_by = actor, decided_at = now(),
        decision_reason = NULLIF(btrim(coalesce(why, '')), '')
    WHERE id = proposal AND state = 'pending';
    RETURN FOUND;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_decide_setting(bigint, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_decide_setting(bigint, text, text, text)
    TO tomsquad_panel;

-- The human's note on a requeue. One `answer` row owned by
-- the Task, deduplicated on its own content like every Agent Message, and
-- bounded well below the table's own ceiling because it is briefing text.
CREATE FUNCTION tomsquad_task_note(task bigint, note text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_body text := btrim(coalesce(note, ''));
    v_epoch bigint;
    v_sha text;
    v_id bigint;
BEGIN
    IF v_body = '' THEN
        RAISE EXCEPTION 'a note has text';
    END IF;
    IF length(v_body) > 4000 THEN
        RAISE EXCEPTION 'a note is at most 4000 characters, got %', length(v_body);
    END IF;
    IF actor IS NULL OR btrim(actor) = '' THEN
        RAISE EXCEPTION 'a note names the human it is recorded under';
    END IF;
    SELECT claim_epoch INTO v_epoch FROM tasks WHERE id = task;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown task %', task;
    END IF;

    v_sha := encode(sha256(convert_to(
        task::text || ':' || coalesce(v_epoch, 0)::text || ':' || v_body, 'UTF8')), 'hex');
    INSERT INTO agent_messages
        (kind, state, owner_id, reason, body, source_kind, source_sha, source_ref)
    VALUES
        ('answer', 'recorded', task, 'note by ' || actor, v_body,
         'human_note', v_sha, 'task:' || task::text)
    ON CONFLICT (source_kind, source_sha) DO NOTHING
    RETURNING id INTO v_id;
    IF v_id IS NULL THEN
        SELECT id INTO v_id FROM agent_messages
        WHERE source_kind = 'human_note' AND source_sha = v_sha;
    END IF;
    RETURN v_id;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_task_note(bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_task_note(bigint, text, text) TO tomsquad_panel;
