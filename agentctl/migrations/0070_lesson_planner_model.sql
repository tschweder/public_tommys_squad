-- 0070_lesson_planner_model.sql — the lesson detector may read which model
-- answered the Planner.
--
-- Planned against built is data to learn from: a Task whose Model Worker added
-- to the Architecture Model what the Task did not state, or did not add what it
-- stated, is a Lesson, recorded with the Task, the model that answered the
-- Planner session that filed it and the model of the Model Worker. The
-- detector runs under the builder's role (`scripts/run_public_source.py
-- lessons`), which reads `tasks` and `attempts` but no part of the Planner's
-- session store.
--
-- The grant is by column and for reading only: the event's id, its session,
-- the model that answered and when. The conversation itself — `payload` — stays
-- out of the builder's reach, and no role gains any way to write a row.

GRANT SELECT (id, session, model_id, created_at) ON planner_events TO tomsquad_builder;
