#!/usr/bin/env python3
"""
Reliance SRM portal purchase orders -> the Google Sheet "Reliance POs" in milkbasket@'s Drive, one row per PO line.

    python ril_po_to_sheet.py --env-file D:/.../.env --dry-run          # read the portal, write nothing
    python ril_po_to_sheet.py --env-file D:/.../.env --create           # first run: make the sheet
    python ril_po_to_sheet.py --env-file D:/.../.env                    # later runs, last 45 days
    python ril_po_to_sheet.py --env-file D:/.../.env --since 2026-10-01

Tabs: 'Milk Basket' (Milk Basket sites), 'Reliance Retail' (every other site, with a Format column), 'Run log'.

Portal calls, all read-only (sign-in is ril_portal_fetch.Portal):
    all/po/download/by/date   the PO list between two dates, action NEW (open + deleted) or CLOSED. RETURN_PO = 'X'
                              marks a return PO (goods coming back to us): left out here, see load_ril_rtv.py.
    purchase-order/items      action SCREEN, one PO at a time: every line. (EXPORT-EXCEL takes many POs at once but
                              drops the lines Reliance has already received, so it is not used.)
Never call purchase-order/confirm or any update path from here.

Rows are matched on PO number + line, updated where they stand and appended when new; no row is deleted. Only the
columns in COLS are written, so notes kept to the right of them stay beside their row, and sorting is safe.
A line that disappears from its PO is marked 'REMOVED'.

Google sign-in: the milkbasket@ token, RIL_PO_TOKEN_JSON (the json itself) or RIL_PO_TOKEN_FILE (a path). The sheet is
found by a private tag on the file (appProperties), so renaming or moving it is fine.
The repo is public: print counts only, never PO numbers or values.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import os
import re
import sys
import warnings
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
TITLE = "Reliance POs"
TAG = ("birbal_feed", "ril_po")
OWNER = "milkbasket@thebakersdozen.in"
MB_TAB, RR_TAB, LOG_TAB = "Milk Basket", "Reliance Retail", "Run log"
# our vendor codes used only for Milk Basket hubs; a hub can also order on a general code, so the site name counts too
MB_VENDORS = {"20017662", "20019136", "20019137", "20019138", "20019158", "20019159", "20022332"}
MB_SITE = re.compile(r"milk\s*basket|^MB\s", re.I)
WORKERS = 4

COLS = ["PO Number", "PO Date", "Delivery Date", "Format", "Site Code", "Site Name", "Vendor Code", "PO Status",
        "Line", "Article No", "EAN", "Description", "Order Qty", "UOM", "Pack Size", "Total Units", "MRP", "Landed Cost", "Line Value", "GST %",
        "PO Value", "Line Status", "First Seen", "Last Changed"]
I = {c: n for n, c in enumerate(COLS)}
DATE_COLS, STAMP_COLS = ("PO Date", "Delivery Date"), ("First Seen", "Last Changed")
LOG_COLS = ["Run at (IST)", "POs from", "POs to", "POs listed", "POs read", "New rows", "Changed rows", "Problems"]
EPOCH = dt.datetime(1899, 12, 30)


# ---- portal --------------------------------------------------------------------------------------------------------
def po_list(portal, action: str, since: dt.date, until: dt.date) -> List[dict]:
    import openpyxl
    import ril_portal_fetch as rpf
    r = portal.http.post(rpf.SRM + "/srm/po-action/api/v1/all/po/download/by/date", timeout=120,
                         json={"action": action, "dateRanges": [{"operation": "BT", "low": str(since),
                                                                 "high": str(until)}]})
    if r.status_code != 200:
        raise rpf.PortalError(f"PO list {action} HTTP {r.status_code}")
    if not r.text.strip():
        return []                                    # how the portal says 'no POs in this range'
    raw = base64.b64decode(r.text.strip().strip('"'))
    if raw[:2] != b"PK":
        raise rpf.PortalError(f"PO list {action}: not an Excel file")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        rows = list(openpyxl.load_workbook(io.BytesIO(raw)).active.iter_rows(values_only=True))
    need = {"PURCHASE_ORDER", "DOCUMENT_DATE", "STATUS", "VENDOR", "DC_OR_STORE", "DC_OR_STORENAME", "RETURN_PO"}
    if not rows or need - set(rows[0]):
        raise rpf.PortalError(f"PO list {action}: columns changed")
    return [dict(zip(rows[0], x)) for x in rows[1:] if x[0] is not None]


def po_lines(portal, po: str) -> List[dict]:
    import ril_portal_fetch as rpf
    for attempt in (1, 2, 3):
        try:
            r = portal.http.post(rpf.SRM + "/srm/po-item/api/v1/purchase-order/items", timeout=60,
                                 json={"purchaseOrders": [po], "action": "SCREEN"})
            j = r.json() if r.status_code == 200 else {}
            if j.get("messageCode") == 6 and j.get("purchaseOrderItems"):
                return j["purchaseOrderItems"]
        except (OSError, ValueError):
            pass
    raise rpf.PortalError("no lines returned")


# ---- values --------------------------------------------------------------------------------------------------------
def num(v) -> Optional[float]:
    m = re.search(r"-?[\d,]*\.?\d+", str(v if v is not None else ""))
    return round(float(m.group().replace(",", "")), 4) if m else None


def serial(d: Optional[dt.date]):
    return (dt.datetime(d.year, d.month, d.day) - EPOCH).days if d else ""


def date(v) -> Optional[dt.date]:
    m = re.match(r"(\d{1,2})[.-](\d{1,2})[.-](\d{4})", str(v or ""))
    return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else None


def fmt(site: str) -> str:
    for name, rx in (("Freshpik", r"fresh\s*pik|^FP\s"), ("GoFresh", r"go\s*fresh"), ("Signature", r"^SIG\b|signature"),
                     ("DC", r"\bC?DC\b|distribution")):
        if re.search(rx, site, re.I):
            return name
    return "Other"


def is_mb(vendor: str, site: str) -> bool:
    return vendor in MB_VENDORS or bool(MB_SITE.search(site))


def rows_of(head: dict, items: List[dict]) -> List[list]:
    vendor, site = str(head["VENDOR"]).lstrip("0"), str(head["DC_OR_STORENAME"] or "").strip()
    out = []
    for it in items:
        d = it.get("skuDescItemDetails") or {}
        tax = sum(num(t.get("taxRate")) or 0 for t in it.get("skuDescItemTaxInfoList") or [])
        blank = lambda v: "" if v is None else v
        # DCs and some stores order in crates / cartons (C01, KAR): qty 2 x pack 24 = 48 units; cost and MRP are per unit
        qty, pack = num(it.get("orderQuantity")), num(d.get("quantityPerCheck"))
        units = round(qty * pack, 3) if qty is not None and pack else None
        cost, value = num(d.get("landedCost")), num(it.get("itemNetValue"))
        if units and units % 1 and cost and value and abs(round(value / cost) - units) <= max(0.5, 0.01 * units):
            units = float(round(value / cost))       # 100 pieces of a 12-pack come as '8.33' crates
        out.append([
            str(head["PURCHASE_ORDER"]), serial(date(head["DOCUMENT_DATE"])), serial(date(it.get("requiredOn"))),
            "Milk Basket" if is_mb(vendor, site) else fmt(site), str(head["DC_OR_STORE"]), site, vendor,
            str(head["STATUS"]), int(it["purchaseOrderLine"]), str(it.get("productCode") or ""),
            str(d.get("eanUPC") or ""), re.sub(r"\s+", " ", it.get("productDescription") or "").strip(),
            blank(qty), str(d.get("orderUnit") or ""), blank(pack), blank(units), blank(num(d.get("mrp"))),
            blank(num(d.get("landedCost"))), blank(num(it.get("itemNetValue"))), round(tax, 2),
            blank(num(head.get("TOTAL_VALUE"))),
            # SAP: deletionIndicator L = line deleted, deliveryCompletion X = nothing more expected on this line
            "DELETED" if it.get("deletionIndicator") else
            "DELIVERY COMPLETE" if it.get("deliveryCompletion") == "X" else "OPEN", "", ""])
    return out


def read_portal(env_file: str, since: dt.date, until: dt.date, settled: set):
    """({po: rows}, POs listed, problems). `settled` = POs the sheet already holds as CLOSED or DELETED."""
    import ril_portal_fetch as rpf
    out: Dict[str, List[list]] = {}
    listed, problems, checks = set(), [], Counter()
    for n, (user, password) in enumerate(rpf.logins(env_file), 1):
        try:
            portal = rpf.Portal(user, password)
            heads = {}
            for action in ("NEW", "CLOSED"):         # CLOSED last: a PO that closes between the two calls wins
                for h in po_list(portal, action, since, until):
                    if h["RETURN_PO"] != "X":
                        heads[str(h["PURCHASE_ORDER"])] = h
        except Exception as exc:   # noqa: BLE001 - one login must not lose the other
            print(f"ERROR login {n}: {type(exc).__name__}: {exc}", file=sys.stderr)
            problems.append(f"login {n} not read")
            continue
        todo = [po for po, h in heads.items() if (po, str(h["STATUS"])) not in settled and po not in listed]
        listed |= set(heads)

        def one(po):
            try:
                return po, rows_of(heads[po], po_lines(portal, po)), None
            except Exception as exc:   # noqa: BLE001
                return po, None, type(exc).__name__
        with ThreadPoolExecutor(WORKERS) as ex:
            for po, rows, err in ex.map(one, todo):
                if err:
                    checks["not read"] += 1
                    continue
                out[po] = rows
                # the portal's PO value counts deleted lines too
                if abs(sum(r[I["Line Value"]] or 0 for r in rows) - (rows[0][I["PO Value"]] or 0)) > 1:
                    checks["lines do not add up to the PO value"] += 1
        print(f"login {n} ({portal.vendor_name}): {len(heads)} PO(s) {since}..{until}, {len(todo)} to read")
        checks["units x cost is not the line value"] += sum(
            any(r[I["Landed Cost"]] and abs((r[I["Line Value"]] or 0) / r[I["Landed Cost"]] - (r[I["Total Units"]] or 0))
                > max(0.5, 0.001 * (r[I["Total Units"]] or 0)) for r in rows) for po, rows in out.items() if po in todo)
    problems += [f"{k}: {v} PO(s)" for k, v in checks.items() if v]
    return out, len(listed), problems


# ---- merge ---------------------------------------------------------------------------------------------------------
def merge(have: List[list], fresh: List[list], now: float) -> Tuple[List[list], int, int]:
    """Existing rows in their present order with new values, then the new rows. Returns (rows, new, changed)."""
    want = {(r[0], r[I["Line"]]): r for r in fresh}
    pos = {r[0] for r in fresh}
    stamps = I["First Seen"]
    out, new, changed = [], 0, 0
    for old in have:
        old = (list(old) + [""] * len(COLS))[:len(COLS)]
        try:
            key = (str(old[0]), int(old[I["Line"]]))
        except (TypeError, ValueError):
            out.append(old)                          # a row somebody typed in: left alone
            continue
        row = want.pop(key, None)
        if row is None and key[0] in pos and old[I["Line Status"]] != "REMOVED":
            row = old[:]
            row[I["Line Status"]] = "REMOVED"
        if row is None or row[:stamps] == old[:stamps]:
            out.append(old)
            continue
        out.append(row[:stamps] + [old[stamps], now])
        changed += 1
    for r in sorted(want.values(), key=lambda r: (r[1] or 0, r[0], r[I["Line"]])):
        out.append(r[:stamps] + [now, now])
        new += 1
    return out, new, changed


# ---- Google --------------------------------------------------------------------------------------------------------
class Sheet:
    def __init__(self):
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        raw, path = os.environ.get("RIL_PO_TOKEN_JSON", ""), os.environ.get("RIL_PO_TOKEN_FILE", "")
        if not raw and not path:
            raise SystemExit("set RIL_PO_TOKEN_JSON or RIL_PO_TOKEN_FILE (milkbasket@ token)")
        creds = (Credentials.from_authorized_user_info(json.loads(raw)) if raw
                 else Credentials.from_authorized_user_file(path))
        self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.api = build("sheets", "v4", credentials=creds, cache_discovery=False).spreadsheets()
        who = self.drive.about().get(fields="user(emailAddress)").execute()["user"]["emailAddress"]
        if who.lower() != OWNER:
            raise SystemExit(f"the token belongs to another mailbox, not {OWNER}")
        self.id = self.url = ""

    def find(self) -> bool:
        q = f"appProperties has {{ key='{TAG[0]}' and value='{TAG[1]}' }} and trashed=false"
        files = self.drive.files().list(q=q, fields="files(id,webViewLink)").execute()["files"]
        if len(files) > 1:
            raise SystemExit(f"{len(files)} sheets carry this feed's tag; trash the extra one")
        if files:
            self.id, self.url = files[0]["id"], files[0]["webViewLink"]
        return bool(files)

    def create(self) -> None:
        f = self.drive.files().create(body={"name": TITLE, "mimeType": "application/vnd.google-apps.spreadsheet",
                                            "appProperties": {TAG[0]: TAG[1]}}, fields="id,webViewLink").execute()
        self.id, self.url = f["id"], f["webViewLink"]
        first = self.api.get(spreadsheetId=self.id, fields="sheets.properties").execute()["sheets"][0]["properties"]
        ids = {MB_TAB: first["sheetId"], RR_TAB: 101, LOG_TAB: 102}
        req = [{"updateSpreadsheetProperties": {"properties": {"timeZone": "Asia/Kolkata"}, "fields": "timeZone"}},
               {"updateSheetProperties": {"properties": {"sheetId": first["sheetId"], "title": MB_TAB},
                                          "fields": "title"}}]
        req += [{"addSheet": {"properties": {"sheetId": ids[t], "title": t}}} for t in (RR_TAB, LOG_TAB)]
        col = lambda sid, i, f, what: {"repeatCell": {
            "range": {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1},
            "cell": {"userEnteredFormat": f}, "fields": f"userEnteredFormat.{what}"}}
        nf = lambda t, p: {"numberFormat": {"type": t, "pattern": p}}
        for t, sid in ids.items():
            cols = LOG_COLS if t == LOG_TAB else COLS
            req += [{"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {"frozenRowCount": 1}},
                                               "fields": "gridProperties.frozenRowCount"}},
                    {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                                    "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                                    "fields": "userEnteredFormat.textFormat"}}]
            for i, c in enumerate(cols):
                if c in DATE_COLS or c in ("POs from", "POs to"):
                    req.append(col(sid, i, nf("DATE", "dd-mmm-yyyy"), "numberFormat"))
                elif c in STAMP_COLS or c == LOG_COLS[0]:
                    req.append(col(sid, i, nf("DATE_TIME", "dd-mmm-yyyy hh:mm"), "numberFormat"))
                elif c in ("PO Number", "Site Code", "Vendor Code", "Article No", "EAN"):
                    req.append(col(sid, i, nf("TEXT", "@"), "numberFormat"))
                elif c in ("MRP", "Landed Cost", "Line Value", "PO Value"):
                    req.append(col(sid, i, nf("NUMBER", "#,##0.00"), "numberFormat"))
        self.api.batchUpdate(spreadsheetId=self.id, body={"requests": req}).execute()
        self.api.values().batchUpdate(spreadsheetId=self.id, body={"valueInputOption": "RAW", "data": [
            {"range": f"'{t}'!A1", "values": [LOG_COLS if t == LOG_TAB else COLS]} for t in ids]}).execute()

    def read(self, tab: str) -> List[list]:
        v = self.api.values().get(spreadsheetId=self.id, range=f"'{tab}'!A:{chr(64 + len(COLS))}",
                                  valueRenderOption="UNFORMATTED_VALUE").execute().get("values", [])
        if not v or v[0][:len(COLS)] != COLS:
            raise SystemExit(f"tab '{tab}': the first {len(COLS)} column headings were changed; put them back")
        return v[1:]

    def write(self, tab: str, rows: List[list]) -> None:
        props = {s["properties"]["title"]: s["properties"] for s in
                 self.api.get(spreadsheetId=self.id, fields="sheets.properties").execute()["sheets"]}[tab]
        short = len(rows) + 1 - props["gridProperties"]["rowCount"]
        if short > 0:
            self.api.batchUpdate(spreadsheetId=self.id, body={"requests": [{"appendDimension": {
                "sheetId": props["sheetId"], "dimension": "ROWS", "length": short + 500}}]}).execute()
        self.api.values().update(spreadsheetId=self.id, range=f"'{tab}'!A2", valueInputOption="RAW",
                                 body={"values": rows}).execute()

    def log(self, row: list) -> None:
        self.api.values().append(spreadsheetId=self.id, range=f"'{LOG_TAB}'!A1", valueInputOption="RAW",
                                 insertDataOption="OVERWRITE", body={"values": [row]}).execute()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    today = dt.datetime.now(IST).date()
    ap.add_argument("--since", type=dt.date.fromisoformat, default=today - dt.timedelta(days=45))
    ap.add_argument("--until", type=dt.date.fromisoformat, default=today)
    ap.add_argument("--create", action="store_true", help="make the sheet if it does not exist yet")
    ap.add_argument("--dry-run", action="store_true", help="read the portal and report, write nothing")
    ap.add_argument("--env-file", default=os.environ.get("PA_ENV_FILE", ""))
    args = ap.parse_args()

    sheet, have = None, {MB_TAB: [], RR_TAB: []}
    if not args.dry_run:
        sheet = Sheet()
        if not sheet.find():
            if not args.create:
                raise SystemExit("the sheet was not found; run once with --create")
            sheet.create()
        have = {t: sheet.read(t) for t in have}
    settled = {(str(r[0]), r[I["PO Status"]]) for rows in have.values() for r in rows
               if len(r) > I["PO Status"] and r[I["PO Status"]] in ("CLOSED", "DELETED")}

    found, listed, problems = read_portal(args.env_file, args.since, args.until, settled)
    fresh = defaultdict(list)
    for rows in found.values():
        fresh[MB_TAB if rows[0][I["Format"]] == "Milk Basket" else RR_TAB] += rows
    if not listed and not problems:
        problems.append("the portal listed no POs at all")

    now = round((dt.datetime.now(IST).replace(tzinfo=None) - EPOCH).total_seconds() / 86400, 6)
    new = changed = 0
    for tab in have:
        if sheet and fresh[tab]:
            have[tab] = sheet.read(tab)              # again, right before writing: the portal takes minutes
        rows, n, c = merge(have[tab], fresh[tab], now)
        new, changed = new + n, changed + c
        print(f"{tab}: {len({r[0] for r in fresh[tab]})} PO(s) read, {n} new row(s), {c} changed, {len(rows)} in all")
        if sheet and (n or c):
            sheet.write(tab, rows)
    if sheet:
        sheet.log([now, serial(args.since), serial(args.until), listed, len(found), new, changed, "; ".join(problems)])
    for p in problems:
        print(f"PROBLEM {p}", file=sys.stderr)
    hard = [p for p in problems if not p.startswith(("lines do not add up", "units x cost"))]
    return 1 if hard else 0


if __name__ == "__main__":
    sys.exit(main())
