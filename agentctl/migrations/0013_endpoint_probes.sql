-- 0013_endpoint_probes.sql — the builder probes an endpoint before
-- the panel saves it.
--
-- Only the builder holds a provider key, and the panel reaches the builder only
-- through PostgreSQL, so the probe is a row: the panel inserts it (with the
-- settings it is about to save), a trigger notifies ``tomsquad_probe``, and the
-- builder's probe thread sends one tool request through those settings with its
-- own key and writes the verdict back.
--
-- The row holds the *settings*, never a key: Endpoint Settings name the
-- variable that holds a key and nothing else, and the
-- builder never writes a value into ``detail``.
--
-- The state machine is the three words the panel's wait understands: a row is
-- ``pending`` until the builder answers ``passed`` or ``failed``, and a row no
-- builder ever claimed is failed with ``expired`` rather than waited on for
-- ever. The claim is the builder's own ``FOR UPDATE SKIP LOCKED``, so two probe
-- threads never send the same request twice.
--
-- The grants are the lock: the panel may insert a row and read it, and may
-- never write a verdict; the builder may read a row and write the verdict, and
-- may never ask for a probe.
--
-- ``builder_status`` gains ``key_names``: the names — never the values — of the
-- ``*_API_KEY`` variables the builder holds, so the panel can offer them in the
-- Settings tab without ever seeing a key.

CREATE TABLE endpoint_probes (
    id bigserial PRIMARY KEY,
    profile text NOT NULL,
    settings jsonb NOT NULL,
    requested_by text NOT NULL,
    requested_at timestamptz DEFAULT now(),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','passed','failed')),
    detail text,
    models jsonb,
    finished_at timestamptz
);

GRANT SELECT, INSERT ON endpoint_probes TO tomsquad_panel;
GRANT USAGE ON SEQUENCE endpoint_probes_id_seq TO tomsquad_panel;
GRANT SELECT, UPDATE ON endpoint_probes TO tomsquad_builder;

-- The doorbell, exactly as the events and control channels have one: the
-- notification carries only the row's id, and the builder reads the row itself.
CREATE FUNCTION tomsquad_probe_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('tomsquad_probe', NEW.id::text);
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_probe_notify_trigger
    AFTER INSERT ON endpoint_probes
    FOR EACH ROW EXECUTE FUNCTION tomsquad_probe_notify();

ALTER TABLE builder_status ADD COLUMN key_names jsonb NOT NULL DEFAULT '[]';
