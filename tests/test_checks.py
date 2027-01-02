"""Run with: python -m unittest discover -s tests

Everything is fake here: portal replies, the clock and the mail server. Any real
HTTP call or SMTP connection fails the test.
"""
import logging
import os
import smtplib
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import alerts
import checker
import main
import web

logging.disable(logging.CRITICAL)


def permit(cid, status="Issued"):
    return {"CaseId": cid, "CaseNumber": f"B-{cid}", "CaseType": "Building", "CaseStatus": status,
            "AddressDisplay": "1 Example St", "ApplyDate": "2026-01-01T00:00:00", "Description": "x"}


class FakeResponse:
    def __init__(self, status=200, data=None):
        self.status_code, self._data = status, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("secret-in-text", response=self)

    def json(self):
        return self._data


def page(permits=(), total_pages=1):
    return FakeResponse(data={"Success": True,
                              "Result": {"EntityResults": list(permits), "TotalPages": total_pages}})


DOWN = FakeResponse(503)


class FakeSMTP:
    sent: list = []
    fail = False
    fail_on_quit = False

    def __init__(self, *a, **k):
        if FakeSMTP.fail:
            raise OSError("mail server down")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *a):
        if FakeSMTP.fail_on_quit and exc_type is None:
            raise smtplib.SMTPResponseException(421, "bye")

    def starttls(self): pass
    def login(self, *a): pass
    def send_message(self, msg): FakeSMTP.sent.append(msg)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "permits.db")
        # replies[term] is a list of pages, one reply each
        self.replies = {}
        self.now = datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc)
        FakeSMTP.sent, FakeSMTP.fail, FakeSMTP.fail_on_quit = [], False, False

        clock = mock.Mock(wraps=datetime)
        clock.now.side_effect = lambda tz=None: self.now
        for p in (
            mock.patch.object(checker, "DB_PATH", self.db),
            mock.patch.object(web, "DB_PATH", self.db),
            mock.patch.object(checker, "_SEED_TERMS", ["solar", "fiber"]),
            mock.patch.object(checker, "datetime", clock),
            mock.patch.object(checker.time, "sleep"),
            mock.patch.object(checker.requests, "post", side_effect=self._post),
            mock.patch.object(alerts.smtplib, "SMTP", FakeSMTP),
            mock.patch.object(alerts.smtplib, "SMTP_SSL", FakeSMTP),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _post(self, url, json, **kw):
        reply = self.replies[json["Keyword"]][json["PageNumber"] - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def start(self, mail=True):
        checker.init_db()
        if mail:
            alerts.save_smtp_settings(host="smtp.test", from_addr="a@example.com",
                                      to_addr="b@example.com", enabled=1)

    def up(self):
        self.replies = {"solar": [page()], "fiber": [page()]}

    def down(self):
        self.replies = {"solar": [DOWN], "fiber": [DOWN]}

    def at(self, day, hour=8):
        self.now = datetime(2026, 3, day, hour, 0, tzinfo=timezone.utc)

    def daily(self, day):
        self.at(day)
        main._daily_check()

    def restart(self, day, hour):
        self.at(day, hour)
        checker.init_db()
        main._safe_check()

    def subjects(self):
        return [m["Subject"] for m in FakeSMTP.sent]

    def rows(self, sql="SELECT * FROM runs ORDER BY id"):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql)]
        finally:
            conn.close()


OUTAGE = "Gilroy permits: the daily check is not working"
RECOVERED = "Gilroy permits: working again"


class OutcomeTests(Base):
    def setUp(self):
        super().setUp()
        self.start()

    def html(self):
        return web.app.test_client().get("/").get_data(as_text=True)

    def test_full_success(self):
        self.replies = {"solar": [page([permit("1")], 2), page([permit("2")], 2)],
                        "fiber": [page([permit("3")])]}
        run = checker.run_check()
        self.assertEqual((run["status"], run["new_found"], run["error"], run["missed_terms"]),
                         ("ok", 3, None, []))
        self.assertEqual(self.rows()[0]["status"], "ok")
        self.assertIn("2026-03-01 08:00 UTC &mdash; 3 new", self.html())
        self.assertNotIn('role="alert"', self.html())

    def test_one_term_failing(self):
        self.replies = {"solar": [DOWN], "fiber": [page([permit("3")])]}
        run = checker.run_check()
        self.assertEqual((run["status"], run["new_found"], run["missed_terms"]),
                         ("partial", 1, ["solar"]))
        self.assertEqual(run["error"], "solar: the city site answered with error 503")
        self.assertIn("only partly worked", self.html())
        self.assertIn("fully read: <strong>solar</strong>", self.html())

    def test_later_page_failing_keeps_earlier_pages(self):
        self.replies = {"solar": [page([permit("1")], 3), requests.Timeout("x")], "fiber": [page()]}
        run = checker.run_check()
        self.assertEqual((run["status"], run["new_found"], run["missed_terms"]),
                         ("partial", 1, ["solar"]))
        self.assertIn("stopped at page 2 of 3", run["error"])
        self.assertEqual(len(self.rows("SELECT * FROM permits")), 1)

    def test_everything_failing(self):
        self.replies = {"solar": [requests.ConnectionError("http://user:hunter2@proxy")],
                        "fiber": [DOWN]}
        run = checker.run_check()
        self.assertEqual((run["status"], run["missed_terms"]), ("failed", ["solar", "fiber"]))
        self.assertNotIn("hunter2", run["error"])
        self.assertNotIn("secret-in-text", run["error"])
        self.assertIn("The last check failed.", self.html())
        self.assertNotIn("0 new", self.html())

    def test_error_inside_http_200_is_a_failure(self):
        for data in ({"Success": False, "Result": {"EntityResults": []}},
                     {"Success": True, "Result": None}, []):
            with self.subTest(data=data):
                self.replies = {t: [FakeResponse(data=data)] for t in ("solar", "fiber")}
                self.assertEqual(checker.run_check()["status"], "failed")

    def test_escaping_exception_is_recorded_and_keeps_data_and_digest(self):
        self.replies = {"solar": [page([permit("1")])], "fiber": [page()]}
        checker.run_check()
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE permits SET favorite = 1")
        conn.commit()
        conn.close()
        # Second run: the favourite changes, one permit is new, then page 2 blows up
        self.replies = {"solar": [page([permit("1", "Final"), permit("2")], 2),
                                  page(["not a permit"], 2)], "fiber": [page()]}
        run = checker.run_check()
        self.assertEqual((run["status"], run["new_found"], run["missed_terms"]),
                         ("failed", 1, ["solar", "fiber"]))
        self.assertEqual(self.rows()[-1]["status"], "failed")
        self.assertEqual(len(self.rows("SELECT * FROM permits")), 2)
        self.assertEqual(self.subjects(), ["Gilroy permits: 1 favorite(s) updated"])

    def test_run_now_and_stats_report_failure(self):
        self.down()
        client = web.app.test_client()
        body = client.post("/api/run-check").get_json()
        self.assertEqual((body["status"], body["summary"]), ("failed", "failed"))
        self.assertEqual(body["missed_terms"], ["solar", "fiber"])
        stats = client.get("/api/stats.json").get_json()
        self.assertEqual(stats["last_run"], "2026-03-01T08:00:00Z")
        self.assertEqual(stats["last_run_status"], "failed")

    def test_never_run(self):
        self.assertIn("Last check: never", self.html())


class EmailTests(Base):
    def setUp(self):
        super().setUp()
        self.start()
        self.up()
        self.daily(1)

    def test_two_bad_days_one_email_then_one_recovery(self):
        self.down()
        self.daily(2)
        self.assertEqual(self.subjects(), [])
        self.daily(3)
        self.assertEqual(self.subjects(), [OUTAGE])
        body = FakeSMTP.sent[0].get_body(("html",)).get_content()
        for text in ("2026-03-02 or 2026-03-03", "solar, fiber", "error 503", "2026-03-01 08:00 UTC"):
            self.assertIn(text, body)
        for day in (4, 5, 6):
            self.daily(day)
        self.assertEqual(self.subjects(), [OUTAGE])
        self.up()
        for day in (7, 8):
            self.daily(day)
        self.assertEqual(self.subjects(), [OUTAGE, RECOVERED])
        # A later outage is reported again
        self.down()
        for day in (9, 10, 11):
            self.daily(day)
        self.assertEqual(self.subjects(), [OUTAGE, RECOVERED, OUTAGE])

    def test_partial_days_count_as_bad(self):
        self.replies = {"solar": [DOWN], "fiber": [page()]}
        self.daily(2)
        self.daily(3)
        self.assertEqual(self.subjects(), [OUTAGE])

    def test_one_bad_day_is_silent(self):
        self.down()
        self.daily(2)
        self.up()
        self.daily(3)
        self.assertEqual(self.subjects(), [])

    def test_several_runs_in_one_day(self):
        # Many failures on one day are still one bad day
        self.down()
        self.daily(2)
        for hour in (9, 10, 11):
            self.restart(2, hour)
        self.assertEqual(self.subjects(), [])
        # One good run makes day 3 good although its daily check fails
        self.up()
        self.restart(3, 2)
        self.down()
        self.daily(3)
        self.daily(4)
        self.assertEqual(self.subjects(), [])
        self.daily(5)
        self.assertEqual(self.subjects(), [OUTAGE])

    def test_restart_and_manual_run_never_send(self):
        client = web.app.test_client()
        self.down()
        self.daily(2)
        self.restart(3, 6)
        client.post("/api/run-check")
        self.assertEqual(self.subjects(), [])
        self.daily(3)
        self.restart(3, 9)
        client.post("/api/run-check")
        self.assertEqual(self.subjects(), [OUTAGE])
        self.up()
        self.restart(4, 6)
        client.post("/api/run-check")
        self.assertEqual(self.subjects(), [OUTAGE])
        self.daily(4)
        self.restart(4, 9)
        self.assertEqual(self.subjects(), [OUTAGE, RECOVERED])

    def test_day_without_any_check_counts_as_bad(self):
        self.down()
        self.daily(3)  # nothing ran on day 2
        self.assertEqual(self.subjects(), [OUTAGE])

    def test_mail_failure_does_not_break_the_check_and_is_retried(self):
        self.down()
        self.daily(2)
        FakeSMTP.fail = True
        self.daily(3)
        self.assertEqual(self.rows()[-1]["status"], "failed")
        FakeSMTP.fail = False
        self.daily(4)
        self.daily(5)
        self.assertEqual(self.subjects(), [OUTAGE])
        self.up()
        FakeSMTP.fail = True
        self.daily(6)
        self.assertEqual(self.rows()[-1]["status"], "ok")
        FakeSMTP.fail = False
        self.daily(7)
        self.daily(8)
        self.assertEqual(self.subjects(), [OUTAGE, RECOVERED])

    def test_error_after_delivery_does_not_repeat(self):
        FakeSMTP.fail_on_quit = True
        self.down()
        for day in (2, 3, 4):
            self.daily(day)
        self.assertEqual(self.subjects(), [OUTAGE])

    def test_mail_off(self):
        alerts.save_smtp_settings(enabled=0)
        self.down()
        self.daily(2)
        self.daily(3)
        self.up()
        self.daily(4)
        alerts.save_smtp_settings(enabled=1)
        self.daily(5)
        self.assertEqual(self.subjects(), [])  # no "working again" without an outage email


class NewInstallTests(Base):
    def test_first_day_failing_is_silent(self):
        self.start()
        self.down()
        self.daily(1)
        self.assertEqual(self.subjects(), [])


class SchedulerTests(Base):
    def test_start_just_before_check_time_still_runs_the_daily_check(self):
        calls = []

        class Stop(Exception):
            pass

        main.schedule.clear()
        self.addCleanup(main.schedule.clear)
        with mock.patch.object(main, "_safe_check", side_effect=lambda: calls.append(
                len(main.schedule.get_jobs()))), \
                mock.patch.object(main.schedule, "run_pending", side_effect=Stop):
            with self.assertRaises(Stop):
                main._scheduler()
        self.assertEqual(calls, [1])  # already scheduled when the initial check starts


class MigrationTests(Base):
    def test_old_database(self):
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE permits (case_id TEXT PRIMARY KEY, case_number TEXT, case_type TEXT,
                status TEXT, address TEXT, apply_date TEXT, issue_date TEXT, description TEXT,
                keyword TEXT, first_seen TEXT, lat REAL, lng REAL);
            CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, ran_at TEXT NOT NULL,
                new_found INTEGER NOT NULL DEFAULT 0);
            INSERT INTO permits (case_id, keyword) VALUES ('old', 'solar');
            INSERT INTO runs (ran_at, new_found) VALUES ('2026-02-27T08:00:00Z', 4),
                                                        ('2026-02-28T08:00:00Z', 0);
        """)
        conn.close()
        self.start()
        checker.init_db()  # a second start changes nothing
        rows = self.rows()
        self.assertEqual([(r["new_found"], r["status"], r["error"]) for r in rows],
                         [(4, "unknown", None), (0, "unknown", None)])
        self.assertEqual(len(self.rows("SELECT * FROM permits")), 1)
        page_html = web.app.test_client().get("/").get_data(as_text=True)
        self.assertIn("not known whether", page_html)
        self.assertNotIn('role="alert"', page_html)

        # Old rows are not bad days: the first email needs two recorded bad days
        self.down()
        self.daily(1)
        self.assertEqual(self.subjects(), [])
        self.daily(2)
        self.assertEqual(self.subjects(), [OUTAGE])

        # The previous version can still write to the migrated table
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO runs (ran_at, new_found) VALUES ('2026-03-03T08:00:00Z', 1)")
        conn.commit()
        conn.close()
        self.assertEqual(self.rows()[-1]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
