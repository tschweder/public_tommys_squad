-- 0049_health_claims.sql — the narrow first-party health board.
--
-- Three ad-hoc health mechanisms exist and none is a shared contract: the
-- builder's `builder_status` heartbeat whose `state` is the desired control
-- value and not health, TPH's `GET /health` that nothing reads, and research's
-- unconditional `{"ok": true}`. This file is the one row behind the one board.
--
-- **One row per claimed name.** `health_claims.name` is the primary key: the
-- four first-party services — builder, panel, board-mcp and tph — each claim
-- their own name once. The claim is one statement's own condition
-- (`agentctl/health.py`), never a read-then-write: a free name
-- is inserted, the same instance may reclaim its row, and another instance may
-- reclaim it only once the row's last beat is older than the 30 s lease. That
-- is what lets a Compose restart reclaim its name instead of being refused
-- forever, and it is why the refusal names the live holder.
--
-- **The states are a closed set.** `starting`, `ready`, `paused` and `error`
-- are the only four the table accepts. `starting` is the state a claim is
-- inserted with (it has not beaten yet); a beat records whatever it reports.
-- The board derives the *served* state from the row and the current instant —
-- a beat older than the lease is `error`, because silence is never ready — and
-- that derivation is `agentctl/health.py`'s, not this table's. A fifth state
-- cannot be added silently: the CHECK refuses it where it is written.
--
-- **No exit code.** No record states the 0/1/2/3 mapping, so this table has no
-- exit-code column and no integer is mapped to a state here.
--
-- **No function.** Every claimant reads and writes its own row through the
-- ordinary statements its role is granted; there is no SECURITY DEFINER door
-- to widen. `release` names the instance as well as the name, so a stopping
-- process deletes only the claim it made and never another instance's.
--
-- **The grants.** The four claiming roles are the builder's, the panel's, the
-- external client's (board-mcp's second door) and the Planner's (tph): each
-- holds SELECT, INSERT, UPDATE and DELETE on this one table and nothing else
-- moves. PUBLIC is revoked, so no other role reads or writes a claim.
--
-- Numbering: 0048 is the highest applied migration, so this is 0049.
-- `agentctl/db.py`'s `EXPECTED_SCHEMA_VERSION` rises from 48 to 49 with it.

CREATE TABLE health_claims (
    -- The claimed service name: a primary key, so a name holds one live claim.
    name text PRIMARY KEY
        CONSTRAINT health_claims_name_check
        CHECK (name IN ('builder', 'panel', 'board-mcp', 'tph')),

    -- The claiming process: host (the Compose container) and pid. `release`
    -- deletes only by name AND instance, so a stop never deletes another's.
    instance text NOT NULL
        CONSTRAINT health_claims_instance_check
        CHECK (length(instance) > 0),

    -- The closed set of four. `starting` is the inserted state; a beat writes
    -- `ready`, `paused` or `error` (or `starting` again, which is still one of
    -- the four). The board's derivation lives in `agentctl/health.py`.
    state text NOT NULL DEFAULT 'starting'
        CONSTRAINT health_claims_state_check
        CHECK (state IN ('starting', 'ready', 'paused', 'error')),

    -- When this instance claimed the name, and when it last beat. A NULL beat
    -- is a claim that has not beaten yet: the board serves it as `starting`
    -- until the claimed-at instant itself is older than the lease.
    claimed_at timestamptz NOT NULL DEFAULT now(),
    beat_at timestamptz
);

-- The reads and the claim's one statement name the primary key; the board's
-- list is ordered by name, which the index also answers.
CREATE INDEX health_claims_beat_at ON health_claims (beat_at);

-- The four claiming services, and nobody else. No role needs a sequence (the
-- key is the name), and PUBLIC holds nothing.
REVOKE ALL ON health_claims FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON health_claims
    TO tomsquad_builder, tomsquad_panel, tomsquad_client, tomsquad_planner;
