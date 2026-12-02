"""
FirstClub Technology (C00490) - its AP team's payables report for us, an .xlsx sent on request
('MIMANSA INDUSTRIES PRIVATE LIMITED-payment advice.xlsx', sheet FC). First Club mails no advice per payment;
the report lists every GRN'd invoice since April with how it was settled:

    Vendor Name | PO No | GRN ID | GRN Date | GRN Value | Invoice Date | Vendor Invoice | Inv Amt | BFD deduction |
    Payment_Rem | UTR Number | Paid Date | Paid Amt

Payment_Rem: 'Paid' (cash, one UTR per invoice almost always) / 'Adjusted with BFD' (set off against our promo
debit notes, no cash) / 'Hold' / 'GST No. Not Bill To FC' / 'Not Due' (both unpaid). One advice per UTR, ref = UTR;
payment_amount = sum of its Paid Amt (no printed total). Paid Amt is the GRN value when First Club received short,
so deduction = Inv Amt less Paid Amt (BFD deduction + short receipt).

UTRs read IN4 <yy> <day of year> ... (IN4 26 111 ... = 2026 day 111 = 21 Apr; matches Paid Date on every paid
row of the Oct 2026 report), which dates the 'Hold' UTR that has no Paid Date: one on-account transfer the report
later earmarks against held invoices (it matches its ERP receipt by amount and that date).
The '-Ledger.xlsx' replies (May-Aug 2026, back to Nov 2025) carry the same sheet under other header spellings
(ALIASES); their Summary / Vendor ledger sheets and the outstanding files are skipped.
"""

from __future__ import annotations

import datetime as dt
import io
import re
from collections import OrderedDict

from pa_common import Advice, Line, Mail, Skip, num, our_invoice_no

PAYER = "FIRSTCLUB TECHNOLOGY PRIVATE LIMITED"
NEED = ("Vendor Invoice", "UTR Number", "Paid Amt")
# header spellings across the report's versions (May 2026 'Status' / 'Payment Date'; Jul no status column;
# Aug 'BFD decution'), mapped to one name
ALIASES = {"status": "Payment_Rem", "payment_rem": "Payment_Rem", "payment date": "Paid Date",
           "paid date": "Paid Date", "bfd deduction": "BFD deduction", "bfd decution": "BFD deduction",
           "debit note": "Debit note"}
UTR_RE = re.compile(r"^IN4(\d{2})(\d{3})\d+$")


def utr_date(utr: str):
    m = UTR_RE.match(utr or "")
    if not m:
        return None
    year, day = 2000 + int(m.group(1)), int(m.group(2))
    if not 1 <= day <= 366:
        return None
    return dt.date(year, 1, 1) + dt.timedelta(days=day - 1)


def as_date(v):
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    return None


def _rows(data: bytes):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    for ws in wb.worksheets:
        it = ws.iter_rows(values_only=True)
        for head in it:
            names = [str(c).strip() if c is not None else "" for c in head]
            names = [ALIASES.get(n.lower(), n) for n in names]
            if all(n in names for n in NEED):
                for row in it:
                    rec = dict(zip(names, row))
                    if rec.get("Vendor Invoice"):
                        yield rec
                break
            if any(names):          # first non-empty row is not our header: not this sheet
                break


def parse_workbook(data: bytes, source_file: str) -> list[Advice]:
    by_utr: "OrderedDict[str, list]" = OrderedDict()
    for r in _rows(data):
        utr = str(r.get("UTR Number") or "").strip()
        if utr in ("", "0", "None"):
            continue                       # BFD set-off, not due, GST hold: no cash
        by_utr.setdefault(utr, []).append(r)
    if not by_utr:
        raise Skip("no FC sheet with UTR Number / Paid Amt (ledger or outstanding file)")
    out = []
    for utr, rows in by_utr.items():
        paid_dates = {as_date(r.get("Paid Date")) for r in rows} - {None}
        when = min(paid_dates) if paid_dates else utr_date(utr)
        # no status column (Jul 2026 version): a row with a paid date was paid
        status = sorted({str(r.get("Payment_Rem") or ("Paid" if as_date(r.get("Paid Date")) else "no paid date")).strip()
                         for r in rows})
        adv = Advice(customer="first_club", payer_name=PAYER, advice_ref=utr, utr=utr, payment_date=when,
                     payment_amount=0.0, source_file=source_file,
                     extra={"payment_amount": "sum of Paid Amt (no printed total)", "payment_rem": status})
        if not paid_dates:
            adv.extra["payment_date"] = "from the UTR (IN4 yy day-of-year); the report gives no Paid Date"
        if status != ["Paid"]:
            # an on-account transfer earmarked to invoices on hold: the cash is one line, the invoices context
            total = round(sum(num(r.get("Paid Amt")) or 0 for r in rows), 2)
            held = [str(r["Vendor Invoice"]).strip() for r in rows]
            adv.lines.append(Line(line_type="OTHER", doc_ref=utr, net_amount=total,
                                  description=f"{'/'.join(status)}: on account, earmarked to {', '.join(held)}",
                                  extra={"held_invoices": held}))
            adv.payment_amount = total
            out.append(adv)
            continue
        for r in rows:
            raw = str(r["Vendor Invoice"]).strip()
            inv = our_invoice_no(raw) or raw
            gross, paid = num(r.get("Inv Amt")), num(r.get("Paid Amt")) or 0.0
            bfd = num(r.get("BFD deduction"))
            ded = round(gross - paid, 2) if gross is not None and abs(gross - paid) >= 0.01 else None
            adv.lines.append(Line(
                invoice_no=inv, invoice_date=as_date(r.get("Invoice Date")),
                doc_ref=f"GRN {r.get('GRN ID')}" if r.get("GRN ID") else None, line_type="INVOICE",
                description=("BFD deduction %s" % f"{bfd:g}") if bfd else None,
                gross_amount=gross, deduction_amount=ded, net_amount=paid,
                extra={k: v for k, v in {"po_no": r.get("PO No"), "grn_id": r.get("GRN ID"),
                                         "grn_date": str(as_date(r.get("GRN Date")) or "") or None,
                                         "grn_value": num(r.get("GRN Value")), "bfd_deduction": bfd,
                                         "debit_note": num(r.get("Debit note"))}.items()
                       if v not in (None, "")}))
            adv.payment_amount += paid
        adv.payment_amount = round(adv.payment_amount, 2)
        out.append(adv)
    return out


def parse(mail: Mail) -> list[Advice]:
    books = [a for a in mail.attachments if a.name.lower().endswith(".xlsx") and a.data[:2] == b"PK"]
    if not books:
        raise Skip("no .xlsx attached")
    out, skipped = [], []
    for a in books:
        try:
            out += parse_workbook(a.data, a.name)
        except Skip as exc:
            skipped.append(f"{a.name}: {exc}")
    if not out:
        raise Skip("; ".join(skipped))
    return out
