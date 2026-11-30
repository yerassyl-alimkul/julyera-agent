-- 021: дата окончания повтора задачи и свой эмодзи у категории.
-- Выполнить целиком в Supabase SQL Editor. Повторный запуск безопасен. Только добавляет.
alter table tasks add column if not exists recurrence_until date;

-- Эмодзи, которые раньше были зашиты в код, переносятся в категории один раз (пока колонки ещё нет),
-- поэтому повторный запуск не вернёт эмодзи, который вы потом убрали.
do $$
begin
  if not exists (select 1 from information_schema.columns
                 where table_schema = 'public' and table_name = 'categories' and column_name = 'emoji') then
    alter table categories add column emoji text;
    update categories set emoji = case name
      when 'Study' then '📚' when 'Work' then '💼' when 'Personal' then '🧍' when 'UniMe' then '🎓' end
    where name in ('Study', 'Work', 'Personal', 'UniMe');
  end if;
end $$;
