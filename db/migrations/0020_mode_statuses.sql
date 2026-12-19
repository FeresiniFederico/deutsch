-- Migration 0020_mode_statuses
-- Mode statuses traduzione/lezioni (PR #63) are stored in
-- users.status, but ck_user_status still only allowed
-- ('idle','conversation') from the original schema. Every
-- set_user_status('TRADUZIONE'/'LEZIONI') therefore failed
-- with ORA-02290, the failure was logged and swallowed, and
-- the user stayed idle: a typed translation answer got the
-- idle "Facciamo un po' di pratica?" reply instead of a
-- correction. Widen the constraint to all mode statuses.
-- Idempotent; apply as ADMIN. Code deployed ahead of this
-- migration keeps failing those writes (visibly in logs)
-- until it is applied.

DECLARE
  n NUMBER;
BEGIN
  SELECT COUNT(*) INTO n FROM user_constraints
   WHERE table_name = 'USERS'
     AND constraint_name = 'CK_USER_STATUS';
  IF n > 0 THEN
    EXECUTE IMMEDIATE
      'ALTER TABLE users DROP CONSTRAINT ck_user_status';
  END IF;
  EXECUTE IMMEDIATE
    'ALTER TABLE users ADD CONSTRAINT ck_user_status
       CHECK (status IN (''idle'', ''conversation'',
                         ''traduzione'', ''lezioni''))';
END;
/

MERGE INTO schema_migrations m
  USING (SELECT '0020_mode_statuses' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0020_mode_statuses',
      'ck_user_status widened to idle/conversation/traduzione/lezioni so mode status writes stop failing ORA-02290.');
COMMIT;
