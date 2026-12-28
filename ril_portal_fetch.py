#!/usr/bin/env python3
"""
Reliance SRM portal: the Statement of Accounts and its payment advice PDFs, over plain HTTPS (no browser).

    python ril_portal_fetch.py --out advices/ --env-file D:/.../.env            # last 45 days, every login
    python ril_portal_fetch.py --out advices/ --since 2026-04-01 --list-only    # statement rows only

Sign-in is the SAP form on retsrm.ril.com (user id + password, no OTP). The dashboard's 'Statement of Accounts'
link posts the event SoaOpenSrcClick, which redirects to srm-rrscm.ril.com/login?sap-params=<one-time text>; the
report app trades that text for a bearer token (/srm/uaa/api/v1/authenticate) and reads everything from JSON APIs:

    statement-off-acc/fetch              vendor line items of a company code between two dates (SAP field names)
    statement-off-acc/download/document  the 'Payment Advice' PDF of a payment document (rows with dt = 'PA')

The PDF is the one RR.Paymentadvice@ril.com mails (parsers/ril_rr.py reads it), so the portal fills in the advices
that never reach a mailbox. We hold several login ids (each sees its own vendor codes): RELIANCE_SRM_USER_1 /
RELIANCE_SRM_PASSWORD_1, RELIANCE_SRM_USER_2 / ..._2, and so on.

A refused password is never tried again, in this run or any later one: SAP locks a user after a few wrong
attempts. The refusal is kept in app.portal_login_blocks (sql/portal_login_blocks.sql) with a fingerprint of
the refused password; every later sign-in for that login stops before contacting the portal until the stored
password changes (RELIANCE_SRM_PASSWORD_<n> secret / .env), or `--clear-block <login>` after an unlock.
Only a refusal is kept: an error or maintenance page after the sign-in is the portal's trouble, not the password's.

The report APIs are asked again after a 502/503/504 or a dropped connection (RETRY_WAITS). The password never is.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import os
import re
import sys
import time
from typing import Dict, Iterator, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

SAP = "https://retsrm.ril.com"
SRM = "https://srm-rrscm.ril.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")
COMPANIES = ("9008",)        # Reliance Retail Limited: the only company code with postings on our vendor codes
WINDOW_DAYS = 60             # the report screen's own range; longer spans are read in windows of this size


RETRY_WAITS = (15, 45)      # seconds before the 2nd and 3rd try of a report call
RETRY_STATUS = (502, 503, 504)


class PortalError(RuntimeError):
    pass


class PasswordRefused(PortalError):
    """The portal turned the password down, now or earlier (then it was not sent)."""


def outcome(user: str, exc: Optional[Exception] = None, signed_in: bool = True) -> dict:
    """How one login fared in one step. Kept in workflow_logs.details->'logins'; Birbal's Portal logins page reads it
    to tell a password problem from a portal problem."""
    error = None
    if exc is not None:      # only our own wording: other exceptions can carry URLs
        error = str(exc).removeprefix(f"{user}: ")[:300] if isinstance(exc, PortalError) else type(exc).__name__
    return {"signed_in": signed_in, "refused": isinstance(exc, PasswordRefused), "error": error}


BLOCK_PORTAL = "ril_srm"
_env_file = ""


def logins(env_file: str = "") -> List[Tuple[str, str]]:
    """[(user id, password)] from RELIANCE_SRM_USER_<n> / RELIANCE_SRM_PASSWORD_<n>, n = 1, 2, ..."""
    import db
    global _env_file
    _env_file = env_file
    db._load_env_file(env_file)
    out, n = [], 1
    while os.environ.get(f"RELIANCE_SRM_USER_{n}", "").strip():
        user, password = os.environ[f"RELIANCE_SRM_USER_{n}"].strip(), os.environ.get(f"RELIANCE_SRM_PASSWORD_{n}", "")
        if not password:
            raise PortalError(f"RELIANCE_SRM_PASSWORD_{n} is empty")
        out.append((user, password))
        n += 1
    if not out:
        raise PortalError("set RELIANCE_SRM_USER_1 / RELIANCE_SRM_PASSWORD_1 (env or --env-file)")
    return out


def _hidden(form: str) -> Dict[str, str]:
    out = {}
    for tag in re.findall(r"<input[^>]*>", form, re.I):
        if re.search(r'type\s*=\s*"hidden"', tag, re.I):
            name = re.search(r'name\s*=\s*"([^"]+)"', tag, re.I)
            value = re.search(r'value\s*=\s*"([^"]*)"', tag, re.I)
            if name:
                out[name.group(1)] = html.unescape(value.group(1)) if value else ""
    return out


def _fingerprint(user: str, password: str) -> str:
    """Tells 'the same refused password' from 'a new one' without storing it (slow hash, salted per login)."""
    import hashlib
    return hashlib.pbkdf2_hmac("sha256", password.encode(), f"{BLOCK_PORTAL}:{user}".encode(), 300_000)[:12].hex()


def _block_db():
    """A connection for the login-block table, or None (then sign-in goes ahead as before the guard existed)."""
    try:
        import db
        return db.connect(_env_file or None)
    except Exception as exc:   # noqa: BLE001
        print(f"WARNING: login-block table not reachable ({type(exc).__name__}); signing in unguarded", file=sys.stderr)
        return None


def _check_block(user: str, password: str) -> None:
    """Raise if this login's current password was refused before; drop the block if the password has changed."""
    conn = _block_db()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("select fingerprint, refused_at, message from app.portal_login_blocks "
                        "where portal = %s and login = %s", (BLOCK_PORTAL, user))
            row = cur.fetchone()
            if not row:
                return
            if row[0] != _fingerprint(user, password):
                cur.execute("delete from app.portal_login_blocks where portal = %s and login = %s", (BLOCK_PORTAL, user))
                conn.commit()
                print(f"{user}: password changed since the refusal on {row[1]:%Y-%m-%d}; trying it once")
                return
            cur.execute("update app.portal_login_blocks set skips = skips + 1, last_skip_at = now() "
                        "where portal = %s and login = %s", (BLOCK_PORTAL, user))
            conn.commit()
        raise PasswordRefused(f"{user}: blocked, not tried - the portal refused this password on {row[1]:%Y-%m-%d} "
                              f"({row[2] or 'no message'}). Reset it, then update the stored password; the block "
                              f"clears itself when it changes")
    finally:
        conn.close()


def _record_block(user: str, password: str, message: str) -> None:
    conn = _block_db()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("""insert into app.portal_login_blocks (portal, login, fingerprint, message)
                           values (%s, %s, %s, %s)
                           on conflict (portal, login) do update set fingerprint = excluded.fingerprint,
                             refused_at = now(), message = excluded.message, skips = 0, last_skip_at = null""",
                        (BLOCK_PORTAL, user, _fingerprint(user, password), message[:300]))
        conn.commit()
    finally:
        conn.close()


def clear_block(user: str) -> bool:
    conn = _block_db()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("delete from app.portal_login_blocks where portal = %s and login = %s", (BLOCK_PORTAL, user))
            n = cur.rowcount
        conn.commit()
        return bool(n)
    finally:
        conn.close()


def _visible(page: str) -> str:
    txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", txt)))


_SAYS_REFUSED = re.compile(r"too many failed|no longer possible|(incorrect|invalid|wrong)[^.!]{0,30}password"
                           r"|password[^.!]{0,60}(expired|incorrect|locked|invalid|not valid|initial)"
                           r"|user[^.!]{0,30}locked", re.I)
_SAYS_DOWN = re.compile(r"maintenance|(temporarily|service|system)( is)?( currently)? (un|not )available|try again later"
                        r"|bad gateway|gateway time", re.I)


def _refusal(status: int, page: str) -> Optional[str]:
    """SAP's reason when the page after the sign-in is a refusal; None when it is some other page (error, maintenance).
    The sign-in form coming back without a word counts as a refusal: sending the password again could lock the user."""
    if status >= 500:
        return None
    text = _visible(page)
    if _SAYS_REFUSED.search(text) or ('name="sap-password"' in page and not _SAYS_DOWN.search(text)):
        return _refusal_text(page)
    return None


def _refusal_text(page: str) -> str:
    """SAP's own reason on the refused sign-in page, e.g. 'Password logon no longer possible - too many failed attempts'."""
    txt = _visible(page)
    txt = re.sub(r"Supplier Relationship (Management|Portal)|Data is loading", " ", txt)   # page chrome
    m = re.search(r"([^.!]*?(password|locked|attempt|expired|incorrect|not valid|invalid)[^.!]*?)"
                  r"(?= Log On| Change Password| Forgot|[.!]|$)", txt, re.I)
    return m.group(1).strip()[-200:] if m else "no reason shown"


def took_password(portal: Optional["Portal"], exc: Exception) -> bool:
    """Did SAP accept the password before `exc`? (An error in the hand-over to the report app comes after it did.)"""
    return portal is not None or getattr(exc, "signed_in", False)


class Portal:
    """One signed-in login id."""

    def __init__(self, user: str, password: str, timeout: int = 300):
        import requests
        self.user, self.timeout = user, timeout
        _check_block(user, password)            # a password the portal refused before is never sent again
        self.http = requests.Session()
        self.http.headers["User-Agent"] = UA
        self.vendor_name = ""
        self._signed_in = False
        try:
            self._sign_in(password)
        except Exception as exc:
            exc.signed_in = self._signed_in
            raise

    def _ask(self, method: str, url: str, tries: int = len(RETRY_WAITS) + 1, **kw):
        """A request that may be repeated: again after 502/503/504 or a dropped connection. Not after a read timeout
        (minutes each). Never use it for the password. The last answer or error is the caller's."""
        import requests
        for wait in RETRY_WAITS[:tries - 1] + (None,):
            try:
                r = self.http.request(method, url, **kw)
                if r.status_code not in RETRY_STATUS or wait is None:
                    return r
                why = f"HTTP {r.status_code}"
            except requests.ConnectionError as exc:
                if wait is None:
                    raise
                why = type(exc).__name__
            print(f"  {urlparse(url).path}: {why}, trying again in {wait} s")
            time.sleep(wait)

    def _sign_in(self, password: str) -> None:
        r = self._ask("GET", SAP, timeout=90)
        form = re.search(r'<form name="loginForm"[^>]*action="([^"]+)"(.*?)</form>', r.text, re.S | re.I)
        if not form:
            raise PortalError(f"{self.user}: the portal did not show its sign-in form (HTTP {r.status_code})")
        data = _hidden(form.group(2))
        data.update({"sap-user": self.user, "sap-password": password, "sap-system-login": "onLogin"})
        r = self.http.post(urljoin(r.url, html.unescape(form.group(1))), data=data, timeout=90)
        if 'name="sap-password"' in r.text or "SoaOpenSrcClick" not in r.text:
            if re.search(r"captcha|one.?time|otp", r.text, re.I) and 'name="sap-password"' not in r.text:
                raise PortalError(f"{self.user}: the portal asked for more than the password; sign in by hand once")
            reason = _refusal(r.status_code, r.text)
            if reason is None:
                raise PortalError(f"{self.user}: the portal showed an unexpected page after the sign-in "
                                  f"(HTTP {r.status_code}); the password was not refused")
            _record_block(self.user, password, reason)
            raise PasswordRefused(f"{self.user}: sign-in refused ({reason}); blocked until the stored password changes")
        self._signed_in = True                  # SAP took the password: whatever fails from here on is the portal
        # 'Statement of Accounts' on the dashboard: myform with the event, answered by a redirect to the report app
        r = self.http.post(r.url, data={"OnInputProcessing": "SoaOpenSrcClick", "parameter": "", "pagelink": "",
                                        "AbacFlag": "X", "AcceptAbacFlag": "", "ActionFlag": "", "FromNavBar": "",
                                        "Action": ""}, timeout=90, allow_redirects=False)
        auth_text = parse_qs(urlparse(r.headers.get("Location", "")).query).get("sap-params", [""])[0]
        if not auth_text:
            raise PortalError(f"{self.user}: the dashboard did not hand over to the report app (HTTP {r.status_code})")
        r = self.http.post(SRM + "/srm/uaa/api/v1/authenticate", json={"authText": unquote(auth_text)}, timeout=90)
        j = r.json() if r.status_code == 200 else {}
        if not j.get("token"):
            raise PortalError(f"{self.user}: the report app gave no token (HTTP {r.status_code}, {j.get('message')})")
        self.vendor_name = j.get("vendorName") or ""
        self.http.headers.update({"Authorization": f"Bearer {j['token']}", "Content-Type": "application/json"})

    def statement(self, company: str, start: dt.date, end: dt.date) -> List[dict]:
        """Statement of Accounts line items with a document date in [start, end], read in WINDOW_DAYS windows."""
        rows, lo = [], start
        while lo <= end:
            hi = min(lo + dt.timedelta(days=WINDOW_DAYS - 1), end)
            r = self._ask("POST", SRM + "/srm/rdl/api/v1/report/statement-off-acc/fetch", timeout=self.timeout,
                          json={"companyCode": company, "fromDate": f"{lo:%Y%m%d}", "toDate": f"{hi:%Y%m%d}"})
            if r.status_code != 200:
                raise PortalError(f"{self.user}: statement {lo}..{hi} HTTP {r.status_code}: {r.text[:200]}")
            param = (r.json() or {}).get("param") or {}
            errors = [m.get("MESSAGE", "") for m in param.get("T_RETURN") or [] if m.get("TYPE") == "E"]
            errors = [m for m in errors if m.strip() != "No data found for selection criteria"]
            if errors:
                raise PortalError(f"{self.user}: statement {lo}..{hi}: {'; '.join(sorted(set(errors)))[:300]}")
            rows += param.get("T_ITEMS") or []
            lo = hi + dt.timedelta(days=1)
        return rows

    def rtv(self, start: dt.date, end: dt.date, action: str = "ARTICLE_DETAILS",
            problems: Optional[List[str]] = None) -> List[dict]:
        """'RTV Returns' report rows (reports/rtv-returns) posted in [start, end], read a calendar month at a time.
        action: HEADER_DETAILS (one row per RTV document), ARTICLE_DETAILS (one per article line, adds our
        invoice no. XBLNR and the sale PO REF_PO) or SERIAL_NO_DETAILS. messageCode 7 = no rows.
        A month that fails raises, or with `problems` is noted there and the other months are still read."""
        import requests
        rows, lo, tries = [], start, len(RETRY_WAITS) + 1
        while lo <= end:
            # one calendar month per call: a month takes ~50 s on the portal's side, two months ran past the timeout
            hi = min((lo.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1), end)
            try:
                r = self._ask("POST", SRM + "/srm/rdl/api/v1/report/rtv/fetch", tries, timeout=self.timeout,
                              json={"fromDate": f"{lo:%Y-%m-%d}", "toDate": f"{hi:%Y-%m-%d}", "rtvNumbers": [],
                                    "year": lo.year, "action": action})
                try:
                    j = r.json()
                except ValueError:
                    j = {}
                j = j if isinstance(j, dict) else {}
                code = j.get("messageCode")
                if r.status_code == 200 and code == 200:
                    rows += (j.get("param") or {}).get("T_ITEM") or []
                elif not (r.status_code == 200 and code == 7):
                    raise PortalError(f"{self.user}: RTV report {lo}..{hi}: "
                                      f"{str(j.get('message') or f'HTTP {r.status_code}, code {code}')[:200]}")
            except (PortalError, requests.RequestException) as exc:
                if problems is None:
                    raise
                problems.append(str(exc).removeprefix(f"{self.user}: ") if isinstance(exc, PortalError)
                                else f"RTV report {lo}..{hi}: {type(exc).__name__}")
                tries = 1                       # the report is in trouble: one try each for the months after it
            lo = hi + dt.timedelta(days=1)
        return rows

    def advice_pdf(self, company: str, fiscal_year: str, doc_no: str) -> Optional[bytes]:
        """The payment advice of one payment document; None when the portal has no PDF for it."""
        r = self._ask("POST", SRM + "/srm/rdl/api/v1/report/statement-off-acc/download/document", timeout=self.timeout,
                      headers={"Accept": "application/pdf,application/json"},
                      json={"companyCode": company, "year": fiscal_year, "statementOfAccountDocNo": doc_no,
                            "documentType": "PA"})
        if r.status_code == 204 or not r.content:
            return None
        if r.status_code != 200 or r.content[:4] != b"%PDF":
            raise PortalError(f"{self.user}: advice {doc_no}/{fiscal_year} HTTP {r.status_code}: {r.text[:200]}")
        return r.content


def payments(rows: List[dict]) -> List[dict]:
    """One entry per payment document (dt = 'PA') of a statement: doc no, fiscal year, date, vendor, net paid."""
    out: Dict[tuple, dict] = {}
    for r in rows:
        if r.get("dt") != "PA":
            continue
        key = (r.get("COMP_CODE"), r.get("FISC_YEAR"), r.get("DOC_NO"))
        p = out.setdefault(key, {"company": key[0], "fiscal_year": key[1], "doc_no": key[2], "vendor": r.get("VENDOR"),
                                 "date": dt.datetime.strptime(r["DOC_DATE"], "%d.%m.%Y").date(),
                                 "request_id": r.get("documentRequestId"), "amount": 0.0})
        p["amount"] = round(p["amount"] + float(r.get("amount") or 0), 2)
    return sorted(out.values(), key=lambda p: (p["date"], p["doc_no"]))


def file_name(p: dict) -> str:
    # the mailed advices are named the same way: company + document + fiscal year
    return f"{p['request_id'] or p['company'] + p['doc_no'] + p['fiscal_year']}.PDF"


def fetch(creds: List[Tuple[str, str]], since: dt.date, until: Optional[dt.date] = None,
          skip=lambda name: False, outcomes: Optional[Dict[str, dict]] = None) -> Iterator[Tuple[str, dict, Optional[bytes]]]:
    """Yield (login id, payment, PDF bytes) for every payment document dated since..until under every login.
    `skip(file name)` says the advice is already held: it is yielded with bytes None and not downloaded.
    A login that fails raises after the others have been read. `outcomes` is filled with outcome() per login."""
    until = until or dt.date.today()
    outcomes = {} if outcomes is None else outcomes
    failed, seen = [], set()
    for user, password in creds:
        portal = None
        try:
            portal = Portal(user, password)
            for company in COMPANIES:
                found = payments(portal.statement(company, since, until))
                print(f"{user} ({portal.vendor_name}) company {company}: {len(found)} payment document(s) "
                      f"{since}..{until}")
                for p in found:
                    name = file_name(p)
                    if name in seen:            # two logins can see one vendor code
                        continue
                    seen.add(name)
                    yield user, p, (None if skip(name) else portal.advice_pdf(company, p["fiscal_year"], p["doc_no"]))
            outcomes[user] = outcome(user)
        except Exception as exc:   # noqa: BLE001 - trouble on one login must not lose the other
            print(f"ERROR {exc}" if isinstance(exc, PortalError) else f"ERROR {user}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            failed.append(user)
            outcomes[user] = outcome(user, exc, took_password(portal, exc))
    if failed:
        raise PortalError("login(s) not read: " + "; ".join(f"{u} ({outcomes[u]['error']})" for u in failed))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="ril_portal_advices")
    ap.add_argument("--since", type=dt.date.fromisoformat, default=dt.date.today() - dt.timedelta(days=45))
    ap.add_argument("--until", type=dt.date.fromisoformat, default=None)
    ap.add_argument("--list-only", action="store_true", help="print the payment documents, download nothing")
    ap.add_argument("--env-file", default=os.environ.get("PA_ENV_FILE", ""))
    ap.add_argument("--clear-block", metavar="LOGIN",
                    help="forget a refusal for LOGIN (only after the portal account was unlocked with the same password)")
    args = ap.parse_args()
    if args.clear_block:
        logins(args.env_file)
        print("cleared" if clear_block(args.clear_block) else "no block for that login")
        return 0
    os.makedirs(args.out, exist_ok=True)
    have = lambda name: args.list_only or os.path.exists(os.path.join(args.out, name))
    n = 0
    for user, p, pdf in fetch(logins(args.env_file), args.since, args.until, skip=have):
        name = file_name(p)
        if args.list_only:
            print(f"  {p['date']} {p['doc_no']}/{p['fiscal_year']} vendor {p['vendor']} {p['amount']:>14,.2f}")
        elif pdf:
            with open(os.path.join(args.out, name), "wb") as fh:
                fh.write(pdf)
            n += 1
    print(f"{n} advice PDF(s) saved to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
