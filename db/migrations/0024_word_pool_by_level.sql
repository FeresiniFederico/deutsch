-- Migration 0024_word_pool_by_level (2026-12-21)
-- The daily word pool is now five sampled words from every
-- available CEFR context level, shuffled. A1/A2/B1/B2 seeded
-- gives 20 entries; once C1/C2 word lists are seeded too the
-- pool grows to 30, so widen the pool index check from
-- 1..20 (migration 0011) to 1..30. Idempotent: the constraint
-- is dropped only if present, then re-added. Apply as ADMIN;
-- deploying code first is safe while C1/C2 are placeholders
-- because the pool still holds 20 entries.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_constraints
   WHERE table_name = 'WORD_OF_DAY_POOL'
     AND constraint_name = 'CK_WORD_POOL_IDX';
  IF n > 0 THEN
    EXECUTE IMMEDIATE
      'ALTER TABLE word_of_day_pool DROP CONSTRAINT ck_word_pool_idx';
  END IF;
  EXECUTE IMMEDIATE
    'ALTER TABLE word_of_day_pool ADD CONSTRAINT ck_word_pool_idx '
    || 'CHECK (idx BETWEEN 1 AND 30)';
END;
/

MERGE INTO schema_migrations m USING (SELECT '0024_word_pool_by_level' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0024_word_pool_by_level',
      'word_of_day_pool index widened to 1..30: five sampled words per available CEFR context level, shuffled.');

COMMIT;
