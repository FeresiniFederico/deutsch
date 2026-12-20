-- Migration 0021_registration_guard
-- Admin /registeroff + /registeron guard: one DB-persistent
-- setting shared by both bot instances. Missing row = open.
-- Existing users are never affected. Idempotent; apply as
-- ADMIN. Deploying ahead is safe: guard reads as open and
-- setting it fails visibly until this migration is applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'APP_SETTINGS';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE app_settings (
      setting_key   VARCHAR2(64) NOT NULL,
      setting_value VARCHAR2(256),
      updated_at    TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_app_settings PRIMARY KEY (setting_key)
    )'; END IF;
END;
/
GRANT SELECT, INSERT, UPDATE, DELETE ON app_settings TO deutsch_app;
MERGE INTO schema_migrations m USING (SELECT '0021_registration_guard' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0021_registration_guard',
      'app_settings table for admin registration guard shared across instances.');
COMMIT;
