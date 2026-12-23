#!/usr/bin/env python3
"""Unit and smoke tests for NumDeck's storage/query layer."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import app


class NumDeckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.sqlite3")
        app.init_db(self.db)
        conn = app.connect(self.db)
        with conn:
            app.upsert_number(
                conn,
                {
                    "id": 100,
                    "phone_number": "+32468832125",
                    "country_code": "+32",
                    "country_name": "Belgium",
                    "country_flag": "BE.png",
                    "status": "Active",
                    "is_new": True,
                    "messages_count": 2,
                    "released_at": "2026-12-22T10:00:00+00:00",
                    "listed_at": "2026-12-22T10:00:00+00:00",
                },
            )
            app.upsert_number(
                conn,
                {
                    "id": 101,
                    "phone_number": "+12267737190",
                    "country_code": "+1",
                    "country_name": "Canada",
                    "country_flag": "CA.png",
                    "status": "Inactive",
                    "is_new": False,
                    "messages_count": 1,
                    "released_at": "2026-12-21T10:00:00+00:00",
                    "listed_at": "2026-12-21T10:00:00+00:00",
                },
            )
            app.upsert_number(
                conn,
                {
                    "id": 102,
                    "phone_number": "+447898125853",
                    "country_code": "+44",
                    "country_name": "United Kingdom",
                    "country_flag": "Uk.png",
                    "status": "Active",
                    "is_new": False,
                    "messages_count": 1,
                    "released_at": "2026-12-20T10:00:00+00:00",
                    "listed_at": "2026-12-20T10:00:00+00:00",
                },
            )
            app.upsert_messages(
                conn,
                100,
                [
                    {
                        "id": "m1",
                        "from_number": "eBay",
                        "to_number": "+32468832125",
                        "body": "eBay: Your security code is 856554. Do not share this code.",
                        "received_at": "2026-12-22T11:00:00+00:00",
                        "channel": "free",
                    },
                    {
                        "id": "m2",
                        "from_number": "Ding",
                        "to_number": "+32468832125",
                        "body": "3253 is uw verificatiecode voor Freebuff.",
                        "received_at": "2026-12-22T10:30:00+00:00",
                        "channel": "free",
                    },
                ],
            )
            app.upsert_messages(
                conn,
                101,
                [
                    {
                        "id": "m3",
                        "from_number": "Bank",
                        "to_number": "+12267737190",
                        "body": "Your OTP is AB12CD. Valid 10 minutes.",
                        "received_at": "2026-12-21T12:00:00+00:00",
                        "channel": "free",
                    }
                ],
            )
            app.upsert_messages(
                conn,
                102,
                [
                    {
                        "id": "m4",
                        "from_number": "Catawiki",
                        "to_number": "+447898125853",
                        "body": "6390 è il tuo codice di verifica per Catawiki.",
                        "received_at": "2026-12-20T12:00:00+00:00",
                        "channel": "free",
                    }
                ],
            )
        conn.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_extract_code(self) -> None:
        cases = {
            "3253 is uw verificatiecode voor Freebuff.": "3253",
            "eBay: Your security code is 856554. Do not share this code.": "856554",
            "Your OTP is AB12CD. Valid 10 minutes.": "AB12CD",
            "Your verification code: 4821": "4821",
            "Your verification code is7278, please do not share it.": "7278",
            "Use 123456 as your code": "123456",
            "Call 12345678901 now": "",
            "No digits here": "",
            "": "",
        }
        for body, expected in cases.items():
            self.assertEqual(app.extract_code(body), expected, body)

    def test_default_active_filter_and_search(self) -> None:
        default = app.query_numbers(self.db, {})
        self.assertEqual(default["total"], 2)
        self.assertEqual({x["id"] for x in default["items"]}, {100, 102})

        all_statuses = app.query_numbers(self.db, {"status": "all"})
        self.assertEqual(all_statuses["total"], 3)

        search_body = app.query_numbers(self.db, {"q": "AB12CD", "status": "all"})
        self.assertEqual([x["id"] for x in search_body["items"]], [101])

        search_code = app.query_numbers(self.db, {"q": "856554"})
        self.assertEqual([x["id"] for x in search_code["items"]], [100])

    def test_sort_last_sms_and_code_filter(self) -> None:
        res = app.query_numbers(
            self.db, {"status": "all", "sort": "last_sms", "per_page": 10}
        )
        self.assertEqual([x["id"] for x in res["items"]], [100, 101, 102])
        self.assertEqual(res["items"][0]["last_message_code"], "856554")

        coded = app.query_numbers(self.db, {"status": "all", "only_code": "1"})
        self.assertEqual(coded["total"], 3)

    def test_country_filter(self) -> None:
        res = app.query_numbers(
            self.db, {"country_code": "+1", "country_name": "Canada", "status": "all"}
        )
        self.assertEqual([x["id"] for x in res["items"]], [101])

    def test_watchlist_unread_flow(self) -> None:
        self.assertTrue(app.watch_add(self.db, 100))
        self.assertFalse(app.watch_add(self.db, 9999))

        conn = app.connect(self.db)
        with conn:
            result = app.upsert_messages(
                conn,
                100,
                [
                    {
                        "id": "m-new",
                        "from_number": "New",
                        "to_number": "+32468832125",
                        "body": "Your login code is 7777",
                        "received_at": "2099-01-01T00:00:00+00:00",
                        "channel": "free",
                    }
                ],
            )
        conn.close()
        self.assertEqual(result["new_count"], 1)
        self.assertEqual(result["watched_new"], 1)

        watched = app.query_numbers(self.db, {"watched_only": "1"})
        self.assertEqual(watched["total"], 1)
        self.assertEqual(watched["items"][0]["unread"], 1)
        self.assertEqual(watched["items"][0]["last_message_code"], "7777")

        self.assertEqual(app.watch_seen(self.db, 100), 1)
        watched = app.query_numbers(self.db, {"watched_only": "1"})
        self.assertEqual(watched["items"][0]["unread"], 0)

        app.watch_remove(self.db, 100)
        self.assertEqual(app.query_numbers(self.db, {"watched_only": "1"})["total"], 0)

    def test_recent_messages_and_exports(self) -> None:
        recent = app.query_recent_messages(self.db, 10, False)
        self.assertEqual([m["id"] for m in recent], ["m1", "m2", "m3", "m4"])
        self.assertEqual(recent[0]["code"], "856554")

        recent_codes = app.query_recent_messages(self.db, 10, True)
        self.assertEqual(len(recent_codes), 4)

        csv_text = app.export_numbers_csv(self.db, {"status": "all"})
        self.assertIn("+32468832125", csv_text)
        self.assertIn("856554", csv_text)
        self.assertEqual(len(csv_text.strip().splitlines()), 4)

        msg_csv = app.export_messages_csv(self.db, 100)
        self.assertIn("m1", msg_csv)
        self.assertIn("856554", msg_csv)

    def test_messages_pagination(self) -> None:
        page = app.query_messages(self.db, 100, 1, 1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["last_page"], 2)
        self.assertEqual(page["items"][0]["id"], "m1")
        self.assertEqual(page["number"]["last_message_code"], "856554")


if __name__ == "__main__":
    unittest.main()
