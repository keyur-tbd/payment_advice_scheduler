-- Portal logins the automation must not try again (ril_portal_fetch.py).
--
-- SAP locks a Reliance SRM user after a few wrong passwords. In Dec 2026 a changed/expired password was
-- re-tried by every run (two steps a run, two runs a day) until RR10247416 was locked. Now the first
-- refusal writes a row here and every later sign-in for that login stops before contacting the portal.
--
-- fingerprint = PBKDF2 of the refused password (never the password): when the stored password changes the
-- fingerprint no longer matches, the block is dropped and the new password is tried once.
-- Clear by hand (password unchanged, account unlocked): python ril_portal_fetch.py --clear-block <login>
create table if not exists app.portal_login_blocks (
  portal      text not null,
  login       text not null,
  fingerprint text not null,
  refused_at  timestamptz not null default now(),
  last_skip_at timestamptz,
  skips       integer not null default 0,
  message     text,
  primary key (portal, login)
);
revoke all on app.portal_login_blocks from public, anon, authenticated;
comment on table app.portal_login_blocks is
  'Portal logins the loaders will not retry after a refused sign-in (ril_portal_fetch.py); cleared when the password changes.';
