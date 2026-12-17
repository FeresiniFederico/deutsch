-- Migration 0018_personal_word_wizard
-- DB-backed state for the /parola personal-words wizard
-- (add / edit / delete over users.personal_context, which stays
-- one single string of "German = translation" lines).
-- One active wizard per chat (PK chat_id): a step started on
-- one instance continues on the other, and deleting the row is
-- the atomic claim that stops a double tap from saving twice.
-- Step + JSON payload only; the word list itself is never
-- copied here. Expiry is refreshed on every step (30 minutes);
-- expired rows read back flagged and are overwritten by the
-- next /parola (the handler tells the user it expired).
-- Idempotent; apply as ADMIN before/with deploy. Bot code
-- treats a missing table (ORA-00942) as "personal words not
-- available yet" with a visible Italian message on /parola,
-- and never intercepts typed input, so code can deploy ahead
-- of this migration. Independent of migration 0017 (lessons).

DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'PERSONAL_WORD_WIZARD';
  IF n = 0 THEN EXECUTE IMMEDIATE q'[
    CREATE TABLE personal_word_wizard (
      chat_id    NUMBER(19) NOT NULL
                   CONSTRAINT pk_personal_word_wizard PRIMARY KEY
                   REFERENCES users(chat_id),
      step       VARCHAR2(40) NOT NULL,
      payload    CLOB NOT NULL
                   CONSTRAINT ck_pww_payload_json
                     CHECK (payload IS JSON),
      created_at TIMESTAMP WITH TIME ZONE
                   DEFAULT SYSTIMESTAMP NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE
                   DEFAULT SYSTIMESTAMP NOT NULL,
      expires_at TIMESTAMP WITH TIME ZONE
                   DEFAULT (SYSTIMESTAMP + INTERVAL '30' MINUTE)
                   NOT NULL
    )]';
  END IF;
END;
/

DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_indexes
   WHERE index_name = 'IX_PWW_EXPIRES';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE INDEX ix_pww_expires
      ON personal_word_wizard (expires_at)';
  END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON personal_word_wizard
  TO deutsch_app;

MERGE INTO schema_migrations m
  USING (SELECT '0018_personal_word_wizard' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0018_personal_word_wizard',
      'personal_word_wizard: one DB-backed /parola wizard state per chat (step + JSON payload, 30-minute expiry) for add/edit/delete of personal words.');

COMMIT;
