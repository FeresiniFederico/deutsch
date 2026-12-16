-- Migration 0013_flashcard_sessions (2026-12-16)
-- Button-driven flashcards: structured card sets (JSON from
-- Gemini) stored per session; inline buttons carry only
-- fc:<session>:<index>:<revealed>:<action>, so show/hide and
-- navigation edit one message in place (spoilers revealed all
-- at once and could not be re-hidden). Sessions older than
-- 7 days are pruned on insert by the bot.
-- Numbered 0013 because 0012 is the audio file_id cache
-- (PR #29, independent). Idempotent; apply as ADMIN.
-- Deploying first is safe: the bot logs the missing table and
-- keeps sessions in process memory until applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'FLASHCARD_SESSIONS';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE flashcard_sessions (
      session_id VARCHAR2(32) NOT NULL,
      chat_id    NUMBER(19) NOT NULL,
      cards_json CLOB NOT NULL,
      created_at TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      updated_at TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_flashcard_sessions PRIMARY KEY (session_id),
      CONSTRAINT fk_flashcard_sessions_user FOREIGN KEY (chat_id)
        REFERENCES users (chat_id)
    )';
  END IF;
  SELECT COUNT(*) INTO n FROM user_indexes
   WHERE index_name = 'IX_FLASHCARD_SESSIONS_CHAT';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE INDEX ix_flashcard_sessions_chat
      ON flashcard_sessions (chat_id, created_at)';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON flashcard_sessions TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0013_flashcard_sessions' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0013_flashcard_sessions',
      'flashcard_sessions: structured JSON card sets for button-driven flashcards (show/hide one card at a time).');

COMMIT;
