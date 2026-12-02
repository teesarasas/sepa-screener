-- Adds fee columns to the SEPA journal. Run once in Supabase: SQL Editor -> New query -> paste -> Run.
-- Safe to run more than once. Existing trades get a fee of 0.
alter table public.sepa_stock_trade
  add column if not exists entry_fee numeric(12,4) not null default 0 check (entry_fee >= 0);
alter table public.sepa_stock_trade_exit
  add column if not exists fee numeric(12,4) not null default 0 check (fee >= 0);
