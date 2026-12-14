-- 0061_planner_read_pieces.sql — a read names the piece it asks for.
--
-- In the bmd comparison of 2026-12-13 the Planner could not read the contract
-- (docs/FORMAT.md, 21,408 bytes): the builder refused the whole file as over
-- the 16 KiB cap, and reading on by `offset` only ever sliced a text the
-- builder had already answered. So the request now names its piece and the
-- builder answers that piece, still at most 16 KiB of text, with the whole
-- file's size beside it (agentctl/planner_requests.py).
--
-- 1. `offset_chars` is the request's: where in the file's screened text the
--    piece begins, in characters. The Planner inserts it with the row, so it is
--    part of the immutable request; 0 is the start, as every read before this
--    migration was.
-- 2. `total_chars` and `total_bytes` are the answer's: how long the whole
--    screened text is, so the Planner knows a piece is a piece and where the
--    file ends. The builder writes them with the rest of its answer and nothing
--    else of the request.

ALTER TABLE planner_reads
    ADD COLUMN offset_chars integer NOT NULL DEFAULT 0 CHECK (offset_chars >= 0),
    ADD COLUMN total_chars integer,
    ADD COLUMN total_bytes integer;

-- The builder's answer grows by the two size columns, and by nothing else.
GRANT UPDATE (total_chars, total_bytes) ON planner_reads TO tomsquad_builder;
