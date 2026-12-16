-- Migration 0012_audio_file_id_cache (2026-12-16)
-- Audio file_id cache: the exercise audio is generated only on
-- the first "audio" request (Gemini translation + gTTS upload,
-- in-memory buffer, nothing on disk); Telegram keeps the file
-- and we store only its file_id, the SHA-256 hash of the
-- exercise it belongs to, and the caption, on the users row.
-- Repeat "audio" requests for the same exercise resend by
-- file_id (no Gemini, no TTS). A new exercise clears the
-- columns (hash mismatch would miss anyway); a failed resend
-- regenerates and overwrites. Idempotent; apply as ADMIN.
-- Deploying first is safe: missing columns degrade to an
-- in-process cache until applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tab_columns
   WHERE table_name = 'USERS'
     AND column_name = 'AUDIO_FILE_ID';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    ALTER TABLE users ADD (
      audio_file_id       VARCHAR2(512),
      audio_exercise_hash VARCHAR2(64),
      audio_caption       VARCHAR2(1024)
    )';
  END IF;
END;
/

MERGE INTO schema_migrations m USING (SELECT '0012_audio_file_id_cache' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0012_audio_file_id_cache',
      'users.audio_file_id/audio_exercise_hash/audio_caption: Telegram file_id cache for current exercise audio, generated on first request only.');

COMMIT;
