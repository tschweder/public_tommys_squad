-- 0057_planner_cache_tokens.sql — what the prompt cache served of a Planner step.
--
-- A Planner request is priced like a Worker's: the part of its prompt read
-- from the provider's cache costs a fraction of the input price, the part
-- written to it costs more (config/prices.yaml). ``planner_events`` recorded
-- the two totals of a step and nothing about the cache, so the Planner's cost
-- had no answer — in the bmd comparison of 2026-12-09 only an upper bound
-- (8.11 $ for 1.36 million input tokens, every one priced as uncached), and
-- no view booked it.
--
-- Both columns are part of ``tokens_in``, as ``attempts.model_usage`` counts
-- them. NULL means the step was recorded before this migration: it is priced
-- as uncached and its total is marked as an upper bound (agentctl/cost.py).

ALTER TABLE planner_events ADD COLUMN tokens_cache_read int;
ALTER TABLE planner_events ADD COLUMN tokens_cache_write int;
