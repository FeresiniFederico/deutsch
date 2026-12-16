-- Migration 0016_word_pool_claims (2026-12-16)
-- Midnight word-pool claim across instances: with two bot
-- instances behind the load balancer, both run the midnight
-- (and startup catch-up) word-pool job, and save_word_pool's
-- DELETE + 20 INSERTs could interleave into a partial pool.
-- Before generating, an instance inserts today's claim row
-- here; the primary key makes the insert atomic -- a
-- duplicate (ORA-00001) means another instance owns today's
-- generation, so this one skips. A claim older than
-- 10 minutes (owner crashed before storing the pool) can be
-- taken over with a conditional UPDATE pinned to the old
-- claimed_at. One row per day, kept as a generation log.
-- Idempotent; apply as ADMIN before/with deploy. Deploying
-- ahead is safe: the bot logs the missing table (ORA-00942)
-- and generates without a claim, as before.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'WORD_POOL_CLAIMS';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE word_pool_claims (
      pool_date  DATE NOT NULL,
      claimed_at TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      claimed_by VARCHAR2(64),
      CONSTRAINT pk_word_pool_claims PRIMARY KEY (pool_date)
    )';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON word_pool_claims TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0016_word_pool_claims' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0016_word_pool_claims',
      'word_pool_claims: atomic midnight word-pool generation claim across instances (PK insert, 10-minute lease takeover).');

COMMIT;
