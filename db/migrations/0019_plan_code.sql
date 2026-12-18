-- Migration 0019_plan_code
-- Website payments (Telegram Login + Stripe Checkout): which
-- paid plan a user is on. users.tier stays free/paying/blocked
-- for the access check; plan_code distinguishes the CHF 7.99
-- ("low") and CHF 14.99 ("high") plans, mirrored on users for
-- fast gating and kept on subscriptions as the record.
-- Idempotent; apply as ADMIN before enabling Stripe config.
-- Until then the webhook fails visibly (500) and Stripe
-- retries delivery, so no payment is lost by deploying code
-- ahead of this migration.

DECLARE
  PROCEDURE add_col(p_table VARCHAR2, p_col VARCHAR2, p_ddl VARCHAR2) IS
    n NUMBER;
  BEGIN
    SELECT COUNT(*) INTO n FROM user_tab_columns
     WHERE table_name = p_table AND column_name = p_col;
    IF n = 0 THEN EXECUTE IMMEDIATE p_ddl; END IF;
  END;
BEGIN
  add_col('USERS', 'PLAN_CODE',
    'ALTER TABLE users ADD plan_code VARCHAR2(10) DEFAULT ''free''
       NOT NULL CONSTRAINT ck_users_plan
       CHECK (plan_code IN (''free'', ''low'', ''high''))');
  add_col('SUBSCRIPTIONS', 'PLAN_CODE',
    'ALTER TABLE subscriptions ADD plan_code VARCHAR2(10)
       CONSTRAINT ck_sub_plan
       CHECK (plan_code IN (''low'', ''high''))');
END;
/

MERGE INTO schema_migrations m
  USING (SELECT '0019_plan_code' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0019_plan_code',
      'users.plan_code + subscriptions.plan_code (free/low/high) for website Stripe plans CHF 7.99/14.99.');
COMMIT;
