-- 0019_doc_unit_text.sql — what a documentation unit itself says.
--
-- The Docs tab lists a unit's path, its status and the stamp the Scheduler last
-- wrote, and cannot show the unit itself: the panel holds no checkout of a
-- Target Project, and PostgreSQL is its only channel.
-- This migration puts the unit's own text in the row the panel already reads —
-- its title, its body, the targets its inline links name, the commit they were
-- read from, and whether the body was cut at the recording limit
-- (`pdocs.BODY_LIMIT`, 64 KiB).
--
-- The Scheduler writes these columns from the `Unit` its own pass already
-- parsed, so no tree is read twice, no model is involved and no token is spent.
-- `search` is a STORED generated `tsvector` over the title and the body, with
-- the `simple` configuration so the text is matched as it is written and no
-- stemming is invented; the panel's search matches against it, which is why the
-- panel needs no index of its own. Nothing here decides anything: no stamp, no
-- status and no front matter moves, and no row is created by this migration.
--
-- The privileges are 0006_docs.sql's — the builder writes the row, the panel and
-- the Planner read it — and they are table-level, so they already cover these
-- columns. A row that predates this migration holds no text (empty `title` and
-- `body`, `truncated` false, `read_commit` and `read_at` NULL), which the panel
-- reads as *unrecorded*: the next Task that reads the unit fills it in.

ALTER TABLE doc_units ADD COLUMN title text NOT NULL DEFAULT '';
ALTER TABLE doc_units ADD COLUMN body text NOT NULL DEFAULT '';
ALTER TABLE doc_units ADD COLUMN links jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE doc_units ADD COLUMN truncated boolean NOT NULL DEFAULT false;
ALTER TABLE doc_units ADD COLUMN read_commit text;
ALTER TABLE doc_units ADD COLUMN read_at timestamptz;

-- `to_tsvector(regconfig, text)` is IMMUTABLE, which is what lets the search
-- column be generated rather than maintained by every writer, and the index is
-- the one the search's `@@` query uses.
ALTER TABLE doc_units ADD COLUMN search tsvector
    GENERATED ALWAYS AS (to_tsvector('simple',
        coalesce(title, '') || ' ' || coalesce(body, ''))) STORED;

CREATE INDEX doc_units_search_idx ON doc_units USING gin (search);
