-- Code Tutor: daily free quota for the platform's AI keys.
-- Safe to run again from the Supabase SQL Editor. Run it before enabling the platform quota.

-- Only the backend (server key) reads or changes this, through the functions below.
create table if not exists public.ai_platform_usage (
  user_id uuid not null references auth.users(id) on delete cascade,
  usage_date date not null,
  request_count integer not null default 0 check (request_count >= 0),
  updated_at timestamptz not null default now(),
  primary key (user_id, usage_date)
);

create index if not exists ai_platform_usage_date_idx
  on public.ai_platform_usage (usage_date);

alter table public.ai_platform_usage enable row level security;
revoke all on public.ai_platform_usage from public, anon, authenticated;

-- Takes one request if both the user and the whole site still have quota today.
-- Days follow Taiwan time.
create or replace function public.consume_ai_quota(
  p_user_id uuid,
  p_user_limit integer,
  p_global_limit integer
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  today date := (now() at time zone 'Asia/Taipei')::date;
  user_used bigint;
  global_used bigint;
  allowed boolean;
begin
  -- Concurrent requests queue here, so two cannot both take the last one.
  perform pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended('code_tutor.ai_platform_quota', 0)
  );

  select
    coalesce(sum(request_count) filter (where user_id = p_user_id), 0),
    coalesce(sum(request_count), 0)
  into user_used, global_used
  from public.ai_platform_usage
  where usage_date = today;

  allowed := user_used < p_user_limit and global_used < p_global_limit;

  if allowed then
    insert into public.ai_platform_usage (user_id, usage_date, request_count)
    values (p_user_id, today, 1)
    on conflict (user_id, usage_date) do update
    set request_count = public.ai_platform_usage.request_count + 1,
        updated_at = now();
    user_used := user_used + 1;
    global_used := global_used + 1;
  end if;

  return jsonb_build_object(
    'allowed', allowed,
    'usage_date', today,
    'user_remaining', greatest(p_user_limit - user_used, 0),
    'global_remaining', greatest(p_global_limit - global_used, 0)
  );
end;
$$;

-- Gives back a request that produced no reply. The date is the one consume returned,
-- so a refund just after midnight does not touch the new day.
create or replace function public.refund_ai_quota(p_user_id uuid, p_usage_date date)
returns void
language sql
security definer
set search_path = ''
as $$
  update public.ai_platform_usage
  set request_count = request_count - 1,
      updated_at = now()
  where user_id = p_user_id
    and usage_date = p_usage_date
    and request_count > 0;
$$;

create or replace function public.get_ai_quota(
  p_user_id uuid,
  p_user_limit integer,
  p_global_limit integer
)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  select jsonb_build_object(
    'user_remaining',
    greatest(p_user_limit - coalesce(sum(request_count) filter (where user_id = p_user_id), 0), 0),
    'global_remaining',
    greatest(p_global_limit - coalesce(sum(request_count), 0), 0)
  )
  from public.ai_platform_usage
  where usage_date = (now() at time zone 'Asia/Taipei')::date;
$$;

revoke all on function public.consume_ai_quota(uuid, integer, integer) from public, anon, authenticated;
revoke all on function public.refund_ai_quota(uuid, date) from public, anon, authenticated;
revoke all on function public.get_ai_quota(uuid, integer, integer) from public, anon, authenticated;
grant execute on function public.consume_ai_quota(uuid, integer, integer) to service_role;
grant execute on function public.refund_ai_quota(uuid, date) to service_role;
grant execute on function public.get_ai_quota(uuid, integer, integer) to service_role;

-- The older usage table was never used by the app and its owners could edit it.
drop policy if exists "Users can create their AI usage" on public.ai_usage;
drop policy if exists "Users can update their AI usage" on public.ai_usage;
revoke all on public.ai_usage from anon, authenticated;
grant select on public.ai_usage to authenticated;
