-- Migration 0015_processed_updates (2026-12-16)
-- Webhook dedupe across instances (blocker 2, Option A):
-- Telegram retries deliveries that do not answer 200 quickly,
-- and with two bot instances behind the load balancer a retry
-- can land on the other instance, whose in-memory guard has
-- never seen the update_id. Before processing, the bot inserts
-- the update_id here; the primary key makes the insert atomic
-- -- a duplicate (ORA-00001) means another delivery already
-- claimed it, so the endpoint answers 200 and skips dispatch.
-- No queue and no polling: processing stays in the webhook
-- request as today. Rows older than 7 days are deleted by a
-- daily cleanup job (Telegram retries for hours, not days).
-- If the DB is unreachable the bot falls back to the in-memory
-- guard and logs critically. Idempotent; apply as ADMIN
-- before/with deploy.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'PROCESSED_UPDATES';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE processed_updates (
      update_id   NUMBER(19) NOT NULL,
      received_at TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_processed_updates PRIMARY KEY (update_id)
    )';
  END IF;
END;
/

DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_indexes
   WHERE index_name = 'IX_PROCESSED_UPDATES_RECEIVED';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE INDEX ix_processed_updates_received
      ON processed_updates (received_at)';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON processed_updates TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0015_processed_updates' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0015_processed_updates',
      'processed_updates: atomic webhook update_id dedupe across instances (PK insert before processing, 7-day cleanup).');

COMMIT;
