-- 0031_attempt_instructions.sql — an Attempt pins the instructions
-- it ran under.
--
-- A Worker attempt is reproducible only if the instructions that produced it
-- can be named. The row already records its verdict, its counts, its model id
-- and the skill versions its briefing carried; the
-- three columns below add the rest, each the sha256 of the exact bytes the
-- attempt ran under, computed where those bytes were read and never
-- reconstructed from a path later. They are data on the existing Attempt seam:
-- they change no verdict, no claim, no retry and no gate.
--
-- What each hash covers:
--
--   prompt_sha256         the prompt file's raw bytes — the system prompt the
--                         loop sent, as prompts/<name>.md stores them (no
--                         newline translation, no YAML round trip).
--   profile_sha256        the Agent Profile's canonical bytes: the validated
--                         six fields with the profile's own name removed and
--                         allowed_tools sorted, as replay's own normaliser
--                         writes them for a candidate and
--                         hashed as compact, key-sorted UTF-8 JSON.
--   tool_contract_sha256  the tool contract the loop offered: the subset of
--                         tools.TOOLS the profile allows, in the table's own
--                         order, hashed as compact, key-sorted UTF-8 JSON — the
--                         same definitions the model request carried.
--
-- The fourth hash is the approved skill hashes, and it keeps its one home:
-- ``attempts.skills`` already records each skill's name and version,
-- and a version's body is covered by the sha256 recorded at its
-- approval. A fourth column here would be a second copy of the same fact, so
-- this migration adds none: the pin points at ``attempts.skills``.
--
-- Every column is nullable, and stays nullable: a row written before this
-- migration ran has no such facts to record, and NULL says exactly that. No
-- default is supplied, because a hash of nothing is not a hash.

ALTER TABLE attempts
    ADD COLUMN prompt_sha256        text,
    ADD COLUMN profile_sha256       text,
    ADD COLUMN tool_contract_sha256 text;
