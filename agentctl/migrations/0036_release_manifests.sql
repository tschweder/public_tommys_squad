-- 0036_release_manifests.sql — which bytes ran, and when.
--
-- Nothing in the deployment knew which revision it was running. `docker compose up -d`
-- starts whatever images are on disk, and a service that meets a schema it does not
-- expect fails at its first write — it refuses to start, which is honest and
-- arrives too late to be a release. A release manifest is the record that answers the
-- question: the git revision, every service's image digest, the schema version the code
-- expects and one hash of the configuration it was built against.
--
-- **Append-only, and written by the release.** A row is evidence: "which bytes ran on
-- the 4th" must stay answerable, so nothing updates it and nothing deletes it. The
-- owner inserts — the release runs as the operator's own command (one compose
-- project, no CI) — and the panel reads it to show what is deployed. No model writes
-- here, and no model reaches this table at all (a capability that does not exist
-- is the most reliable lock).
--
-- **`images` is one JSON object, `{service: "sha256:…"}`.** The services are the compose
-- file's own, read by `agentctl.release.services()` rather than copied into a column
-- or a second list: a service added to the stack is covered by the next release
-- without an edit here.
--
-- **No lifecycle state and no Task is touched.** A manifest describes the deployment,
-- never a Task; the queue's states live elsewhere and nothing in this file knows about one.
--
-- Numbering: 0035 is the highest applied migration, so this adds 0036.
-- ``agentctl/db.py``'s ``EXPECTED_SCHEMA_VERSION`` rises from 35 to 36 with it.

CREATE TABLE release_manifests (
    id              bigserial PRIMARY KEY,
    revision        text NOT NULL,
    schema_version  integer NOT NULL,
    config_sha256   text NOT NULL,
    images          jsonb NOT NULL,
    created_by      text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),

    -- A revision is a commit hash: the manifest names bytes, not a branch.
    CONSTRAINT release_manifests_revision_check
        CHECK (revision ~ '^[0-9a-f]{40}$'),
    -- A configuration hash is a sha256, and the same shape everywhere it is written.
    CONSTRAINT release_manifests_config_sha256_check
        CHECK (config_sha256 ~ '^[0-9a-f]{64}$'),
    -- A manifest with no image names no bytes, which is the fact it exists to fix.
    CONSTRAINT release_manifests_images_check
        CHECK (jsonb_typeof(images) = 'object' AND images <> '{}'::jsonb),
    CONSTRAINT release_manifests_schema_version_check
        CHECK (schema_version > 0)
);

-- The release view reads the newest first; the index is the whole of that read.
CREATE INDEX release_manifests_created_at ON release_manifests (created_at DESC);

-- The panel shows what is deployed; the release itself runs as the owner.
GRANT SELECT ON release_manifests TO tomsquad_panel;
GRANT USAGE ON SEQUENCE release_manifests_id_seq TO tomsquad_panel;
