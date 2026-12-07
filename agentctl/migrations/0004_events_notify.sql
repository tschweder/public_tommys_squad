-- 0004_events_notify.sql — the events channel.
--
-- The run history is the ``events`` table and the panel's live view
-- is that same history, delivered by PostgreSQL notifications.
-- This file is the database's half of it: an AFTER INSERT trigger
-- that notifies ``tomsquad_events`` with the new row's id, so the panel is told
-- by the database rather than polling a file.
--
-- The notification is delivered on the inserting transaction's commit and
-- carries only the id: the panel's listener reads the row itself, so the stream
-- keeps exactly one vocabulary — the event row — and a notification is a
-- doorbell, never a payload to trust.
--
-- No grant is added: ``LISTEN`` and ``pg_notify`` need no table privilege, and
-- the panel's role already reads ``events``.

CREATE FUNCTION tomsquad_events_notify() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('tomsquad_events', NEW.id::text);
    RETURN NULL;
END;
$$;

CREATE TRIGGER tomsquad_events_notify_trigger
    AFTER INSERT ON events
    FOR EACH ROW EXECUTE FUNCTION tomsquad_events_notify();
