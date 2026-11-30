-- sql/pg_cron_dispatch.sql
-- This repo's workflows are STARTED by the database clock (pg_cron + pg_net workflow_dispatch), not by GitHub's.
--
-- WHY. GitHub's schedules here run hours late or not at all. Nov 21-28 2026: payment_advice.yml ('30 4,9,14' =
-- 10/15/20 IST) ran 1-2 times a day, around 18:00-20:45 and 02:00-04:45 IST. The 10:00 slot never ran, so an
-- advice mailed at 10 am reached Birbal that evening or the next morning. ril_portal.yml (11:00 IST) ran around
-- 20:00-21:00 IST and instamart_portal.yml (11:30 IST) around 20:40-22:00 IST. A workflow_dispatch starts in seconds.
-- Keyur, 2026-11-28/30: move the mailed advice fetch onto pg_cron.
--
-- WHEN (IST)
--   payment_advice.yml    every hour 09:00-20:00 (a run takes ~1 min and skips mails already in pa_mail_log)
--   ril_portal.yml        11:00 daily (portal sign-in, kept to the time it was built for)
--   instamart_portal.yml  11:30 daily
-- Birbal's app.refresh_payment_advice_chain (pg_cron job birbal-payment-advice-chain, */10) picks up a new pa_*
-- load within 10 minutes. The GitHub schedules in the workflows stay on as a fallback; their late runs only reload
-- the same mails, which are skipped.
--
-- HOW. Birbal's app.chain_dispatch(repo, workflow) (Birbal migration 370) POSTs the dispatch with vault secret
-- 'github_bc_sync_dispatch' = the keyur-tbd fine-grained token 'supabase-pg-cron-dispatch'. That token's repository
-- list must include payment_advice_scheduler with Actions: Read and write (added 2026-11-30; first dispatch 204).
-- Each request is logged in app.refresh_chain_dispatch_log: http_status 204 = accepted; 401/403/404 = token
-- problem (expired, or this repo dropped from it).
--
-- Apply as postgres, whole file, idempotent. Check with:
--   select * from app.refresh_chain_dispatch_log where repo = 'keyur-tbd/payment_advice_scheduler' order by id desc limit 10;
--   select j.jobname, d.status, d.start_time from cron.job_run_details d join cron.job j using (jobid)
--    where j.jobname like 'pa-%dispatch' order by d.start_time desc limit 10;

select cron.unschedule(jobname) from cron.job
 where jobname in ('pa-advice-dispatch', 'pa-ril-portal-dispatch', 'pa-instamart-portal-dispatch');

-- pg_cron's clock is UTC: 03:30 = 09:00 IST ... 14:30 = 20:00 IST
select cron.schedule('pa-advice-dispatch', '30 3-14 * * *',
  $$select app.chain_dispatch('keyur-tbd/payment_advice_scheduler', 'payment_advice.yml')$$);
select cron.schedule('pa-ril-portal-dispatch', '30 5 * * *',
  $$select app.chain_dispatch('keyur-tbd/payment_advice_scheduler', 'ril_portal.yml')$$);
select cron.schedule('pa-instamart-portal-dispatch', '0 6 * * *',
  $$select app.chain_dispatch('keyur-tbd/payment_advice_scheduler', 'instamart_portal.yml')$$);

-- A new job can sit unseen by the launcher until its schedule CHANGES (pg_cron stale job cache, 2026-09-23).
-- Re-setting the same schedule is not enough: on 2026-11-30 these jobs missed their 05:30 UTC tick after
-- alter_job(schedule := schedule). Park each on a dummy schedule, then put the real one back.
select cron.alter_job(jobid, schedule := '59 23 31 12 *') from cron.job
 where jobname in ('pa-advice-dispatch', 'pa-ril-portal-dispatch', 'pa-instamart-portal-dispatch');
select cron.alter_job(jobid, schedule := case jobname when 'pa-advice-dispatch' then '30 3-14 * * *'
                                                      when 'pa-ril-portal-dispatch' then '30 5 * * *'
                                                      else '0 6 * * *' end)
  from cron.job
 where jobname in ('pa-advice-dispatch', 'pa-ril-portal-dispatch', 'pa-instamart-portal-dispatch');
-- then check cron.job_run_details at the first tick: a job that never starts leaves no row at all
