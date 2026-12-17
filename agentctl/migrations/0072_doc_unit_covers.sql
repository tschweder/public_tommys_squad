-- 0072_doc_unit_covers.sql — which source paths each documentation unit covers.
--
-- The Planner's filing tools answer with a hint when a code Task creates a path
-- that no Documentation Unit covers and names no new unit for it. The hint is
-- computed with no model from what the builder holds, and the queue's record of
-- a project's units (`doc_units`) held each unit's path, status, stamp and text
-- but not the globs its front matter says it covers.
--
-- `covers` is those globs, written by the same pass that writes the rest of the
-- row (`agentctl.outline_refresh.record_docs`), from the unit's own front
-- matter on the default branch. NULL is "not recorded yet": a row written
-- before this migration until the next pass reads it again, and the hint is
-- then absent rather than wrong. The privileges are 0006_docs.sql's and are
-- table-level, so they already cover the column: the builder writes it, the
-- panel and the Planner read it.

ALTER TABLE doc_units ADD COLUMN covers text[];
