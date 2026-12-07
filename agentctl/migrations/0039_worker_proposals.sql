-- 0039_worker_proposals.sql — a worker bundle is a row, and only a row.
--
-- A skill proposal is untrusted model output and an approved skill becomes part
-- of a model's instructions, so 0005 keeps it as a row that no role may write
-- directly and whose decisions are functions one role executes.
-- A **worker bundle** is the same object one level up — a Worker profile's own
-- fields, its project scope and its Stage types, plus the skill documents it
-- would carry — and this file makes it the same object in the same way:
--
--   * it is **inert**: a row grants nothing, loads nothing and reaches no Worker.
--     Nothing here takes a path, writes a file, or adds a tool;
--   * its state is a **closed set** the database enforces, and only the human's
--     functions move it. No role that can see this table may
--     UPDATE or DELETE it;
--   * it carries **no endpoint setting**: an endpoint is a deployment value,
--     so the bundle's `endpoint_preference` is a display hint the module
--     carries and this table has no column for. The approval's parts record the
--     preference the human was shown and write no endpoint anywhere.
--
-- The bundle carries the `scope` a profile names
-- and the `stages[]` it serves: without them the approval could not write a
-- profile `profiles.validate` accepts (a custom profile with no scope is
-- refused). Both columns are here, with the closed sets a database can hold:
-- `scope` is `project:<kebab-slug>` and `stages` is a non-empty subset of the
-- three Stage types a bundle may propose — never `docs`, whose profile is built
-- in — and `stage` is its first element.
--
-- The *validation* is not here either. `agentctl/worker_proposals.py` calls
-- `profiles.validate_fields`, `profiles.valid_scope` and `skills.validate` so
-- there is one copy of each rule; the checks below are the ones
-- a database can make about a row without restating a rule it cannot see — the
-- closed sets, and the bounds copied from the constants so a row outside them
-- cannot exist at all.
--
-- Numbering: 0043 was applied before this file, so this file applies *below*
-- the recorded maximum and `EXPECTED_SCHEMA_VERSION` stays 43. `migrate()` is
-- per-file and `schema_version()` is `MAX(version)`, so a lower number applied
-- after a higher one is legal and leaves the version where it is. Raising the
-- constant to 39 here would send it backwards.

CREATE TABLE worker_proposals (
    id bigserial PRIMARY KEY,

    -- The bundle's name: unique across every live proposal, and the same pattern
    -- a profile's name uses. A name is never reused by a rejected bundle either,
    -- because the row is kept as evidence.
    name text NOT NULL UNIQUE
        CONSTRAINT worker_proposals_name_check
        CHECK (name ~ '^[a-z0-9][a-z0-9-]{0,62}$'),

    -- The project the future profile is for: `project:<kebab-slug>` and nothing
    -- else. There is no global scope for a custom profile, so a bundle
    -- cannot carry one either.
    scope text NOT NULL
        CONSTRAINT worker_proposals_scope_check
        CHECK (scope ~ '^project:[a-z0-9]+(-[a-z0-9]+)*$'),

    -- The Stage types the profile serves: at least one, and only the three a
    -- bundle may propose. `docs` is a built-in's, because a docs Task plans its
    -- own units.
    stages text[] NOT NULL
        CONSTRAINT worker_proposals_stages_check
        CHECK (cardinality(stages) > 0
               AND stages <@ ARRAY['test', 'implementation', 'report']::text[]),

    -- The profile's own fields. `stage` is the first of `stages` — the field the
    -- loop and the editor already read — and the two bounds are copied from
    -- `profiles.MAX_TURNS` and `profiles.TIMEOUT_SECONDS`: a database cannot call
    -- the module, so the row refuses what the module would refuse on the facts a
    -- CHECK can hold. The module remains the authority on the message.
    stage text NOT NULL
        CONSTRAINT worker_proposals_stage_check
        CHECK (stage IN ('test', 'implementation', 'report')),

    CONSTRAINT worker_proposals_stage_first_check
        CHECK (stages[1] = stage),

    prompt_text text NOT NULL
        CONSTRAINT worker_proposals_prompt_check
        CHECK (length(prompt_text) BETWEEN 1 AND 32768),

    -- The four Sandbox tools, as an array of names. The subset rule is the
    -- module's (it names the offender); this refuses an empty set, which no
    -- Worker position may have.
    allowed_tools text[] NOT NULL
        CONSTRAINT worker_proposals_tools_check
        CHECK (cardinality(allowed_tools) > 0),

    max_turns int NOT NULL
        CONSTRAINT worker_proposals_max_turns_check
        CHECK (max_turns BETWEEN 1 AND 200),

    timeout int NOT NULL
        CONSTRAINT worker_proposals_timeout_check
        CHECK (timeout BETWEEN 10 AND 7200),

    -- The skill documents the bundle would carry, each awaiting its own proposal.
    -- A list, capped where a suggestion list is capped; the
    -- text inside is validated by `skills.validate`, never here.
    skills jsonb NOT NULL DEFAULT '[]'
        CONSTRAINT worker_proposals_skills_check
        CHECK (jsonb_typeof(skills) = 'array' AND jsonb_array_length(skills) <= 20),

    state text NOT NULL DEFAULT 'pending'
        CONSTRAINT worker_proposals_state_check
        CHECK (state IN ('pending', 'approved', 'rejected', 'withdrawn')),

    -- Who filed it, and when. The decision's own facts arrive with the
    -- approval function: the parts it wrote and the human's name, never a second
    -- state.
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),

    -- One approval, its four parts and each part's outcome, recorded so
    -- "why does this worker exist?" is answerable later. The endpoint preference
    -- is here *as shown*; no endpoint setting is written by any function.
    approval jsonb
        CONSTRAINT worker_proposals_approval_check
        CHECK (approval IS NULL OR jsonb_typeof(approval) = 'object'),
    decided_by text,
    decided_at timestamptz
);

-- The read the panel and the Planner make: live proposals, newest first.
CREATE INDEX worker_proposals_state ON worker_proposals (state, id DESC);

-- The rule is proved by being absent for the
-- role without it. The Planner files a pending bundle and reads; the panel reads
-- and decides nothing from here; no role updates or deletes, because a decision
-- is a function's and a decided row is evidence.
GRANT SELECT, INSERT ON worker_proposals TO tomsquad_planner;
GRANT SELECT ON worker_proposals TO tomsquad_panel;
GRANT USAGE ON SEQUENCE worker_proposals_id_seq TO tomsquad_planner;

-- 2. The Planner's door -----------------------------------------------------------
--
-- The one write the Planner's role has here: a pending row, or nothing. It is
-- `SECURITY DEFINER` with `SET search_path = pg_catalog, public` and EXECUTE
-- revoked from PUBLIC, exactly as 0005's `tomsquad_propose_skill` is — so the
-- role grants nothing by calling it, and the door that accepts the arguments is
-- the tool function, which validates the bundle through
-- `agentctl.worker_proposals` before it ever reaches this function.
--
-- **It cannot approve.** `state` is not a parameter: a row arrives `pending` and
-- stays so until the human's own function moves it. A caller
-- cannot name a state, because there is no argument to name it in.

CREATE FUNCTION tomsquad_propose_worker(
    name text, scope text, stage text, stages text[], prompt_text text,
    allowed_tools text[], max_turns int, timeout int, skills jsonb, actor text
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    filed bigint;
BEGIN
    IF jsonb_typeof(skills) <> 'array' THEN
        RAISE EXCEPTION 'skills must be an array of skill documents';
    END IF;

    INSERT INTO worker_proposals
        (name, scope, stage, stages, prompt_text, allowed_tools, max_turns,
         timeout, skills, state, created_by)
    VALUES
        (name, scope, stage, stages, prompt_text, allowed_tools, max_turns,
         timeout, skills, 'pending', actor)
    RETURNING id INTO filed;
    RETURN filed;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_propose_worker(text, text, text, text[], text,
                                                   text[], int, int, jsonb, text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_propose_worker(text, text, text, text[], text,
                                                  text[], int, int, jsonb, text)
    TO tomsquad_planner;

-- 3. The human's decision ---------------------------------------------------------
--
-- The panel's role flips a pending bundle and records the approval's parts. It
-- is `SECURITY DEFINER` with `SET search_path = pg_catalog, public`, EXECUTE is
-- revoked from PUBLIC and granted **only** to the panel's role: the builder and
-- the Planner are refused by the database, which proves the rule
-- rather than reading it.
--
-- What it does not do is as deliberate as what it does. It writes no file and no
-- profile — the two files are `agentctl/worker_proposals.approve`'s, and they are
-- written before this function is called — and it files no skill: each carried
-- skill is an ordinary `skill_proposals` row, filed through the panel's own
-- `tomsquad_human_propose_skill` in 0008, so the Skills tab's approval is still
-- what makes a skill load.
--
-- `parts` is the approval's record: a JSONB object naming each part and its
-- outcome — the profile and prompt written, each skill proposal filed and
-- pending, and the endpoint preference shown and not written.

CREATE FUNCTION tomsquad_approve_worker(bundle bigint, parts jsonb, actor text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    v_bundle bigint := bundle;
    v_parts jsonb := parts;
    v_actor text := actor;
    v_state text;
BEGIN
    IF v_parts IS NULL OR jsonb_typeof(v_parts) <> 'object' THEN
        RAISE EXCEPTION 'an approval''s parts are a JSON object';
    END IF;
    IF v_actor IS NULL OR btrim(v_actor) = '' THEN
        RAISE EXCEPTION 'an approval needs the human it is recorded under';
    END IF;

    SELECT state INTO v_state FROM worker_proposals WHERE id = v_bundle;
    IF v_state IS NULL THEN
        RAISE EXCEPTION 'unknown worker bundle %', v_bundle;
    END IF;
    IF v_state <> 'pending' THEN
        RAISE EXCEPTION 'worker bundle % is already %', v_bundle, v_state;
    END IF;

    UPDATE worker_proposals
    SET state = 'approved',
        approval = v_parts,
        decided_by = v_actor,
        decided_at = now()
    WHERE id = v_bundle AND state = 'pending';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'worker bundle % is no longer pending', v_bundle;
    END IF;
    RETURN true;
END;
$$;

REVOKE EXECUTE ON FUNCTION tomsquad_approve_worker(bigint, jsonb, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION tomsquad_approve_worker(bigint, jsonb, text)
    TO tomsquad_panel;
