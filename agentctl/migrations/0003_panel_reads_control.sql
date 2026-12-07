-- 0003_panel_reads_control.sql — the panel reads the control row.
--
-- The control plane's contract is
-- that GET /api/builder answers each project's *desired* state with the row
-- the panel itself wrote. 0002 granted the panel's role INSERT and UPDATE on
-- builder_control and no SELECT — a write-only channel that cannot report
-- what the human last asked for. The grant, not the schema, is what changes
-- here: the panel may read the row, and still may not read or write anything
-- else it was not already allowed to.

GRANT SELECT ON builder_control TO tomsquad_panel;
