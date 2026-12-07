-- 0033_agent_messages.sql — a message is a typed record, never a
-- conversation.
--
-- An Agent Message is one row of typed traffic that a Task produces: a Worker's
-- report, a note, a hand-back, an attention request. It is **a record and not a
-- conversation** — the row carries what happened, and nothing in it is read back
-- as an instruction to anything. No message contains or implies
-- a grant of a tool, a path, a release or a merge; there is no column here that
-- could carry one, and the tests assert that absence.
--
-- The table is shaped after 0020's Board Message (the insert-only row), and it
-- keeps 0020's rule: **no read receipt exists and therefore no UPDATE is granted
-- to anyone.** Both sides read *forward from the last id* they saw, so there is
-- no read flag and no delivery column — a column to update would be the thing
-- the missing grant exists to prevent.
--
-- The columns:
--
--   kind            the closed set of kinds, by CHECK (agent_messages_kind_check).
--                   `instruction` is deliberately NOT one of them: a row cannot
--                   be, or claim to be, an order.
--   state           the closed set of states (agent_messages_state_check): the
--                   row's own life, not a Task's. A Task's state
--                   lives in `tasks`; a message never carries one.
--   owner_id        NOT NULL, foreign key to `tasks`. **One owner**: the Task
--                   whose traffic the row is. It is NOT NULL because a message
--                   with no owner belongs to nobody and would be a conversation
--                   rather than a record (the Task is the unit that
--                   finished, so every record of traffic names one). ON DELETE
--                   CASCADE, as 0020's `project_id` is: the traffic of a Task
--                   that the queue no longer holds goes with it.
--   target_owner_id nullable, foreign key to `tasks`: a hand-back's target.
--   reason          nullable: a hand-back's reason. A hand-back's reason and
--                   its target are **columns**, not prose, so they can be read
--                   without parsing a sentence.
--   body            the text, bounded by `agent_messages_body_check` in bytes
--                   (`octet_length(body) <= 65536`), the same number as
--                   `agentctl/agent_messages.py`'s `MAX_BODY_BYTES`.
--   source_kind     what produced the row, with source_sha. Together they are the
--                   unique key below.
--   source_sha      the content hash of the source. **Dedupe is on the source and
--                   not on the transport:** `(source_kind, source_sha)` is
--                   UNIQUE, so a retry carrying a new transport id but the same
--                   source content creates no second message. That is a
--                   property of the table, so the store's insert uses
--                   `ON CONFLICT ... DO NOTHING` rather than a read-then-write.
--   transport_id    nullable: the id the sender's transport gave the *attempt*.
--                   It is recorded, and it is never the dedupe key.
--   claim_kind      nullable — filled and validated later. Nullable here on
--                   purpose: **a row written with no claim_kind reads as
--                   unclassified rather than as a fact**, so the default must be
--                   NULL and never a value.
--   source_ref      nullable — filled later: the reference the claim is about.
--   created_at      when the row was written.
--
-- Grants (the read is the lock, and the absence is the write):
--
--   the **builder's** role gets SELECT and INSERT, and USAGE on the id
--   sequence. The builder is the sending role because the only thing that
--   produces this traffic is a Task's attempt, and the builder is the one role
--   that already writes on a Task's behalf — `attempts`, `frozen_files`,
--   `events` and (0032) `effects`. A Worker has **no database role at all**:
--   a Worker is sealed, with no network and no credentials, so the
--   process that knows what a Worker reported is the builder that ran it. The
--   row's write therefore happens under the builder's own role, with plain DML.
--
--   the **panel's** role gets SELECT and nothing else: it displays the row, as
--   it already displays the queue, and it may not write, update or delete one.
--
--   **No other role holds anything.** The Planner's, the client's and the
--   human's roles are granted nothing at all: reading a message is not a
--   capability to create one, and 0020's exchange (`board_messages`) remains the
--   only place the client and the Planner speak. `PUBLIC` holds nothing: the
--   table is new, and a new table's default privileges are the owner's.
--
-- This migration creates no SECURITY DEFINER function and declares no function
-- at all: the store writes this table with plain DML under the builder's own
-- role, and a row that would need a right that role does not hold is a function
-- with a name and its own grant, not a wider GRANT.

CREATE TABLE agent_messages (
    id bigserial PRIMARY KEY,
    kind text NOT NULL
        CONSTRAINT agent_messages_kind_check CHECK (kind IN (
            'report', 'note', 'hand_back', 'attention_request', 'answer')),
    state text NOT NULL DEFAULT 'recorded'
        CONSTRAINT agent_messages_state_check CHECK (state IN (
            'recorded', 'acknowledged', 'superseded')),
    owner_id bigint NOT NULL REFERENCES tasks ON DELETE CASCADE,
    target_owner_id bigint REFERENCES tasks ON DELETE CASCADE,
    reason text,
    body text NOT NULL
        CONSTRAINT agent_messages_body_check CHECK (octet_length(body) <= 65536),
    source_kind text NOT NULL
        CONSTRAINT agent_messages_source_kind_check CHECK (
            length(source_kind) > 0 AND length(source_kind) <= 64),
    source_sha text NOT NULL
        CONSTRAINT agent_messages_source_sha_check CHECK (
            length(source_sha) > 0 AND length(source_sha) <= 128),
    transport_id text,
    claim_kind text,
    source_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT agent_messages_hand_back_check CHECK (
        kind <> 'hand_back' OR (reason IS NOT NULL AND target_owner_id IS NOT NULL))
);

-- Dedupe on the source: one row per (source_kind, source_sha). The store's
-- second append of the same source returns this row's id; a different sha is a
-- different row. The key is the database's, so a caller that reads before it
-- writes cannot create a second message.
CREATE UNIQUE INDEX agent_messages_source
    ON agent_messages (source_kind, source_sha);

-- Reading is forward from the last id, so that is the only read this table needs.
CREATE INDEX agent_messages_owner_id ON agent_messages (owner_id, id);

GRANT SELECT, INSERT ON agent_messages TO tomsquad_builder;
GRANT SELECT ON agent_messages TO tomsquad_panel;
GRANT USAGE ON SEQUENCE agent_messages_id_seq TO tomsquad_builder;
