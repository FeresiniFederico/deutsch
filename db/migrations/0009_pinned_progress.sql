-- Migration 0009_pinned_progress (2026-12-15)
-- Pinned progress card: users.pinned_progress_message_id holds
-- the Telegram message_id of the progress card (level, streak,
-- next-action buttons) that the bot edits in place instead of
-- sending a new one. NULL until the first card is sent.
-- Idempotent: column created only if missing, schema_migrations
-- row merged. Apply as ADMIN before deploying the UX-wins code;
-- deploying first is safe -- the bot logs the missing column
-- and sends the card unpinned until this is applied. The bot
-- connects as deutsch_app, whose existing DML grant on users
-- covers the new column.
DECLARE n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM user_tab_columns
   WHERE table_name = 'USERS'
     AND column_name = 'PINNED_PROGRESS_MESSAGE_ID';
  IF n = 0 THEN EXECUTE IMMEDIATE
    'ALTER TABLE users ADD pinned_progress_message_id NUMBER(19)';
  END IF;
END;
/

MERGE INTO schema_migrations m USING (SELECT '0009_pinned_progress' v FROM dual) s
  ON (m.version = s.v)
  WHEN NOT MATCHED THEN INSERT (version, description)
    VALUES ('0009_pinned_progress',
      'users.pinned_progress_message_id NUMBER(19): Telegram message_id of the pinned progress card, edited in place; NULL until first card.');

COMMIT;
