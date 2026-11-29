-- 019: привязка чата Telegram к группе (отлов задач из переписки).
-- Выполнить целиком в Supabase SQL Editor. Повторный запуск безопасен. Только добавляет.
alter table task_groups add column if not exists telegram_chat_id bigint;
create unique index if not exists task_groups_telegram_chat_idx on task_groups (telegram_chat_id)
  where telegram_chat_id is not null;
