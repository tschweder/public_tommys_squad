-- 0048_claim_skill_pins.sql — the claim pins the Task's skills.
--
-- 0047 gave a Task its skill names: `tasks.skills text[]`, written by the
-- Planner when it files the Task. Nothing yet said **when those names become
-- bytes**. Resolving them at each attempt would mean a skill retired or
-- superseded between filing and the attempt changed what ran without the human
-- seeing it, and a retry could run different instructions from the attempt it
-- follows. So at claim the set is **pinned** — each name
-- resolves to the current approved version and the sha256 recorded at its
-- approval — and the attempt runs exactly those bytes.
--
-- **The column.** `tasks.skill_pins jsonb NOT NULL DEFAULT '[]'` — the claim's
-- build state carries the list `[{name, version, sha256}]`, in name order, and
-- the shape `agentctl/queue.py`'s `parse_skill_pins` reads. A Task claimed again
-- (a requeue, a reclaim) is pinned again: the pin belongs to the execution the
-- claim opened, exactly as its epoch does.
--
-- **The pin is the claim statement's own expression, never a second
-- statement.** A read-then-write claim is forbidden: two claimants racing would
-- each resolve the library from a snapshot that predates the other's commit, and
-- a second statement could write pins for a Task the claimant no longer holds.
-- So `agentctl/queue.py`'s one UPDATE calls `tomsquad_pin_task_skills` in its
-- own SET, over the row it is already taking:
--
--     skill_pins = tomsquad_pin_task_skills(
--         t.project_id, t.skills,
--         ARRAY(SELECT s.type FROM task_stages s WHERE s.task_id = t.id))
--
-- **What it resolves, and why nothing about it can move later.**
--   - a Task that names skills pins exactly those names;
--   - a Task that names none pins the set its project and Stage types give it —
--     every active Worker skill scoped to the project or global whose `stages`
--     meet a Stage type the Task runs — so the claim is deterministic for every
--     Task;
--   - a retired skill, or one with no approved version, is not pinned: the pin
--     records what is approved *at the claim*, which is the moment the set
--     freezes. A retirement or a supersession after it changes nothing the
--     attempt loads, because the attempt reads the pinned version and never
--     `skills.current_version`;
--   - one entry per name. A name that exists both project-scoped and global is
--     the project's own skill, so a briefing can never carry two skills of one
--     name.
--
-- **The pin's sha256 is the hash approval recorded.** Nothing here recomputes
-- it: `skill_versions` is insert-only and its `sha256` is what the approval
-- wrote, so the pin is a record of the approved bytes. The attempt verifies the
-- body it loads against it and leaves out and reports a version whose bytes
-- moved.
--
-- **What it grants.** The function is not `SECURITY DEFINER`: the builder (the
-- one role that claims) already holds SELECT on `skills` and `skill_versions`,
-- so it reads them with its own rights. `EXECUTE` is revoked from `PUBLIC` and
-- granted to `tomsquad_builder` alone — the claimant. `tasks.skill_pins` joins
-- the builder's column-level `UPDATE` grant, which is the grant
-- this repository tests as the role rather than as the owner.
--
-- Numbering: 0047 is the highest applied migration, so this is 0048.
-- `agentctl/db.py`'s `EXPECTED_SCHEMA_VERSION` rises from 47 to 48 with it.

ALTER TABLE tasks ADD COLUMN skill_pins jsonb NOT NULL DEFAULT '[]'::jsonb;

-- The column is a list of pins and nothing else: its shape is the store's
-- contract (`queue.parse_skill_pins`), and the database refuses a value that is
-- not a JSON array at all.
ALTER TABLE tasks ADD CONSTRAINT tasks_skill_pins_is_a_list
    CHECK (jsonb_typeof(skill_pins) = 'array');

-- 1. The pin: each name to the version and sha256 the queue approves today -----

CREATE FUNCTION tomsquad_pin_task_skills(
    p_project bigint, p_names text[], p_stages text[]
) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog, public AS $$
    SELECT COALESCE(jsonb_agg(
               jsonb_build_object('name', pinned.name,
                                  'version', pinned.version,
                                  'sha256', pinned.sha256)
               ORDER BY pinned.name), '[]'::jsonb)
      FROM (
        SELECT DISTINCT ON (s.name) s.name, v.version, v.sha256
          FROM skills s
          JOIN skill_versions v
            ON v.skill_id = s.id AND v.version = s.current_version
         WHERE s.audience = 'worker'
           AND s.active
           AND s.current_version >= 1
           AND (s.project_id IS NULL OR s.project_id = p_project)
           AND s.stages && COALESCE(p_stages, '{}'::text[])
           AND (COALESCE(p_names, '{}'::text[]) = '{}'::text[]
                OR s.name = ANY (COALESCE(p_names, '{}'::text[])))
         ORDER BY s.name, s.project_id NULLS LAST
      ) AS pinned
$$;

REVOKE EXECUTE ON FUNCTION
    tomsquad_pin_task_skills(bigint, text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    tomsquad_pin_task_skills(bigint, text[], text[]) TO tomsquad_builder;

-- 2. The claim writes it -------------------------------------------------------

-- The builder's column-level grant on `tasks` (0002) names every column it may
-- write. The claim writes this one in its own statement, so it joins the list;
-- without this the claim is `permission denied for table tasks` in the deployed
-- stack, which an owner-connected test can never see.
GRANT UPDATE (skill_pins) ON tasks TO tomsquad_builder;
