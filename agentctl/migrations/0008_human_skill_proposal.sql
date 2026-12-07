-- 0008_human_skill_proposal.sql — the human drafts a proposal.
--
-- Only the Planner drafts a skill, because a drafted skill is untrusted model
-- text and the Planner is the one model with board access; the human is not a
-- model. This file adds the one function that lets the
-- human write a proposal's text directly in the panel:
-- ``tomsquad_human_propose_skill``. It files the same pending
-- ``skill_proposals`` row ``tomsquad_propose_skill`` files — a proposal exists
-- only as a row, so it cannot load — records ``proposed_by = actor``
-- and a suggestion of kind ``'human'``, and **approves nothing**: the ordinary
-- human function, ``tomsquad_approve_skill`` in 0005, is still the only way a
-- skill becomes a version. The Planner's tools are untouched, no model gains a
-- capability, and nothing here writes skill or proposal text to a file.
--
-- Ownership: the function is for ``tomsquad_human``, but owning it
-- would need INSERT on ``skill_suggestions`` and
-- ``skill_proposals`` for that role, and the role it is *for* is read-only
-- outside the functions: a SECURITY DEFINER function owned by a role without
-- the DML it performs cannot work. The function therefore runs as the
-- migration's own owner, exactly as every function in 0002 does and as
-- those in 0005 and 0007 do, and the role it is for is expressed
-- where it matters: the EXECUTE grant, at the end — and the
-- Planner's role may not execute it, so the Planner is granted nothing here.
--
-- What this function does *not* check is as deliberate as what it does. The
-- Planner's propose path is this SQL function plus ``agentctl/board_mcp.py``:
-- the front matter's keys, the Stage types and credential-shaped text are
-- ``agentctl/skills.py``'s job and stay the panel route's, because reading
-- YAML in PL/pgSQL would be a second, drifting validator. The 6 KiB injected
-- total (the Stage cap) is ``tomsquad_approve_skill``'s, at approval, exactly
-- as it is for a Planner proposal — a pending proposal is not yet counted
-- against a project's injection. The checks below are the ones the SQL
-- function itself makes, mirrored one for one.

-- 1. Filing a proposal (the panel's role only) ---------------------------------

-- The human's proposal: the same shape ``tomsquad_propose_skill`` writes, with
-- the human's own text and no Planner observation to cite. ``body`` is the
-- whole skill document, front matter and all, which is what the panel
-- validates and what ``tomsquad_approve_skill`` stores as the version — the
-- same reading the Planner's path uses.
CREATE FUNCTION tomsquad_human_propose_skill(
    project_slug text, audience text, name text, stages text[], body text,
    actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_audience text := audience;
    v_name text := name;
    v_stages text[] := COALESCE(stages, '{}'::text[]);
    v_body text := body;
    v_actor text := actor;
    v_project bigint;
    v_scope text;
    v_signature text;
    v_name_key text;
    v_pending int;
    v_skill bigint;
    v_suggestion bigint;
    v_proposal bigint;
BEGIN
    -- The name: the same pattern and the same cap the validator states.
    IF v_name IS NULL OR v_name !~ '^[a-z0-9]+(-[a-z0-9]+)*$' OR length(v_name) > 64 THEN
        RAISE EXCEPTION 'the name % is not kebab-case or is over 64 characters', v_name;
    END IF;
    IF v_body IS NULL OR octet_length(v_body) > 16384 THEN
        RAISE EXCEPTION 'a skill body is at most 16384 bytes';
    END IF;
    IF v_audience IS NULL OR v_audience NOT IN ('worker', 'planner') THEN
        RAISE EXCEPTION 'unknown audience %', v_audience;
    END IF;

    IF v_project_slug IS NOT NULL THEN
        SELECT p.id INTO v_project FROM projects p WHERE p.slug = v_project_slug;
        IF v_project IS NULL THEN
            RAISE EXCEPTION 'unknown project %', v_project_slug;
        END IF;
    END IF;
    -- A planner skill is global: it is loaded by the one Planner session,
    -- which belongs to no project.
    IF v_audience = 'planner' AND v_project IS NOT NULL THEN
        RAISE EXCEPTION 'a planner skill is global, not %', v_project_slug;
    END IF;

    v_scope := CASE WHEN v_project IS NULL THEN 'global' ELSE 'project' END;

    -- A rejected name stays suppressed in its scope until the human reopens it,
    -- and the same is true of the suggestion signature this
    -- proposal would carry.
    v_name_key := 'name:' || v_scope || ':' || v_name;
    IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_name_key) THEN
        RAISE EXCEPTION 'the name % is suppressed in its scope', v_name;
    END IF;
    v_signature := CASE WHEN v_project_slug IS NULL THEN 'global'
                        ELSE v_project_slug END
                   || ':human:' || v_name;
    IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_signature) THEN
        RAISE EXCEPTION 'the signature % is suppressed until the human reopens it',
            v_signature;
    END IF;

    -- The same pending-proposal cap: a project holds at most three.
    SELECT count(*) INTO v_pending FROM skill_proposals p
    WHERE p.state = 'pending' AND p.project_id IS NOT DISTINCT FROM v_project;
    IF v_pending >= 3 THEN
        RAISE EXCEPTION 'a project holds at most three pending proposals';
    END IF;

    -- The human's text is the proposal's own suggestion record, in the same
    -- transaction, labelled as the human's rather than as untrusted model text.
    INSERT INTO skill_suggestions
        (project_id, kind, signature, audience, scope, evidence, occurrences,
         state, raised_by)
    VALUES (v_project, 'human', v_signature, v_audience, v_scope,
            jsonb_build_object('label', 'drafted by the human'), 1, 'proposed',
            v_actor)
    RETURNING id INTO v_suggestion;

    -- An update names the skill it updates; a new one leaves this NULL. A
    -- name clash with a *different* scope is the validator's refusal, not this
    -- function's — the same division the Planner's path has.
    SELECT s.id INTO v_skill FROM skills s
    WHERE s.audience = v_audience AND s.name = v_name
      AND s.project_id IS NOT DISTINCT FROM v_project;

    INSERT INTO skill_proposals
        (suggestion_id, skill_id, audience, project_id, name, stages, body,
         state, proposed_by)
    VALUES (v_suggestion, v_skill, v_audience, v_project, v_name, v_stages,
            v_body, 'pending', v_actor)
    RETURNING id INTO v_proposal;
    RETURN v_proposal;
END;
$$;

-- 2. Privileges ----------------------------------------------------------------

-- Missing capability is the lock: the panel's role may
-- file a human proposal and no other role may. The Planner keeps the one
-- drafting entry point it already had, ``tomsquad_propose_skill``, and is
-- granted nothing here — a human's proposal is the human's act, and no model
-- gains a capability it did not have before.
REVOKE EXECUTE ON FUNCTION
    tomsquad_human_propose_skill(text, text, text, text[], text, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    tomsquad_human_propose_skill(text, text, text, text[], text, text)
    TO tomsquad_panel;
