-- 0043_release_rollback_requests.sql — the panel's rollback request, and the
-- builder's answer to it.
--
-- The Release view offers one control: "Roll back to <previous>". It cannot run
-- the rollback. `agentctl release rollback` is the human's command
-- and it runs in the CLI, and the panel's role may perform no
-- human transition. So the control **asks through the queue**, exactly as the
-- Settings tab asks for an endpoint probe (0013): the panel inserts a row,
-- PostgreSQL's own notification is the doorbell, and the builder LISTENs, claims
-- the row and answers it.
--
-- **Why this table exists at all, and what it is not.** `release_rollbacks`
-- (0037) records a rollback that *happened*; `release.rollback()` writes it in
-- one transaction as the owner. That is a record and not a request, and 0037
-- grants the panel SELECT and no write of any kind. Nothing in the queue could
-- hold an order until this file, so the panel's control had no channel. This
-- table is that channel and nothing more.
--
-- **The answer is `answered`, and the row says the operator runs the command.**
-- The alternative — the builder running `release.rollback()`'s deploy argv itself —
-- is refused for a reason that is a fact about this tree rather than a
-- preference: `rollback()` writes `release_rollbacks` *and* its `release_smoke`
-- row as the **owner**, and 0037/0038 grant `tomsquad_builder` SELECT only on
-- both. A builder that moved the stack would leave no record of having done so,
-- which is the evidence loss those two stores exist to prevent; and granting it
-- INSERT to paper over that would widen a grant to make a feature work.
-- So the builder takes the order, marks it
-- answered, and the operator's own `agentctl release rollback` completes it.
--
-- **Numbering: 0043, and the gap before it is deliberate.** 0039 was written
-- later and 0040 … 0042 are unused. A database
-- that applies 0036 → 0037 → 0038 → 0043 reads `schema_migrations` at 43, and
-- a lower number applied afterwards leaves
-- `MAX(version)` at 43. That is legal because `migrate()` applies each file
-- independently and `schema_version()` is `MAX(version)`, never a count.
-- A reader who sees 38 → 43 must not have to work that out
-- from `db.py`.

CREATE TABLE release_rollback_requests (
    id            bigserial PRIMARY KEY,
    -- The release the person is on, and the one they are asking for. Both are
    -- FKs so a request can never name a manifest the store does not hold, and
    -- `from_manifest` may be NULL on a deployment whose first release is being
    -- re-deployed by hand.
    from_manifest bigint REFERENCES release_manifests (id),
    to_manifest   bigint NOT NULL REFERENCES release_manifests (id),
    requested_by  text NOT NULL,
    requested_at  timestamptz NOT NULL DEFAULT now(),
    state         text NOT NULL DEFAULT 'pending'
        CONSTRAINT release_rollback_requests_state_check
        CHECK (state IN ('pending','answered')),
    -- What the builder answered: empty while pending, and a sentence when
    -- answered. The sentence names the command the operator runs, so the
    -- person who pressed the control reads what to do next rather than
    -- guessing.
    reason        text NOT NULL DEFAULT '',
    answered_at   timestamptz
);

-- One read the panel and `release status` make: the newest request first.
CREATE INDEX release_rollback_requests_requested_at
    ON release_rollback_requests (requested_at DESC, id DESC);

-- The builder's claim reads by state, oldest first, exactly as 0013's does.
CREATE INDEX release_rollback_requests_pending
    ON release_rollback_requests (id) WHERE state = 'pending';

-- The panel writes one half and the builder the other (the rule
-- is proved by being absent for the role without it). Neither may DELETE or
-- TRUNCATE: a request is evidence from the moment it is filed.
GRANT SELECT, INSERT ON release_rollback_requests TO tomsquad_panel;
GRANT USAGE ON SEQUENCE release_rollback_requests_id_seq TO tomsquad_panel;
GRANT SELECT, UPDATE ON release_rollback_requests TO tomsquad_builder;

-- The doorbell, exactly as the probe channel has one: the notification carries
-- only the row's id, and the builder reads the row itself.
CREATE FUNCTION tomsquad_rollback_request_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('tomsquad_rollback_request', NEW.id::text);
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_rollback_request_notify_trigger
    AFTER INSERT ON release_rollback_requests
    FOR EACH ROW EXECUTE FUNCTION tomsquad_rollback_request_notify();
