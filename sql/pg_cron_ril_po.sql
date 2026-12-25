-- sql/pg_cron_ril_po.sql
-- Starts ril_po_sheet.yml (Reliance portal POs -> Google Sheet) at 09:00, 13:00 and 17:00 IST, every day.
-- Same mechanism, token and log as sql/pg_cron_dispatch.sql. Apply as postgres, whole file, idempotent.
select cron.unschedule(jobname) from cron.job where jobname = 'pa-ril-po-sheet-dispatch';

-- pg_cron's clock is UTC: 03:30 / 07:30 / 11:30 = 09:00 / 13:00 / 17:00 IST
select cron.schedule('pa-ril-po-sheet-dispatch', '30 3,7,11 * * *',
  $$select app.chain_dispatch('keyur-tbd/payment_advice_scheduler', 'ril_po_sheet.yml')$$);

-- a new job can sit unseen until its schedule CHANGES (stale pg_cron job cache): park it, then put it back
select cron.alter_job(jobid, schedule := '59 23 31 12 *') from cron.job where jobname = 'pa-ril-po-sheet-dispatch';
select cron.alter_job(jobid, schedule := '30 3,7,11 * * *') from cron.job where jobname = 'pa-ril-po-sheet-dispatch';
