-- 0014_planner_restarts.sql — Restart Planner.
--
-- A saved Planner endpoint is a ``--patch`` layer the pinned DSH reads once, at
-- boot: the change takes effect when DSH restarts, and the human
-- asks for that restart from the panel. The panel
-- never holds the Docker socket, so the order travels exactly as
-- 0013's probe does: the panel inserts a row, a trigger notifies
-- ``tomsquad_planner_restart``, and the builder's own thread — the one process
-- that holds the socket, for Sandboxes — restarts the ``dsh``
-- service of its own Compose project and writes the outcome back.
--
-- One row is one human's confirmed request. The state machine is the four words
-- the panel's wait and the builder's thread understand: ``pending`` until the
-- builder claims it, ``running`` while the docker verb is in flight, then
-- ``done`` or ``failed`` with the ``detail`` the builder recorded. The partial
-- unique index is the lock: at most ONE row may be pending-or-running, so two
-- restarts can never be in flight at once — the panel answers 409 on the
-- second, and the database refuses it even if two panels race.
--
-- The grants are the lock, exactly as on ``endpoint_probes``: the panel may
-- insert a request and read it, and may never write an outcome; the builder may
-- read a row and write the outcome, and may never ask for a restart. Neither
-- role may delete a row: who asked for what stays in the queue.

CREATE TABLE planner_restarts (
    id bigserial PRIMARY KEY,
    requested_by text NOT NULL,
    requested_at timestamptz DEFAULT now(),
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending','running','done','failed')),
    detail text,
    finished_at timestamptz
);

-- ONE pending-or-running row. The indexed expression is the same value for
-- every active row, so a second active row collides on the index whatever its
-- state; the predicate keeps answered rows out of it, so the next request is
-- free to be filed.
CREATE UNIQUE INDEX planner_restarts_one_active
    ON planner_restarts ((state IN ('pending','running')))
    WHERE state IN ('pending','running');

GRANT SELECT, INSERT ON planner_restarts TO tomsquad_panel;
GRANT USAGE ON SEQUENCE planner_restarts_id_seq TO tomsquad_panel;
GRANT SELECT, UPDATE ON planner_restarts TO tomsquad_builder;

-- The doorbell, exactly as the probe channel has one: the notification carries
-- only the row's id, and the builder reads the row itself.
CREATE FUNCTION tomsquad_planner_restart_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('tomsquad_planner_restart', NEW.id::text);
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_planner_restart_notify_trigger
    AFTER INSERT ON planner_restarts
    FOR EACH ROW EXECUTE FUNCTION tomsquad_planner_restart_notify();
