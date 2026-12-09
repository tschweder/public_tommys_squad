-- 0056_probe_capabilities.sql — what an endpoint probe learned about a model.
--
-- A probe used to answer one question: did the endpoint answer a tool request.
-- It now records what the model can do beside the verdict — whether it called
-- the dummy tool in the format the loop reads, how long the request took, the
-- context window the settings declare and the one the server says it serves,
-- and whether the profile's own floor fits it (``agentctl/probe.py``). The
-- builder writes it with the verdict; the panel reads it with the verdict. An
-- older row learned nothing, which is the empty object.

ALTER TABLE endpoint_probes ADD COLUMN capabilities jsonb NOT NULL DEFAULT '{}';
