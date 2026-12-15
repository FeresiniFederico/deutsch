-- Migration 0010_next_exercise (2026-12-15)
-- Always-ready next exercise: one row per user holding the
-- next daily exercise, generated asynchronously after the
-- user replies to the current one (or after an exercise is
-- consumed), so the next request (07:00 morning send or
-- manual "ancora") is served instantly from the DB. This
-- replaces the 04:00 pre-generation job; daily_pregenerated
-- rows are still read once as a transition fallback.
-- Idempotent: table created only if missing, grants and the
-- schema_migrations row merged. Apply as ADMIN; deploying
-- first is safe -- the bot logs the missing table and falls
-- back to generating on demand until this is applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'NEXT_EXERCISE';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE next_exercise (
      chat_id         NUMBER(19) NOT NULL,
      exercise_text   CLOB,
      pending_context CLOB,
      status          VARCHAR2(16) DEFAULT ''ready'' NOT NULL,
      error_message   VARCHAR2(2000),
      generated_at    TIMESTAMP,
      updated_at      TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_next_exercise PRIMARY KEY (chat_id),
      CONSTRAINT fk_next_exercise_user FOREIGN KEY (chat_id)
        REFERENCES users (chat_id),
      CONSTRAINT ck_next_exercise_status
        CHECK (status IN (''ready'', ''failed''))
    )';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON next_exercise TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0010_next_exercise' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0010_next_exercise',
      'next_exercise: one always-ready next daily exercise per user, generated async after reply/consumption; replaces 04:00 pre-generation.');

COMMIT;
