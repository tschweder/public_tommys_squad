-- 0010_replay.sql — the replay corpus and the candidate registry.
--
-- A change to a Worker's profile, its prompt, the Worker model or a skill is
-- invisible until Tasks fail differently, and the system already
-- holds the data that measures one: every finished Task has a pinned base SHA
-- and an Acceptance Command, so a past Task can be run again under a new
-- configuration and judged by the same gate. This file is the store that
-- material makes: a *replay case* from a finished code Task, a *replay set* of
-- cases the human curates, a *candidate configuration* addressed by its
-- sha256, and a *run*'s recorded verdict. It holds no runner and promotes
-- nothing — the runner and the promotion gate are 0011's — and nothing here
-- writes to a live Task.
--
-- The record is append-only: the triggers below
-- refuse UPDATE and DELETE on ``replay_cases``, ``replay_candidates`` and
-- ``replay_runs`` to everyone, so "why did we switch prompts?" has an answer
-- later and a candidate's stored config always still hashes to the sha256 it
-- is keyed by. ``replay_sets`` is deliberately *not* under that trigger: a set
-- is a named list the human curates, not evidence, and curating it is editing
-- it. No role is granted write on a set here, either: the curation route's
-- grant belongs with it, exactly as the promotion function does.
--
-- Grants, deliberately (missing capability is the lock): the
-- builder is the one role that records the corpus and the registry, because
-- what it records comes from the Tasks it finished; it receives SELECT and
-- INSERT on ``replay_cases`` and ``replay_candidates``. The SELECT is not
-- decoration: PostgreSQL refuses an upsert (and
-- a WHERE-qualified UPDATE) to a role without SELECT on the table, so every
-- write granted here carries the SELECT it needs, and an idempotent
-- ``ON CONFLICT DO NOTHING`` is exactly that shape. The panel and the Planner
-- receive SELECT and nothing else: the panel shows the corpus and drives the
-- human's promotion, which is a SECURITY DEFINER function like
-- every other human function, and the Planner decides nothing here. No role
-- receives UPDATE or DELETE on any of these tables at all; the triggers refuse
-- them even where a grant might exist. ``replay_runs`` is written by the
-- runner, and its grant belongs in 0011 with the runner that uses it.

-- 1. The corpus, the registry and the runs ---------------------------------------

-- One replay case: a finished code Task, pinned by its id and the base SHA its
-- Stages ran from, with the Frozen Test Set's hashes and the Acceptance
-- Command a replay would judge it by. The foreign key takes no
-- action on delete: the case is evidence about that Task, so the Task cannot
-- be removed from underneath it.
CREATE TABLE replay_cases (
    id bigserial PRIMARY KEY,
    task_id bigint NOT NULL REFERENCES tasks,
    base_sha text NOT NULL,
    acceptance text NOT NULL,
    frozen jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One replay set: a named list of cases, curated by the human from real Tasks.
-- ``case_ids`` is an array, not a join table, because the list is
-- the whole of the set and the order in it carries no meaning.
CREATE TABLE replay_sets (
    id bigserial PRIMARY KEY,
    name text NOT NULL UNIQUE,
    case_ids bigint[] NOT NULL DEFAULT '{}'
);

-- One candidate configuration, addressed by the sha256 of its canonical form
-- (``agentctl/replay.py``). The same logical configuration can only ever be
-- one row, because a different sha256 is a different configuration.
CREATE TABLE replay_candidates (
    sha256 text PRIMARY KEY,
    config jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One replay run: a case under a candidate, with the gate's verdict, the
-- attempt count, the tokens and whatever evidence the runner records.
-- ``verdict`` carries no CHECK here on purpose: the gate owns that
-- vocabulary, and a second definition in this file would drift
-- from it. This run writes no branch and opens no pull request.
CREATE TABLE replay_runs (
    id bigserial PRIMARY KEY,
    candidate text NOT NULL REFERENCES replay_candidates (sha256),
    case_id bigint NOT NULL REFERENCES replay_cases (id),
    verdict text NOT NULL,
    attempts int NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    tokens_in int NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
    tokens_out int NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
    evidence jsonb NOT NULL DEFAULT '{}',
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- 2. Append-only, enforced --------------------------------------------------------

-- The record is evidence and never changes: one guard, on the three evidence
-- tables, refusing both UPDATE and DELETE to every role (the superuser
-- included), exactly as 0005's ``tomsquad_skill_versions_guard`` refuses them
-- on an approved version. TRUNCATE is not a row operation and is deliberately
-- not covered: the test fixtures reset a throwaway database with it.
CREATE FUNCTION tomsquad_replay_append_only_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the replay record is append-only: % on % refused',
        TG_OP, TG_TABLE_NAME;
END;
$$;

CREATE TRIGGER tomsquad_replay_cases_guard_trigger
    BEFORE UPDATE OR DELETE ON replay_cases
    FOR EACH ROW EXECUTE FUNCTION tomsquad_replay_append_only_guard();

CREATE TRIGGER tomsquad_replay_candidates_guard_trigger
    BEFORE UPDATE OR DELETE ON replay_candidates
    FOR EACH ROW EXECUTE FUNCTION tomsquad_replay_append_only_guard();

CREATE TRIGGER tomsquad_replay_runs_guard_trigger
    BEFORE UPDATE OR DELETE ON replay_runs
    FOR EACH ROW EXECUTE FUNCTION tomsquad_replay_append_only_guard();

-- 3. Privileges -------------------------------------------------------------------

-- The builder records the corpus from the Tasks it finished, and the SELECT it
-- needs to do so idempotently (the upsert rule, above). It reads the sets and
-- the runs; it writes neither.
GRANT SELECT, INSERT ON replay_cases, replay_candidates TO tomsquad_builder;
GRANT SELECT ON replay_sets, replay_runs TO tomsquad_builder;
GRANT USAGE ON SEQUENCE replay_cases_id_seq TO tomsquad_builder;

-- The panel shows this record and drives the human's promotion; the Planner
-- reads it and decides nothing. Neither may record, run or
-- promote: none of those is a model's act.
GRANT SELECT ON replay_cases, replay_sets, replay_candidates, replay_runs
    TO tomsquad_panel, tomsquad_planner;
