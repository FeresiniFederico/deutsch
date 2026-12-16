-- Migration 0014_sent_daily (2026-12-16)
-- Daily-send claim table for the multi-instance sweeper:
-- every instance sweeps every 30 minutes and atomically
-- claims eligible rows (status null or stale 'processing'
-- lease >15 min, last_sent_at null or >23h old,
-- failed_count < 30), so two instances behind the load
-- balancer never send the same user twice. Success is judged
-- on the exercise only (word of the day is best-effort);
-- last_sent_at is anchored to the scheduled morning time of
-- the send day, not the actual success time, so late retries
-- do not push tomorrow's send. Telegram 403 parks the row
-- (failed_count = 30) for manual check:
--   SELECT * FROM sent_daily WHERE failed_count >= 30;
-- Idempotent; apply as ADMIN before/with deploy. Backfills
-- one row per existing user; registration inserts new rows.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'SENT_DAILY';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE sent_daily (
      chat_id      NUMBER(19) NOT NULL,
      last_sent_at TIMESTAMP,
      status       VARCHAR2(16),
      claimed_at   TIMESTAMP,
      claimed_by   VARCHAR2(64),
      failed_count NUMBER DEFAULT 0 NOT NULL,
      CONSTRAINT pk_sent_daily PRIMARY KEY (chat_id),
      CONSTRAINT fk_sent_daily_user FOREIGN KEY (chat_id)
        REFERENCES users (chat_id),
      CONSTRAINT ck_sent_daily_status
        CHECK (status IS NULL OR status = ''processing''),
      CONSTRAINT ck_sent_daily_failed
        CHECK (failed_count >= 0)
    )';
  END IF;
END;
/

INSERT INTO sent_daily (chat_id)
SELECT u.chat_id FROM users u
WHERE NOT EXISTS (SELECT 1 FROM sent_daily sd
                  WHERE sd.chat_id = u.chat_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON sent_daily TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0014_sent_daily' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0014_sent_daily',
      'sent_daily: per-user daily-send claim rows for the 30-minute multi-instance sweeper (anchored last_sent_at, failed_count park at 30).');

COMMIT;
