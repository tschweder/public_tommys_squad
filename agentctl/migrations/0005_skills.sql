-- 0005_skills.sql — the skill store and the skill rule.
--
-- A skill proposal is untrusted model output and an approved skill becomes
-- part of a model's instructions, so this file is the enforcement,
-- not a convention: suggestions, proposals and versions exist only as rows in
-- this queue, no role may write those tables directly, every decision is a
-- function only one role may execute, and an approved version is immutable
-- with its sha256 recorded. The functions are SECURITY DEFINER with
-- ``SET search_path = pg_catalog, public`` and EXECUTE revoked from PUBLIC,
-- exactly as the functions in 0002_guard_and_roles.sql are.
--
-- Ownership: the functions are for ``tomsquad_intake`` and ``tomsquad_human``,
-- but owning them would need INSERT/UPDATE on the
-- skill tables for those roles, and those roles are granted SELECT
-- only and INSERT/UPDATE/DELETE goes to nobody; a SECURITY DEFINER function owned
-- by a role without the DML it performs cannot work. The functions therefore
-- run as the migration's own owner, as every function in 0002 does, and
-- the role each is *for* is expressed where it matters: the
-- EXECUTE grant, below.
--
-- A proposal is only ever a row: nothing here writes skill or proposal text
-- to a file, and no function in this file takes a path.

-- 1. The tables ---------------------------------------------------------------

-- One Skill Suggestion: evidence plus a proposed scope, with no skill text.
-- project_id NULL is the global scope. A signature is the detector's
-- or the Planner's own; it is what recurrence and suppression key on.
CREATE TABLE skill_suggestions (
    id bigserial PRIMARY KEY,
    project_id bigint REFERENCES projects,
    kind text NOT NULL CHECK (kind IN ('gate_repeat', 'retry_lesson', 'planner', 'human')),
    signature text NOT NULL,
    audience text NOT NULL CHECK (audience IN ('worker', 'planner')),
    scope text NOT NULL CHECK (scope IN ('project', 'global')),
    evidence jsonb NOT NULL DEFAULT '{}',
    occurrences int NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'proposed', 'dismissed')),
    raised_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    decided_by text,
    reason text
);

-- One skill: its identity, its scope, the Stage types it applies to, and the
-- version it currently is. NULL project_id is global. A name is unique within
-- an audience and a scope — a global skill and a project's skill of the same
-- name are different skills.
CREATE TABLE skills (
    id bigserial PRIMARY KEY,
    audience text NOT NULL CHECK (audience IN ('worker', 'planner')),
    project_id bigint REFERENCES projects,
    name text NOT NULL,
    stages text[] NOT NULL DEFAULT '{}',
    active boolean NOT NULL DEFAULT true,
    current_version int NOT NULL DEFAULT 0,
    retired_by text,
    retired_reason text
);
CREATE UNIQUE INDEX skills_identity ON skills (audience, COALESCE(project_id, 0), name);

-- One Skill Proposal: untrusted model text awaiting the human. skill_id NULL
-- is a new skill; a proposal for an existing name is an update. It lives here
-- and nowhere else, so a pending proposal can never load.
CREATE TABLE skill_proposals (
    id bigserial PRIMARY KEY,
    suggestion_id bigint REFERENCES skill_suggestions,
    skill_id bigint REFERENCES skills,
    audience text NOT NULL CHECK (audience IN ('worker', 'planner')),
    project_id bigint REFERENCES projects,
    name text NOT NULL,
    stages text[] NOT NULL DEFAULT '{}',
    body text NOT NULL,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'approved', 'rejected', 'superseded')),
    proposed_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    decided_by text,
    decided_at timestamptz,
    reason text
);

-- The approved versions. Insert-only: the trigger below refuses UPDATE and
-- DELETE to everyone, so an approved version never changes (no
-- self-editing) and an injection that checks the recorded hash always has
-- one to check against.
CREATE TABLE skill_versions (
    skill_id bigint NOT NULL REFERENCES skills,
    version int NOT NULL CHECK (version >= 1),
    body text NOT NULL,
    sha256 text NOT NULL,
    proposal_id bigint REFERENCES skill_proposals,
    approved_by text,
    approved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (skill_id, version)
);

CREATE FUNCTION tomsquad_skill_versions_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'skill_versions are immutable: % refused', TG_OP;
END;
$$;

CREATE TRIGGER tomsquad_skill_versions_guard_trigger
    BEFORE UPDATE OR DELETE ON skill_versions
    FOR EACH ROW EXECUTE FUNCTION tomsquad_skill_versions_guard();

-- What a rejection suppressed, until the human reopens it: a suggestion's
-- signature, or a name as "name:<scope>:<name>" where <scope> is the scope
-- the rejection happened in (project or global), the same two values
-- ``skill_suggestions.scope`` carries.
CREATE TABLE skill_suppressions (
    key text PRIMARY KEY,
    reason text NOT NULL,
    "by" text,
    "at" timestamptz NOT NULL DEFAULT now()
);

-- Every attempt records the skill versions it received; the
-- column exists from here so a reader never has to guess that it was absent.
ALTER TABLE attempts ADD COLUMN skills jsonb NOT NULL DEFAULT '[]';

-- 2. Raising a suggestion (the builder's and the panel's roles) -----------------

CREATE FUNCTION tomsquad_raise_suggestion(
    project_slug text, kind text, signature text, audience text, scope text,
    evidence jsonb, actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_kind text := kind;
    v_signature text := signature;
    v_audience text := audience;
    v_scope text := scope;
    v_evidence jsonb := COALESCE(evidence, '{}'::jsonb);
    v_actor text := actor;
    v_project bigint;
    v_id bigint;
    v_open int;
BEGIN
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
    IF v_open >= 5 THEN
        RAISE EXCEPTION 'a project holds at most five open suggestions';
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

-- 3. Filing a proposal (the Planner's role only) --------------------------------

CREATE FUNCTION tomsquad_propose_skill(
    project_slug text, audience text, name text, stages text[], body text,
    suggestion bigint, observation text, actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_project_slug text := project_slug;
    v_audience text := audience;
    v_name text := name;
    v_stages text[] := COALESCE(stages, '{}'::text[]);
    v_body text := body;
    v_suggestion bigint := suggestion;
    v_observation text := observation;
    v_actor text := actor;
    v_project bigint;
    v_scope text;
    v_signature text;
    v_name_key text;
    v_pending int;
    v_skill bigint;
    v_proposal bigint;
BEGIN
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
    v_name_key := 'name:' || v_scope || ':' || v_name;
    IF EXISTS (SELECT 1 FROM skill_suppressions s WHERE s.key = v_name_key) THEN
        RAISE EXCEPTION 'the name % is suppressed in its scope', v_name;
    END IF;

    IF v_suggestion IS NULL THEN
        -- No suggestion cited: the Planner's own observation becomes one, in
        -- the same transaction, labelled as the untrusted model text it is.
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
    IF v_pending >= 3 THEN
        RAISE EXCEPTION 'a project holds at most three pending proposals';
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

-- 4. The human's decisions (the panel's role only) ------------------------------

CREATE FUNCTION tomsquad_approve_skill(proposal bigint, body text, actor text)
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
    v_project_row bigint;
    v_stage text;
    v_total bigint;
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

    -- The injected-size cap: for every project the skill
    -- affects — every project, when it is global — the summed bytes of the
    -- active current versions it would receive for each of its Stage types
    -- must stay at or under 6144, with the approved text counted in place of
    -- the version it replaces.
    IF v_audience = 'worker' THEN
        FOR v_project_row IN
            SELECT p.id FROM projects p WHERE v_project IS NULL OR p.id = v_project
        LOOP
            FOREACH v_stage IN ARRAY v_stages LOOP
                SELECT COALESCE(sum(octet_length(x.body)), 0) INTO v_total
                FROM skills s
                JOIN skill_versions x
                  ON x.skill_id = s.id AND x.version = s.current_version
                WHERE s.audience = 'worker' AND s.active
                  AND (s.project_id IS NULL OR s.project_id = v_project_row)
                  AND v_stage = ANY (s.stages)
                  AND s.id <> v_skill;
                v_total := v_total + octet_length(v_body);
                IF v_total > 6144 THEN
                    RAISE EXCEPTION
                        'approving % would push project %''s % total to % bytes (cap 6144)',
                        v_name, v_project_row, v_stage, v_total;
                END IF;
            END LOOP;
        END LOOP;
    END IF;

    SELECT COALESCE(max(x.version), 0) INTO v_version FROM skill_versions x
    WHERE x.skill_id = v_skill;
    v_version := v_version + 1;

    INSERT INTO skill_versions
        (skill_id, version, body, sha256, proposal_id, approved_by, approved_at)
    VALUES (v_skill, v_version, v_body,
            encode(sha256(convert_to(v_body, 'UTF8')), 'hex'),
            v_proposal, v_actor, now());

    UPDATE skills SET current_version = v_version, active = true WHERE id = v_skill;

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

CREATE FUNCTION tomsquad_reject_skill(proposal bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_proposal bigint := proposal;
    v_reason text := reason;
    v_actor text := actor;
    v_row skill_proposals;
    v_signature text;
    v_name_key text;
BEGIN
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a rejection needs a reason';
    END IF;
    SELECT p.* INTO v_row FROM skill_proposals p
    WHERE p.id = v_proposal AND p.state = 'pending';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'proposal % is not pending', v_proposal;
    END IF;

    UPDATE skill_proposals
    SET state = 'rejected', decided_by = v_actor, decided_at = now(), reason = v_reason
    WHERE id = v_proposal;

    -- The suggestion's signature stays suppressed until the human reopens it.
    IF v_row.suggestion_id IS NOT NULL THEN
        SELECT s.signature INTO v_signature FROM skill_suggestions s
        WHERE s.id = v_row.suggestion_id;
        IF v_signature IS NOT NULL THEN
            INSERT INTO skill_suppressions (key, reason, "by", "at")
            VALUES (v_signature, v_reason, v_actor, now())
            ON CONFLICT (key) DO UPDATE
                SET reason = EXCLUDED.reason, "by" = EXCLUDED."by", "at" = now();
        END IF;
    END IF;

    -- ... and so does the rejected name, in the scope it was proposed for.
    v_name_key := 'name:'
                  || CASE WHEN v_row.project_id IS NULL THEN 'global' ELSE 'project' END
                  || ':' || v_row.name;
    INSERT INTO skill_suppressions (key, reason, "by", "at")
    VALUES (v_name_key, v_reason, v_actor, now())
    ON CONFLICT (key) DO UPDATE
        SET reason = EXCLUDED.reason, "by" = EXCLUDED."by", "at" = now();

    RETURN true;
END;
$$;

CREATE FUNCTION tomsquad_retire_skill(skill bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_skill bigint := skill;
    v_reason text := reason;
    v_actor text := actor;
BEGIN
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a retirement needs a reason';
    END IF;
    UPDATE skills
    SET active = false, retired_by = v_actor, retired_reason = v_reason
    WHERE id = v_skill AND active;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'skill % does not exist or is already retired', v_skill;
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION tomsquad_dismiss_suggestion(suggestion bigint, reason text, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_suggestion bigint := suggestion;
    v_reason text := reason;
    v_actor text := actor;
BEGIN
    IF v_reason IS NULL OR btrim(v_reason) = '' THEN
        RAISE EXCEPTION 'a dismissal needs a reason';
    END IF;
    UPDATE skill_suggestions
    SET state = 'dismissed', decided_by = v_actor, reason = v_reason, updated_at = now()
    WHERE id = v_suggestion AND state = 'open';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'suggestion % is not open', v_suggestion;
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION tomsquad_reopen(key text, actor text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_key text := key;
BEGIN
    DELETE FROM skill_suppressions s WHERE s.key = v_key;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'nothing is suppressed under %', v_key;
    END IF;
    RETURN true;
END;
$$;

-- 5. Privileges -----------------------------------------------------------------

-- Missing capability is the lock: the three roles may read the skill queue
-- and execute the one decision function each is for, and no role may write
-- these tables directly.
REVOKE EXECUTE ON FUNCTION
    tomsquad_raise_suggestion(text, text, text, text, text, jsonb, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    tomsquad_propose_skill(text, text, text, text[], text, bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_approve_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_reject_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_retire_skill(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_dismiss_suggestion(bigint, text, text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION tomsquad_reopen(text, text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION
    tomsquad_raise_suggestion(text, text, text, text, text, jsonb, text)
    TO tomsquad_builder, tomsquad_panel;
GRANT EXECUTE ON FUNCTION
    tomsquad_propose_skill(text, text, text, text[], text, bigint, text, text)
    TO tomsquad_planner;
GRANT EXECUTE ON FUNCTION tomsquad_approve_skill(bigint, text, text) TO tomsquad_panel;
GRANT EXECUTE ON FUNCTION tomsquad_reject_skill(bigint, text, text) TO tomsquad_panel;
GRANT EXECUTE ON FUNCTION tomsquad_retire_skill(bigint, text, text) TO tomsquad_panel;
GRANT EXECUTE ON FUNCTION tomsquad_dismiss_suggestion(bigint, text, text) TO tomsquad_panel;
GRANT EXECUTE ON FUNCTION tomsquad_reopen(text, text) TO tomsquad_panel;

GRANT SELECT ON skill_suggestions, skills, skill_proposals, skill_versions,
    skill_suppressions TO tomsquad_builder, tomsquad_panel, tomsquad_planner;
