"""Reliance portal: what counts as a refused password, what is asked again, what survives a failing month. No network.

    python -m unittest discover tests
"""

import datetime as dt
import os
import sys
import unittest
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import catalog  # noqa: E402,F401 - the loaders import it only when they write
import load_ril_portal  # noqa: E402,F401
import load_ril_rtv  # noqa: E402
import ril_portal_fetch as rpf  # noqa: E402

FORM = '<form name="loginForm" action="/go"><input type="hidden" name="x" value="1"><input name="sap-password"></form>'
DASHBOARD = "<a onclick=\"go('SoaOpenSrcClick')\">Statement of Accounts</a>"
D = dt.date


class Answer:
    def __init__(self, status=200, text="", body=None, location=None):
        self.status_code, self.text, self.body, self.url = status, text, body, rpf.SAP + "/x"
        self.headers = {"Location": location} if location else {}

    def json(self):
        if self.body is None:
            raise ValueError("not json")
        return self.body


HANDOVER = Answer(302, location=rpf.SRM + "/login?sap-params=abc")
TOKEN = Answer(body={"token": "t", "vendorName": "V"})
GATEWAY = Answer(502, body={"param": None, "message": "SAP gateway error: HTTP 502", "messageCode": 502})


def rows(*numbers):
    return Answer(body={"messageCode": 200, "param": {"T_ITEM": [{"MBLNR": n, "MJAHR": "2026", "ZEILE": "1"}
                                                                 for n in numbers]}})


class Case(unittest.TestCase):
    def setUp(self):
        self.sent, self.blocked, self.waits, self.answers = [], [], [], []

        def request(_session, method, url, **kw):
            self.sent.append((method, url, kw))
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        for p in (mock.patch.object(requests.Session, "request", request),
                  mock.patch.object(rpf, "_check_block", lambda u, p: None),
                  mock.patch.object(rpf, "_record_block", lambda u, p, m: self.blocked.append(m)),
                  mock.patch.object(rpf, "logins", lambda env="": [("U1", "pw")]),
                  mock.patch.object(rpf.time, "sleep", self.waits.append)):
            p.start()
            self.addCleanup(p.stop)

    def passwords_sent(self):
        return sum("sap-password" in (kw.get("data") or {}) for _, _, kw in self.sent)

    def portal(self, *then):
        self.answers = [Answer(text=FORM), Answer(text=DASHBOARD), HANDOVER, TOKEN, *then]
        return rpf.Portal("U1", "pw")


class SignIn(Case):
    def after_password(self, answer):
        self.sent.clear()
        self.answers = [Answer(text=FORM), answer]
        with self.assertRaises(Exception) as caught:
            rpf.Portal("U1", "pw")
        self.assertEqual(self.passwords_sent(), 1)
        self.assertFalse(rpf.took_password(None, caught.exception))
        return caught.exception

    def test_refusals_block(self):
        for page in (FORM,
                     FORM + "<p>Password logon no longer possible - too many failed attempts</p>",
                     FORM + "<p>Name or password is incorrect (repeat logon)</p>",
                     "<p>Your password has expired. Choose a new one.</p>"):
            self.blocked.clear()
            self.assertIsInstance(self.after_password(Answer(text=page)), rpf.PasswordRefused, page)
            self.assertEqual(len(self.blocked), 1, page)

    def test_portal_trouble_does_not_block(self):
        for a in (Answer(502, "Bad Gateway"), Answer(503, FORM), Answer(text="<h1>Under maintenance</h1>"),
                  Answer(text=FORM + "The system is currently unavailable"), Answer(text=""),
                  requests.ConnectionError("reset"), requests.ReadTimeout("slow")):
            self.assertNotIsInstance(self.after_password(a), rpf.PasswordRefused)
        self.assertEqual(self.blocked, [])
        self.assertEqual(self.waits, [])

    def test_sign_in_form_is_asked_for_again(self):
        self.answers = [Answer(503), requests.ConnectionError("x"), Answer(text=FORM), Answer(text=DASHBOARD), HANDOVER, TOKEN]
        self.assertEqual(rpf.Portal("U1", "pw").vendor_name, "V")
        self.assertEqual(self.passwords_sent(), 1)

    def test_failed_hand_over_is_after_the_password(self):
        self.answers = [Answer(text=FORM), Answer(text=DASHBOARD), Answer(500)]
        with self.assertRaises(rpf.PortalError) as caught:
            rpf.Portal("U1", "pw")
        self.assertTrue(rpf.took_password(None, caught.exception))


class Reports(Case):
    def test_recovers_after_a_502(self):
        got = self.portal(GATEWAY, rows("1")).rtv(D(2026, 12, 1), D(2026, 12, 5))
        self.assertEqual([r["MBLNR"] for r in got], ["1"])
        self.assertEqual(self.waits, [15])

    def test_other_months_survive_and_are_not_retried(self):
        p, problems = self.portal(GATEWAY, GATEWAY, GATEWAY, rows("2"), GATEWAY), []
        got = p.rtv(D(2026, 10, 20), D(2026, 12, 5), problems=problems)
        self.assertEqual([r["MBLNR"] for r in got], ["2"])
        self.assertEqual(problems, ["RTV report 2026-10-20..2026-10-31: SAP gateway error: HTTP 502",
                                    "RTV report 2026-12-01..2026-12-05: SAP gateway error: HTTP 502"])
        self.assertEqual(self.waits, [15, 45])

    def test_without_problems_it_raises(self):
        with self.assertRaises(rpf.PortalError):
            self.portal(GATEWAY, GATEWAY, GATEWAY).rtv(D(2026, 12, 1), D(2026, 12, 5))

    def test_no_rows(self):
        self.assertEqual(self.portal(Answer(body={"messageCode": 7})).rtv(D(2026, 12, 1), D(2026, 12, 5)), [])

    def test_loader_keeps_rows_and_reason(self):
        self.answers = [Answer(text=FORM), Answer(text=DASHBOARD), HANDOVER, TOKEN, rows("1"), GATEWAY, GATEWAY, GATEWAY]
        got, outcomes = load_ril_rtv.fetch("", D(2026, 11, 20), D(2026, 12, 5))
        self.assertEqual(len(got), 1)
        self.assertEqual(outcomes, {"U1": {"signed_in": True, "refused": False,
                                           "error": "RTV report 2026-12-01..2026-12-05: SAP gateway error: HTTP 502"}})

    def test_advices_outcomes(self):
        ok = {"param": {"T_ITEMS": []}}
        for answers, want in (([Answer(body=ok)], (True, False, None)), ([Answer(500, "x")], (True, False, "HTTP 500"))):
            self.answers, outcomes = [Answer(text=FORM), Answer(text=DASHBOARD), HANDOVER, TOKEN, *answers], {}
            try:
                list(rpf.fetch([("U1", "pw")], D(2026, 12, 1), D(2026, 12, 5), outcomes=outcomes))
            except rpf.PortalError as exc:
                self.assertIn("HTTP 500", str(exc))
            o = outcomes["U1"]
            self.assertEqual((o["signed_in"], o["refused"]), want[:2])
            self.assertTrue(o["error"] is None if want[2] is None else want[2] in o["error"])


if __name__ == "__main__":
    unittest.main()
