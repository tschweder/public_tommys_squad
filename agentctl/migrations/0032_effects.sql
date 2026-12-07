-- 0032_effects.sql — durable effects — intent in the transaction,
-- acted on after commit.
--
-- A builder that writes a Task's state and dies before opening its pull request
-- leaves the queue ahead of the forge, and the crash between the two writes is
-- silent. This migration adds the table that makes the intent durable: a row is
-- written in the same transaction as the state write that implies it, and a
-- pump in the builder acts on it only after that transaction committed.
--
-- The table is a work list, not a lifecycle: it carries no Task state,
-- and nothing in the queue reads it to decide what a Task is. It is not a
-- second channel for an outcome either — a failed pull-request effect still
-- ends in the draft pull request the reconciler owes.
--
-- The columns, and the row's whole life:
--
--   kind              which handler performs the row. One handler per kind,
--                     named by the effects module's HANDLERS table; a kind this
--                     migration's deployment does not know is a health entry.
--   key               the coalescing key within the kind — the Task's branch for
--                     a pull-request effect — so a second intent for the same
--                     thing replaces the first rather than doubling it.
--   payload           the facts the handler needs, as data on the row: written
--                     by the transaction, read after commit, never read back from
--                     anywhere else.
--   generation        bumped by every coalescing write, so a handler can tell
--                     that its work was superseded while it was running.
--   seq               the pump's order; a bigserial, so the declared order is the
--                     order rows were written.
--   due_at            when the pump may take the row. ``Later`` moves it and
--                     leaves attempts alone: deferring is not failing.
--   attempts          how many times a handler has failed on this row. Past the
--                     ceiling the row is due no more and its failure is a health
--                     entry; it is never deleted, because the absence of a
--                     performed effect is a fact somebody must be able to read.
--   claimed_until     the lease one pump pass holds the row under, so two pumps
--                     take different rows and a crashed pump's row is taken again
--                     after the lease, not at once.
--   performed_at      set once, by the handler, after its side effect returned;
--                     a performed row is never taken again.
--   last_error        the last failure's text, for the health entry.
--
-- The pump takes a row with ``FOR UPDATE SKIP LOCKED`` — the one statement
-- the claim takes its work with — so two pumps never process one row.
--
-- Grants: the intent is written by whatever transaction already holds the state
-- write, and the builder's is the only role that writes a Task's state, so the
-- builder's role is the one role with SELECT, INSERT and UPDATE on this table.
-- The panel reads it and nothing else, exactly as 0002 gave the panel SELECT on
-- the queue it displays (the read is the lock, and the absence
-- is the write). The Planner's and the client's roles hold nothing here.
--
-- This migration creates no SECURITY DEFINER function: the effects module
-- writes this table with plain DML under the builder's own role, and an effect
-- that would need a right that role does not hold is a function with a name and
-- its own grant, not a wider GRANT.

CREATE TABLE effects (
    id bigserial PRIMARY KEY,
    kind text NOT NULL,
    key text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    generation integer NOT NULL DEFAULT 1,
    seq bigserial NOT NULL,
    due_at timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    claimed_until timestamptz,
    performed_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT effects_attempts_nonnegative CHECK (attempts >= 0),
    CONSTRAINT effects_generation_positive CHECK (generation >= 1)
);

-- Coalescing is a property of the table, not of the caller: one unperformed
-- intent per (kind, key), so a second enqueue replaces the first's payload and
-- bumps its generation. Partial, because a performed row is history and a new
-- intent for the same key is a new row.
CREATE UNIQUE INDEX effects_pending_kind_key
    ON effects (kind, key)
    WHERE performed_at IS NULL;

-- The pump's own read: the rows it may take, in seq order, skipping the ones
-- another pump holds or that are not yet due.
CREATE INDEX effects_due_seq
    ON effects (seq)
    WHERE performed_at IS NULL;

GRANT SELECT, INSERT, UPDATE ON effects TO tomsquad_builder;
GRANT SELECT ON effects TO tomsquad_panel;
GRANT USAGE ON SEQUENCE effects_id_seq, effects_seq_seq TO tomsquad_builder;
