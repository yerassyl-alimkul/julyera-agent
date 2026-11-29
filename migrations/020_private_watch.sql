-- 020: отлов задач из личных переписок (автоматизация чатов Telegram): по каким чатам человек дал согласие.
-- Выполнить целиком в Supabase SQL Editor. Повторный запуск безопасен. Только добавляет.
create table if not exists private_watch (
  user_id uuid not null references users(id) on delete cascade,
  chat_id bigint not null,
  title text,
  enabled boolean not null default false,
  group_id uuid references task_groups(id) on delete set null,
  created_at timestamptz not null default now(),
  primary key (user_id, chat_id)
);
alter table private_watch enable row level security;
