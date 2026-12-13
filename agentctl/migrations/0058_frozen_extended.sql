-- 0058_frozen_extended.sql — a frozen test file may be extended once, by a cross-check.
--
-- ``frozen_files`` held one hash per path of an execution: the test files a
-- passing test gate recorded, immutable for the rest of the Task. A cross-check
-- (agentctl/carry.py) appends tests to those files after the implementation is
-- green — the bytes that were frozen stay a prefix of the file, which its gate
-- checks — and the file as it then stands is what the following implementation
-- round, the merge guard and ``verify`` must hold.
--
-- So a path may have a second, later record, written by the cross-check's own
-- attempt. The key gains the attempt, the table stays insert-only (the trigger
-- of 0002 is untouched), and every reader takes a path's newest record
-- (``queue.frozen``). An execution without a cross-check has one record per
-- path, exactly as before.

ALTER TABLE frozen_files DROP CONSTRAINT frozen_files_pkey;
ALTER TABLE frozen_files ADD PRIMARY KEY (task_id, epoch, path, attempt_id);
