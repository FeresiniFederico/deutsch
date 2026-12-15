-- Migration 0007_daily_pregenerated (2026-12-15)
-- Daily pre-generation: the word of the day + exercise are
-- generated at 04:00 Europe/Zurich for every eligible user and
-- stored here, one row per (chat_id, run_date); the 07:00
-- morning send delivers the stored content and only generates
-- on the fly for missing/failed rows (services/daily_pregen.py,
-- bot.run_morning_send_all).
--
-- Columns:
--   exercise_text   the exercise to send (NULL on a failed row
--                   recorded before anything could be generated)
--   pending_context Friday summary/context update split off the
--                   Gemini reply; applied to
--                   users.personal_context at send time, not at
--                   generation time
--   word            word of the day (recorded as sent at send
--                   time, so a pre-generated word that is never
--                   sent does not suppress anything)
--   word_message    full word-of-the-day message to send
--   status          ready | sent | failed
--   error_message   last generation/send failure (truncated)
--
-- Idempotent: table/index created only if missing
-- (user_tables / user_indexes), schema_migrations row merged,
-- grant re-runnable. Apply as ADMIN (the schema owning the
-- Deutsch tables) BEFORE deploying the pre-generation code;
-- deploying first is safe too -- the bot logs the missing
-- table per user and falls back to generating at 07:00 -- but
-- pre-generation only starts working once this is applied.
-- The bot connects as deutsch_app, so it needs DML on the new
-- table (existing grants cover only the older tables).
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'DAILY_PREGENERATED';
  IF n = 0 THEN EXECUTE IMMEDIATE q'[
    CREATE TABLE daily_pregenerated (
      chat_id         NUMBER(19) NOT NULL
                      REFERENCES users(chat_id) ON DELETE CASCADE,
      run_date        DATE NOT NULL,
      exercise_text   CLOB,
      pending_context CLOB,
      word            VARCHAR2(200),
      word_message    CLOB,
      status          VARCHAR2(10) DEFAULT 'ready' NOT NULL
                      CONSTRAINT ck_dp_status
                      CHECK (status IN ('ready', 'sent', 'failed')),
      error_message   VARCHAR2(2000),
      generated_at    TIMESTAMP WITH TIME ZONE,
      sent_at         TIMESTAMP WITH TIME ZONE,
      created_at      TIMESTAMP WITH TIME ZONE
                      DEFAULT SYSTIMESTAMP NOT NULL,
      updated_at      TIMESTAMP WITH TIME ZONE
                      DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_daily_pregenerated
        PRIMARY KEY (chat_id, run_date)
    )]';
  END IF;
  SELECT COUNT(*) INTO n FROM user_indexes
   WHERE index_name = 'IDX_DAILY_PREGENERATED_STATUS';
  IF n = 0 THEN EXECUTE IMMEDIATE
    'CREATE INDEX idx_daily_pregenerated_status '
    || 'ON daily_pregenerated (run_date, status)';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON daily_pregenerated TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0007_daily_pregenerated' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0007_daily_pregenerated',
      'daily_pregenerated table: per-user/day pre-generated word+exercise (04:00) for the 07:00 send, Friday pending_context, ready/sent/failed status; DML grant to deutsch_app.');

COMMIT;
