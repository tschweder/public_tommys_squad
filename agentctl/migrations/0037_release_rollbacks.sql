-- 0037_release_rollbacks.sql — the restoration as a step in a sequence.
--
-- A release that goes wrong is repaired by restoring a manifest (0036) that ran
-- before it. That restoration is a fact of the deployment and belongs beside the
-- releases it moves between — but **it cannot be a column of `release_manifests`**:
-- 0036 made that table append-only, `UPDATE` is granted to no role at all, and a
-- manifest whose "restored by" column could be rewritten would stop being evidence
-- ("which bytes ran on the 4th"). A *later* fact about a
-- release gets its own insert-only row, read forward from the last id — the pattern
-- 0033's Agent Messages and 0038's `release_smoke` both keep.
--
-- So one row per restoration:
--
--   from_manifest  the release the deployment moved AWAY from — the manifest in
--                  force, which is the newest recorded one (or the one the command
--                  names it is leaving).
--   to_manifest    the release it moved TO — the manifest restored.
--   reason         why, as the command states it. A reason and not prose: the
--                  rollback's reason is one of a small set of sentences, and the row
--                  carries the sentence a person reads.
--   actor          who. The human's command records `cli`; no model reaches here.
--   at             when the row was written.
--
-- **Both columns are foreign keys to `release_manifests (id)` with no cascade.** A
-- rollback row outlives nothing and refers to evidence that is itself never deleted
-- (0036 grants no DELETE to any role), so a cascade would be a rule nothing can
-- exercise — and, more to the point, a manifest that vanished under a rollback would
-- be exactly the evidence loss this pair of tables exists to prevent.
--
-- The two ends must differ: a rollback to the release in force moves nowhere, and a
-- row saying otherwise would be a sequence that did not happen.
--
-- **The smoke fact is not here.** 0038 owns the smoke state in its own append-only
-- `release_smoke` store, and a rollback records *skipped* there against the manifest
-- it restored — one place where any manifest's smoke state lives, rather than a
-- second copy on this table that the Release view would have to reconcile.
--
-- Grants (the read is the lock, and the absence is the write):
--
--   the **owner** inserts through `agentctl.release.rollback` — the release runs in
--   the CLI, the human's own command, and `record` and this store
--   are written the same way.
--
--   the **panel's** role gets SELECT and nothing else. It shows the sequence; a
--   record of what was restored is not a capability to record one, and no panel
--   session can rewrite or remove one. No other role holds anything, and `PUBLIC`
--   holds nothing: a new table's default privileges are the owner's.
--
-- This migration creates no function and declares no SECURITY DEFINER anything: the
-- release writes with plain DML as the owner. A role that needed a right it does not
-- hold would get a function with a name and its own grant, never a wider GRANT.

CREATE TABLE release_rollbacks (
    id              bigserial PRIMARY KEY,
    from_manifest   bigint NOT NULL REFERENCES release_manifests (id),
    to_manifest     bigint NOT NULL REFERENCES release_manifests (id),
    reason          text NOT NULL,
    actor           text NOT NULL,
    at              timestamptz NOT NULL DEFAULT now(),

    -- A rollback moves between two different releases.
    CONSTRAINT release_rollbacks_moves_check
        CHECK (from_manifest <> to_manifest),
    -- The reason is written down: a row that says nothing does not say why.
    CONSTRAINT release_rollbacks_reason_check
        CHECK (length(reason) > 0),
    CONSTRAINT release_rollbacks_actor_check
        CHECK (length(actor) > 0)
);

-- The sequence is read for one manifest — what came before it and what replaced it —
-- so both ends are indexed and the newest first is the order read.
CREATE INDEX release_rollbacks_to_manifest ON release_rollbacks (to_manifest, id DESC);
CREATE INDEX release_rollbacks_from_manifest ON release_rollbacks (from_manifest, id DESC);

-- The panel shows the sequence; the release itself runs as the owner.
GRANT SELECT ON release_rollbacks TO tomsquad_panel;
