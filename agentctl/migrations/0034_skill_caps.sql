-- 0034_skill_caps.sql — the human's raise of the three skill caps.
--
-- The constants are three: the open-suggestion cap, the
-- pending-proposal cap and the injected-size cap per project and Stage type.
-- This migration rewrites the three SQL functions that hold them, and it
-- changes nothing else — no table, no column, no grant. The Python side of the
-- same numbers lives in ``agentctl/skills.py`` (``WORKER_SKILL_CAP_BYTES`` and
-- ``SUGGESTION_CAP``), and the two are pinned together by
-- ``tests/test_skill_store.py``.
--
-- **1. The injected-size cap stops refusing, and it reports instead.**
-- ``tomsquad_approve_skill`` used to raise for a Worker skill that pushed any
-- project's per-Stage total past 6144 bytes, which made the human's own
-- approval of a lesson they had read a blocker. It now **stores the version
-- exactly as it stores one that fits** and reports the excess twice: a
-- **NOTICE** naming each project and Stage a Worker skill — or each project a
-- Planner skill — would put past the cap, and one **``skill_cap_warning`` row
-- in ``events``** for readers that raise no NOTICE (the deployment's SQLAlchemy
-- driver turns NOTICEs into silence, so the panel reads the row). Nothing is
-- lost by that: the briefing's seam (``agentctl/carry.py``) still injects
-- nothing past the cap and reports every skill it leaves out
-- (``skills.cap_exceeded``), so a project's briefings stay bounded; the
-- approval's job is to tell the human when they cross the line, and the
-- briefing's is to keep the line. The row carries the same one line of fields
-- (``cap``, ``total``, ``stage``, ``project``) and, after ``detail=``, the
-- sentence, so the panel quotes it without parsing one sentence out of another.
--
-- The cap itself rises to 32768 bytes per project and Stage type:
-- a project may now hold a handful of full-sized skills. A single
-- skill body is still at most 16384 bytes, unchanged.
--
-- **2. The two queue caps rise to twenty.** A project holds at most twenty
-- open suggestions and at most twenty pending proposals. Three pending
-- proposals was a hard cap that made filing an ordinary planning session
-- difficult, and five open suggestions filled up long before the human had
-- read them. The counts are still the project's own (a global cap of the same
-- number governs the global scope of suggestions), and the counters are the
-- same statements with a new number.
--
-- Ownership is unchanged: every function below is SECURITY DEFINER and runs as
-- the migration's own owner, exactly as it did in 0005 and 0008; that makes
-- ``CREATE OR REPLACE FUNCTION`` keep the owner and the EXECUTE grants the
-- earlier migrations gave, which is what this file relies on and asserts
-- nothing about.

-- 1. The approval: a warning, never a refusal ---------------------------------

CREATE OR REPLACE FUNCTION tomsquad_approve_skill(proposal bigint, body text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_proposal bigint := proposal;
    v_body text := body;
    v_actor text := actor;
    v_row skill_proposals;
    v_skill bigint;
    v_version int;
    v_project bigint;
    v_audience text;
    v_name text;
    v_stages text[];
    v_project_row record;
    v_stage text;
    v_total bigint;
    -- The injected-size cap per project and Stage type
    -- (``agentctl/skills.py`` holds the same number).
    v_cap constant bigint := 32768;
    -- The one warning this approval has raised, for the panel's answer: the
    -- panel's database role may not read the skill tables (it reads proposals),
    -- so the function states what it measured and the panel quotes it.
    v_cap_warning text := NULL;
    v_first_warning text := NULL;
BEGIN
    SELECT p.* INTO v_row FROM skill_proposals p WHERE p.id = v_proposal;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown proposal %', v_proposal;
    END IF;
    IF v_row.state <> 'pending' THEN
        RAISE EXCEPTION 'proposal % is already %', v_proposal, v_row.state;
    END IF;

    -- The text approved is the human's edit when there is one, and the
    -- proposal's own text otherwise.
    v_body := COALESCE(v_body, v_row.body);
    IF v_body IS NULL OR octet_length(v_body) > 16384 THEN
        RAISE EXCEPTION 'a skill body is at most 16384 bytes';
    END IF;

    v_audience := v_row.audience;
    v_project := v_row.project_id;
    v_name := v_row.name;
    v_stages := COALESCE(v_row.stages, '{}'::text[]);

    SELECT s.id INTO v_skill FROM skills s
    WHERE s.audience = v_audience AND s.name = v_name
      AND s.project_id IS NOT DISTINCT FROM v_project;
    IF v_skill IS NULL THEN
        INSERT INTO skills (audience, project_id, name, stages, active, current_version)
        VALUES (v_audience, v_project, v_name, v_stages, true, 0)
        RETURNING id INTO v_skill;
    ELSE
        UPDATE skills SET name = v_name, stages = v_stages, active = true
        WHERE id = v_skill;
    END IF;

    -- The injected-size report, and it decides nothing. For every project the
    -- skill affects — every project, when it is global — and every Stage type
    -- it declares, the summed bytes of the active current versions it would
    -- receive, with the approved text counted in place of the version it
    -- replaces. Past the cap the approval says so in a NOTICE and still
    -- creates the version: the human has read the text and decided, and the
    -- briefing's own seam is what keeps a briefing bounded.
    IF v_audience = 'worker' THEN
        FOR v_project_row IN
            SELECT p.id, p.slug FROM projects p WHERE v_project IS NULL OR p.id = v_project
        LOOP
            FOREACH v_stage IN ARRAY v_stages LOOP
                SELECT COALESCE(sum(octet_length(x.body)), 0) INTO v_total
                FROM skills s
                JOIN skill_versions x
                  ON x.skill_id = s.id AND x.version = s.current_version
                WHERE s.audience = 'worker' AND s.active
                  AND (s.project_id IS NULL OR s.project_id = v_project_row.id)
                  AND v_stage = ANY (s.stages)
                  AND s.id <> v_skill;
                v_total := v_total + octet_length(v_body);
                IF v_total > v_cap THEN
                    -- One line: the fields, then the sentence. PostgreSQL gives
                    -- psycopg the whole of it in ``message_primary``, and the
                    -- panel parses that field, so nothing a reader needs may be
                    -- on a second line.
                    v_cap_warning := 'skill_cap_exceeded cap=' || v_cap
                        || ' total=' || v_total || ' stage=' || v_stage
                        || ' project=' || v_project_row.slug
                        || ' detail=approving ' || v_name || ' puts project '
                        || v_project_row.slug || chr(39) || ' ' || v_stage
                        || ' total at ' || v_total || ' bytes, over the '
                        || v_cap || '-byte cap; it is approved anyway, and the'
                        || ' briefing drops what does not fit';
                    RAISE NOTICE '%', v_cap_warning;
                    v_first_warning := COALESCE(v_first_warning, v_cap_warning);
                END IF;
            END LOOP;
        END LOOP;
    ELSE
        -- A Planner skill is written into the read-only volume whole, so the
        -- bound it is reported against is the one body cap, summed over the
        -- global scope it lives in.
        SELECT COALESCE(sum(octet_length(x.body)), 0) INTO v_total
        FROM skills s
        JOIN skill_versions x ON x.skill_id = s.id AND x.version = s.current_version
        WHERE s.audience = 'planner' AND s.active
          AND s.project_id IS NULL
          AND s.id <> v_skill;
        v_total := v_total + octet_length(v_body);
        IF v_total > v_cap THEN
            v_cap_warning := 'skill_cap_exceeded cap=' || v_cap
                || ' total=' || v_total || ' stage=planner project='
                || ' detail=approving ' || v_name || ' puts the global Planner'
                || ' skills at ' || v_total || ' bytes, over the ' || v_cap
                || '-byte cap; it is approved anyway';
            RAISE NOTICE '%', v_cap_warning;
            v_first_warning := COALESCE(v_first_warning, v_cap_warning);
        END IF;
    END IF;

    SELECT COALESCE(max(x.version), 0) INTO v_version FROM skill_versions x
    WHERE x.skill_id = v_skill;
    v_version := v_version + 1;

    INSERT INTO skill_versions
        (skill_id, version, body, sha256, proposal_id, approved_by, approved_at)
    VALUES (v_skill, v_version, v_body,
            encode(sha256(convert_to(v_body, 'UTF8')), 'hex'),
            v_proposal, v_actor, now());

    -- The new version is current from here on, so the next approval in the same
    -- transaction counts it.
    UPDATE skills SET current_version = v_version, active = true WHERE id = v_skill;

    -- The cap report, once, and it decides nothing — the approval has already
    -- happened. The row is the event the human's own action made, and
    -- ``tomsquad_approve_skill`` runs as this migration's owner, so it is
    -- written here rather than by a second call. A reader that raised no NOTICE
    -- of its own — ``driver`` under SQLAlchemy, which turns every NOTICE into
    -- silence — still reads it.
    IF v_first_warning IS NOT NULL THEN
        INSERT INTO events (component, kind, project_id, payload)
        VALUES ('skills', 'skill_cap_warning', v_project,
                jsonb_build_object('warning', v_cap_warning, 'total', v_total,
                                   'stage', v_stage, 'cap', v_cap,
                                   'detail', split_part(v_first_warning, 'detail=', 2),
                                   'approved_by', v_actor,
                                   'proposal', v_proposal, 'skill', v_skill));
    END IF;

    UPDATE skill_proposals
    SET state = 'approved', decided_by = v_actor, decided_at = now(), skill_id = v_skill
    WHERE id = v_proposal;

    -- Any other pending proposal for the same skill is now stale.
    UPDATE skill_proposals
    SET state = 'superseded', decided_by = v_actor, decided_at = now()
    WHERE state = 'pending' AND id <> v_proposal
      AND audience = v_audience
      AND project_id IS NOT DISTINCT FROM v_project
      AND name = v_name;

    RETURN v_skill;
END;
$$;

-- 2. The two queue caps: twenty -----------------------------------------------

CREATE OR REPLACE FUNCTION tomsquad_raise_suggestion(
    project_slug text, kind text, signature text, audience text, scope text,
    evidence jsonb, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_kind text := kind;
    v_signature text := signature;
    v_audience text := audience;
    v_scope text := scope;
    v_evidence jsonb := evidence;
    v_actor text := actor;
    v_project bigint;
    v_id bigint;
    v_open int;
    v_prior bigint;
    -- The open-suggestion cap for one scope.
    v_cap constant bigint := 20;
BEGIN
    -- The same body as 0005's function, to the byte, except the cap it reads.
    v_evidence := COALESCE(evidence, '{}'::jsonb);
    IF v_signature IS NULL OR btrim(v_signature) = '' THEN
        RAISE EXCEPTION 'a suggestion needs a signature';
    END IF;
    IF v_project_slug IS NOT NULL THEN
        SELECT p.id INTO v_project FROM projects p WHERE p.slug = v_project_slug;
        IF v_project IS NULL THEN
            RAISE EXCEPTION 'unknown project %', v_project_slug;
        END IF;
    END IF;
    IF v_scope = 'project' AND v_project IS NULL THEN
        RAISE EXCEPTION 'a project-scoped suggestion needs a project';
    END IF;

    -- A suppressed signature stays refused until the human reopens it.
    IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_signature) THEN
        RAISE EXCEPTION 'the signature % is suppressed until the human reopens it',
            v_signature;
    END IF;

    -- Recurrence is one row's count, not a second row.
    SELECT s.id INTO v_id FROM skill_suggestions s
    WHERE s.signature = v_signature AND s.state = 'open'
      AND s.project_id IS NOT DISTINCT FROM v_project
    ORDER BY s.id
    LIMIT 1;
    IF v_id IS NOT NULL THEN
        UPDATE skill_suggestions
        SET occurrences = occurrences + 1, updated_at = now()
        WHERE id = v_id;
        RETURN v_id;
    END IF;

    SELECT count(*) INTO v_open FROM skill_suggestions s
    WHERE s.state = 'open' AND s.project_id IS NOT DISTINCT FROM v_project;
    IF v_open >= v_cap THEN
        -- The refusal names a suggestion the human may dismiss and try
        -- again, so the cap tells the caller what to do about it.
        SELECT s.id INTO v_prior FROM skill_suggestions s
        WHERE s.state = 'open' AND s.project_id IS NOT DISTINCT FROM v_project
        ORDER BY s.updated_at, s.id
        LIMIT 1;
        RAISE EXCEPTION 'a project holds at most twenty open suggestions;'
                        ' dismiss suggestion % first', v_prior;
    END IF;

    INSERT INTO skill_suggestions
        (project_id, kind, signature, audience, scope, evidence, occurrences,
         state, raised_by)
    VALUES (v_project, v_kind, v_signature, v_audience, v_scope, v_evidence, 1,
            'open', v_actor)
    RETURNING id INTO v_id;
    RETURN v_id;
END;
$$;

CREATE OR REPLACE FUNCTION tomsquad_propose_skill(
    project_slug text, audience text, name text, stages text[], body text,
    suggestion bigint, observation text, actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_audience text := audience;
    v_name text := name;
    v_stages text[] := stages;
    v_body text := body;
    v_suggestion bigint := suggestion;
    v_observation text := observation;
    v_actor text := actor;
    v_project bigint;
    v_skill bigint;
    v_proposal bigint;
    v_pending bigint;
    v_scope text;
    v_signature text;
    v_name_key text;
    -- The pending-proposal cap for one project.
    v_cap constant bigint := 20;
BEGIN
    IF v_audience NOT IN ('worker', 'planner') THEN
        RAISE EXCEPTION 'unknown audience %', v_audience;
    END IF;
    IF v_name IS NULL OR v_name !~ '^[a-z0-9]+(-[a-z0-9]+)*$' OR length(v_name) > 64 THEN
        RAISE EXCEPTION 'a skill name is kebab-case and at most 64 characters';
    END IF;
    IF v_body IS NULL OR octet_length(v_body) > 16384 THEN
        RAISE EXCEPTION 'a skill body is at most 16384 bytes';
    END IF;
    v_stages := COALESCE(v_stages, '{}'::text[]);
    IF v_project_slug IS NOT NULL THEN
        SELECT p.id INTO v_project FROM projects p WHERE p.slug = v_project_slug;
        IF v_project IS NULL THEN
            RAISE EXCEPTION 'unknown project %', v_project_slug;
        END IF;
    END IF;
    -- A Planner skill is global, and cases 0005 and 0008 refuse a project with it.
    IF v_audience = 'planner' AND v_project IS NOT NULL THEN
        RAISE EXCEPTION 'a planner skill is global, not %', v_project_slug;
    END IF;

    v_scope := CASE WHEN v_project IS NULL THEN 'global' ELSE 'project' END;
    v_name_key := 'name:' || v_scope || ':' || v_name;
    IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_name_key) THEN
        RAISE EXCEPTION 'the name % is suppressed in its scope', v_name;
    END IF;

    IF v_suggestion IS NULL THEN
        IF v_observation IS NULL OR btrim(v_observation) = '' THEN
            RAISE EXCEPTION
                'a proposal that cites no suggestion needs the Planner''s observation';
        END IF;
        v_signature := CASE WHEN v_project_slug IS NULL THEN 'global'
                            ELSE v_project_slug END
                       || ':planner:' || v_name;
        IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_signature) THEN
            RAISE EXCEPTION 'the signature % is suppressed until the human reopens it',
                v_signature;
        END IF;
        INSERT INTO skill_suggestions
            (project_id, kind, signature, audience, scope, evidence, occurrences,
             state, raised_by)
        VALUES (v_project, 'planner', v_signature, v_audience, v_scope,
                jsonb_build_object('observation', v_observation,
                                   'label', 'untrusted model text'),
                1, 'proposed', v_actor)
        RETURNING id INTO v_suggestion;
    ELSE
        SELECT s.signature INTO v_signature FROM skill_suggestions s
        WHERE s.id = v_suggestion;
        IF v_signature IS NULL THEN
            RAISE EXCEPTION 'unknown suggestion %', v_suggestion;
        END IF;
        IF EXISTS (SELECT 1 FROM skill_suppressions x WHERE x.key = v_signature) THEN
            RAISE EXCEPTION 'the signature % is suppressed until the human reopens it',
                v_signature;
        END IF;
        UPDATE skill_suggestions
        SET state = 'proposed', updated_at = now()
        WHERE id = v_suggestion AND state IN ('open', 'proposed');
        IF NOT FOUND THEN
            RAISE EXCEPTION 'the suggestion % is not open', v_suggestion;
        END IF;
    END IF;

    SELECT count(*) INTO v_pending FROM skill_proposals p
    WHERE p.state = 'pending' AND p.project_id IS NOT DISTINCT FROM v_project;
    IF v_pending >= v_cap THEN
        RAISE EXCEPTION 'a project holds at most twenty pending proposals; approve or reject one first';
    END IF;

    -- An update names the skill it updates; a new one leaves this NULL.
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

CREATE OR REPLACE FUNCTION tomsquad_human_propose_skill(
    project_slug text, audience text, name text, stages text[], body text,
    actor text)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_audience text := audience;
    v_name text := name;
    v_stages text[] := stages;
    v_body text := body;
    v_actor text := actor;
    v_project bigint;
    v_skill bigint;
    v_suggestion bigint;
    v_proposal bigint;
    v_pending bigint;
    v_scope text;
    v_signature text;
    v_name_key text;
    -- The same pending-proposal cap: a project holds at most twenty.
    v_cap constant bigint := 20;
BEGIN
    IF v_audience NOT IN ('worker', 'planner') THEN
        RAISE EXCEPTION 'unknown audience %', v_audience;
    END IF;
    IF v_name IS NULL OR v_name !~ '^[a-z0-9]+(-[a-z0-9]+)*$' OR length(v_name) > 64 THEN
        RAISE EXCEPTION 'a skill name is kebab-case and at most 64 characters';
    END IF;
    IF v_body IS NULL OR octet_length(v_body) > 16384 THEN
        RAISE EXCEPTION 'a skill body is at most 16384 bytes';
    END IF;
    v_stages := COALESCE(v_stages, '{}'::text[]);
    IF v_project_slug IS NOT NULL THEN
        SELECT p.id INTO v_project FROM projects p WHERE p.slug = v_project_slug;
        IF v_project IS NULL THEN
            RAISE EXCEPTION 'unknown project %', v_project_slug;
        END IF;
    END IF;
    -- A Planner skill is global, and cases 0005 and 0008 refuse a project with it.
    IF v_audience = 'planner' AND v_project IS NOT NULL THEN
        RAISE EXCEPTION 'a planner skill is global, not %', v_project_slug;
    END IF;

    v_scope := CASE WHEN v_project IS NULL THEN 'global' ELSE 'project' END;
    -- A rejected name stays suppressed in its scope until the human reopens it,
    -- and the same is true of the suggestion signature this proposal carries.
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

    SELECT count(*) INTO v_pending FROM skill_proposals p
    WHERE p.state = 'pending' AND p.project_id IS NOT DISTINCT FROM v_project;
    IF v_pending >= v_cap THEN
        RAISE EXCEPTION 'a project holds at most twenty pending proposals; approve or reject one first';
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
