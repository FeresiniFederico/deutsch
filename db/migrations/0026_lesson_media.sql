-- Migration 0026_lesson_media
-- Lesson media (long explanation audio + final skit clip).
-- Files live in an OCI Object Storage bucket under
--   <level>/<slug>/audio.mp3
--   <level>/<slug>/scenetta.mp4
-- and the bot downloads one only when it must upload it to
-- Telegram. This table caches Telegram's file_id per lesson
-- medium after the first send, so later requests resend by
-- file_id with no download/re-upload on either instance. If
-- Telegram invalidates a file_id, the bot downloads again,
-- sends fresh and replaces the stored id (services/
-- lesson_media.py). Rows are created by the bot's upsert on
-- first send, so publishing a lesson medium is just: upload
-- the object, set LESSON_MEDIA_BASE_URL. Idempotent; apply
-- as ADMIN. Deploying code first is safe: lookups miss and
-- the buttons answer "non ancora disponibile" until applied.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tables
   WHERE table_name = 'LESSON_MEDIA';
  IF n = 0 THEN EXECUTE IMMEDIATE '
    CREATE TABLE lesson_media (
      level_code       VARCHAR2(2)   NOT NULL,
      slug             VARCHAR2(200) NOT NULL,
      kind             VARCHAR2(10)  NOT NULL,
      object_key       VARCHAR2(512) NOT NULL,
      telegram_file_id VARCHAR2(512),
      updated_at       TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
      CONSTRAINT pk_lesson_media
        PRIMARY KEY (level_code, slug, kind),
      CONSTRAINT ck_lesson_media_kind
        CHECK (kind IN (''audio'', ''video''))
    )'; END IF;
END;
/

GRANT SELECT, INSERT, UPDATE, DELETE ON lesson_media TO deutsch_app;

MERGE INTO schema_migrations m USING (SELECT '0026_lesson_media' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0026_lesson_media',
      'lesson_media: Telegram file_id cache per lesson audio/skit clip stored in OCI Object Storage; invalid ids are re-downloaded and replaced.');

COMMIT;
