-- Migration 0011_word_pool_next_text (2026-12-16)
-- Performance/UX batch:
-- 1. word_of_day_pool: 20 shared, level-independent words
--    generated once at midnight; users.word_of_day_index
--    (1..20, wrapping) walks the pool per user, so the word
--    of the day / "word" command serve pre-generated entries
--    instead of two Gemini calls per user per word.
-- 2. next_text: one always-ready "text" reading per user,
--    generated async after consumption (like next_exercise).
-- Idempotent: tables/column created only if missing, grants
-- and the schema_migrations row merged. Apply as ADMIN;
-- deploying first is safe -- the bot logs the missing objects
-- and falls back to on-demand generation until applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'WORD_OF_DAY_POOL';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE word_of_day_pool (
      pool_date    DATE NOT NULL,
      idx          NUMBER(2) NOT NULL,
      word         VARCHAR2(200) NOT NULL,
      message      CLOB NOT NULL,
      generated_at TIMESTAMP,
      CONSTRAINT pk_word_of_day_pool PRIMARY KEY (pool_date, idx),
      CONSTRAINT ck_word_pool_idx CHECK (idx BETWEEN 1 AND 20)
    )';
  END IF;
  SELECT COUNT(*) INTO n FROM user_tab_columns
   WHERE table_name = 'USERS'
     AND column_name = 'WORD_OF_DAY_INDEX';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    ALTER TABLE users ADD (
      word_of_day_index NUMBER(2) DEFAULT 0 NOT NULL
    )';
  END IF;
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'NEXT_TEXT';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE next_text (
      chat_id       NUMBER(19) NOT NULL,
      text_content  CLOB,
      status        VARCHAR2(16) DEFAULT ''ready'' NOT NULL,
      error_message VARCHAR2(2000),
      generated_at  TIMESTAMP,
      updated_at    TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_next_text PRIMARY KEY (chat_id),
      CONSTRAINT fk_next_text_user FOREIGN KEY (chat_id)
        REFERENCES users (chat_id),
      CONSTRAINT ck_next_text_status
        CHECK (status IN (''ready'', ''failed''))
    )';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON word_of_day_pool TO deutsch_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON next_text TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0011_word_pool_next_text' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0011_word_pool_next_text',
      'word_of_day_pool (20 shared midnight words) + users.word_of_day_index 1..20 + next_text always-ready reading.');

COMMIT;
