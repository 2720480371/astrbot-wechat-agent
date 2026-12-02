from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import closing
from pathlib import Path

NATIVE_DATA = Path(__file__).resolve().parents[1]
if str(NATIVE_DATA) not in sys.path:
    sys.path.insert(0, str(NATIVE_DATA))

import relay
import payment_source
from message_store import DatabaseKeyMissing, MessageStore
from payment_source import (
    PaymentCursorError,
    PaymentRequestError,
    PaymentRolloverError,
    PaymentSchemaError,
)

SELF_USERNAME = "wxid_self"
SOURCE_A = "gh_example_source_a"
SOURCE_B = "gh_example_source_b"
NOTIFY_SOURCE = "notifymessage"
OTHER_USERNAME = "gh_example_unrelated"
MESSAGE_DB = "message/message_0.db"
BIZ_DB = "message/biz_message_3.db"


def message_table(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def source_key(relative: str, username: str) -> str:
    return f"{relative}:{message_table(username)}"


class PaymentSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        sources = (SOURCE_A, SOURCE_B, NOTIFY_SOURCE)
        tables = {name: message_table(name) for name in sources}
        patcher = mock.patch.multiple(payment_source, PAYMENT_SOURCES=sources,
            _SOURCE_TABLES=tables, _SOURCE_BY_TABLE={table: name for name, table in tables.items()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / f"{SELF_USERNAME}_7127" / "db_storage"
        (self.root / "message").mkdir(parents=True)
        self._create_message_db()
        self._create_biz_db()
        self.store = MessageStore(
            self.root,
            SELF_USERNAME,
            {MESSAGE_DB: object(), BIZ_DB: object()},
            snapshot_reader=self._open_plain_snapshot,
        )

    @staticmethod
    def _open_plain_snapshot(path: Path, _key: object) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)

    @staticmethod
    def _schema(table: str) -> str:
        return f"""CREATE TABLE "{table}"(
            local_id INTEGER, server_id INTEGER, local_type INTEGER,
            sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
            status INTEGER, message_content BLOB, compress_content BLOB,
            WCDB_CT_message_content INTEGER
        )"""

    @staticmethod
    def _message_xml(number: int) -> str:
        return (
            "<msg><appmsg><title>支付通知</title>"
            f"<des>订单 {number}</des></appmsg></msg>"
        )

    def _create_message_db(self) -> None:
        source_table = message_table(SOURCE_A)
        other_table = message_table(OTHER_USERNAME)
        connection = sqlite3.connect(self.root / MESSAGE_DB)
        try:
            connection.execute(
                "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)"
            )
            connection.executemany(
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, 0)",
                [
                    (1, SELF_USERNAME),
                    (2, SOURCE_A),
                    (3, OTHER_USERNAME),
                ],
            )
            connection.execute(self._schema(source_table))
            connection.executemany(
                f'''INSERT INTO "{source_table}" VALUES
                    (?, ?, 49, ?, 2, ?, 2, ?, NULL, 0)''',
                [
                    (
                        number,
                        1000 + number,
                        number,
                        1700000000 + number,
                        self._message_xml(number),
                    )
                    for number in range(1, 106)
                ],
            )
            connection.execute(self._schema(other_table))
            connection.execute(
                f'''INSERT INTO "{other_table}" VALUES
                    (1, 9999, 49, 9999, 3, 1700009999, 2,
                     '<msg><appmsg><title>private</title></appmsg></msg>',
                     NULL, 0)'''
            )
            connection.commit()
        finally:
            connection.close()

    def _create_biz_db(self) -> None:
        source_b_table = message_table(SOURCE_B)
        notify_table = message_table(NOTIFY_SOURCE)
        connection = sqlite3.connect(self.root / BIZ_DB)
        try:
            connection.execute(
                "CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER)"
            )
            connection.executemany(
                "INSERT INTO Name2Id(rowid, user_name, is_session) VALUES (?, ?, 0)",
                [
                    (1, SELF_USERNAME),
                    (2, SOURCE_B),
                    (3, NOTIFY_SOURCE),
                ],
            )
            connection.execute(self._schema(source_b_table))
            connection.execute(
                f'''INSERT INTO "{source_b_table}" VALUES
                    (2, 2002, 49, 42, 2, 1700000042, 2,
                     '<msg><appmsg><title>到账</title><des>42.00</des></appmsg></msg>',
                     NULL, 0)'''
            )
            connection.execute(self._schema(notify_table))
            connection.execute(
                f'''INSERT INTO "{notify_table}" VALUES
                    (1, 3001, 49, 7, 3, 1700000007, 2,
                     '<msg><appmsg><title>系统通知</title></appmsg></msg>',
                     NULL, 0)'''
            )
            connection.commit()
        finally:
            connection.close()

    def _insert_source_b_message(self, number: int) -> None:
        connection = sqlite3.connect(self.root / BIZ_DB)
        try:
            connection.execute(
                f'''INSERT INTO "{message_table(SOURCE_B)}" VALUES
                    (?, ?, 49, ?, 2, ?, 2, ?, NULL, 0)''',
                (
                    number,
                    2000 + number,
                    number,
                    1700000000 + number,
                    self._message_xml(number),
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def _source_map(self, result: dict) -> dict[str, dict]:
        return {source["key"]: source for source in result["sources"]}

    def test_incremental_cursor_keeps_sort_sequence_and_local_id_distinct(self) -> None:
        baseline = self.store.payment_messages()
        cursors = {source["key"]: source["cursor"] for source in baseline["sources"]}
        with closing(sqlite3.connect(self.root / BIZ_DB)) as connection, connection:
            connection.execute(
                f'''INSERT INTO "{message_table(SOURCE_B)}" VALUES
                    (3, 2003, 49, 42, 2, 1700000042, 2, ?, NULL, 0)''',
                (self._message_xml(3),),
            )
        result = self._source_map(self.store.payment_messages(cursors))
        source = result[source_key(BIZ_DB, SOURCE_B)]
        self.assertEqual([row["local_id"] for row in source["messages"]], [3])
        self.assertEqual(source["cursor"], [42, 3, 2])

    def test_initial_baseline_then_incremental_overflow_and_restart(self) -> None:
        baseline = self.store.payment_messages()
        self.assertEqual(baseline["account"], SELF_USERNAME)
        self.assertIs(baseline["available"], True)
        key_a = source_key(MESSAGE_DB, SOURCE_A)
        key_b = source_key(BIZ_DB, SOURCE_B)
        key_notify = source_key(BIZ_DB, NOTIFY_SOURCE)
        self.assertEqual(set(self._source_map(baseline)), {key_a, key_b, key_notify})
        self.assertTrue(all(not source["messages"] for source in baseline["sources"]))
        self.assertEqual(self._source_map(baseline)[key_a]["cursor"], [105, 105, 105])

        first = self.store.payment_messages({key_a: [0, 0, 0]}, limit=100)
        source_a = self._source_map(first)[key_a]
        self.assertEqual(len(source_a["messages"]), 100)
        self.assertEqual(source_a["messages"][0]["local_id"], 1)
        self.assertEqual(source_a["messages"][-1]["local_id"], 100)
        self.assertEqual(source_a["cursor"], [100, 100, 100])

        restarted = self.store.payment_messages(
            {key_a: source_a["cursor"]},
            limit=100,
        )
        source_a = self._source_map(restarted)[key_a]
        self.assertEqual(
            [message["local_id"] for message in source_a["messages"]],
            [101, 102, 103, 104, 105],
        )
        self.assertEqual(source_a["cursor"], [105, 105, 105])

        empty = self.store.payment_messages(
            {key_a: source_a["cursor"]},
            limit=100,
        )
        source_a = self._source_map(empty)[key_a]
        self.assertEqual(source_a["messages"], [])
        self.assertEqual(source_a["cursor"], [105, 105, 105])

    def test_new_source_skips_history_and_other_chat_is_excluded(self) -> None:
        baseline = self.store.payment_messages()
        key_a = source_key(MESSAGE_DB, SOURCE_A)
        key_b = source_key(BIZ_DB, SOURCE_B)
        key_notify = source_key(BIZ_DB, NOTIFY_SOURCE)
        self._insert_source_b_message(43)

        result = self.store.payment_messages(
            {key_a: self._source_map(baseline)[key_a]["cursor"]}
        )
        sources = self._source_map(result)
        self.assertEqual(set(sources), {key_a, key_b, key_notify})
        self.assertEqual(sources[key_b]["messages"], [])
        self.assertEqual(sources[key_b]["cursor"], [43, 43, 2])
        self.assertNotIn(source_key(MESSAGE_DB, OTHER_USERNAME), sources)
        serialized = str(result)
        self.assertNotIn("private", serialized)

    def test_raw_incoming_xml_identity_and_session(self) -> None:
        key_b = source_key(BIZ_DB, SOURCE_B)
        result = self.store.payment_messages({key_b: [0, 0, 0]})
        message = self._source_map(result)[key_b]["messages"][0]
        self.assertEqual(
            message["xml"],
            "<msg><appmsg><title>到账</title><des>42.00</des></appmsg></msg>",
        )
        self.assertEqual(message["sender"], SOURCE_B)
        self.assertEqual(message["direction"], "incoming")
        self.assertEqual(message["session"], SOURCE_B)
        self.assertEqual(message["source_db"], BIZ_DB)
        self.assertEqual(message["id"], "2002")

    def test_relay_validates_and_dispatches_payment_messages(self) -> None:
        key_b = source_key(BIZ_DB, SOURCE_B)
        response = relay.request_response(
            self.store,
            json.dumps(
                {
                    "method": "payment_messages",
                    "cursors": {key_b: [0, 0, 0]},
                    "limit": 1,
                }
            ).encode("utf-8"),
        )
        self.assertIs(response["ok"], True)
        self.assertEqual(
            self._source_map(response["result"])[key_b]["messages"][0]["sender"],
            SOURCE_B,
        )
        invalid = relay.request_response(
            self.store,
            json.dumps(
                {
                    "method": "payment_messages",
                    "cursors": {key_b: [True, 0, 0]},
                }
            ).encode("utf-8"),
        )
        self.assertIs(invalid["ok"], False)
        self.assertEqual(invalid["error"], "InvalidCursor")

    def test_regression_and_invalid_cursor_or_limit_are_explicit(self) -> None:
        key_a = source_key(MESSAGE_DB, SOURCE_A)
        with self.assertRaises(PaymentRolloverError):
            self.store.payment_messages({key_a: [999, 999, 999]})
        for cursor in (
            [True, 1, 1],
            [-1, 1, 1],
            [1, 1],
            [1, 1, 1 << 63],
        ):
            with self.subTest(cursor=cursor), self.assertRaises(PaymentCursorError):
                self.store.payment_messages({key_a: cursor})
        with self.assertRaises(PaymentCursorError):
            self.store.payment_messages({"message/message_0.db:Bogus": [0, 0, 0]})
        with self.assertRaises(PaymentRequestError):
            self.store.payment_messages(limit=101)

    def test_available_false_without_fixed_source_tables(self) -> None:
        other = MessageStore(
            self.root,
            SELF_USERNAME,
            {MESSAGE_DB: object()},
            snapshot_reader=self._open_plain_snapshot,
        )
        connection = sqlite3.connect(self.root / MESSAGE_DB)
        try:
            connection.execute(f'DROP TABLE "{message_table(SOURCE_A)}"')
            connection.commit()
        finally:
            connection.close()
        (self.root / BIZ_DB).unlink()
        result = other.payment_messages()
        self.assertIs(result["available"], False)
        self.assertEqual(result["sources"], [])

    def test_missing_key_and_unsupported_schema_are_not_hidden(self) -> None:
        missing_key = MessageStore(
            self.root,
            SELF_USERNAME,
            {},
            snapshot_reader=self._open_plain_snapshot,
        )
        with self.assertRaises(DatabaseKeyMissing):
            missing_key.payment_messages()

        connection = sqlite3.connect(self.root / MESSAGE_DB)
        try:
            connection.execute(f'DROP TABLE "{message_table(SOURCE_A)}"')
            connection.execute(
                f'''CREATE TABLE "{message_table(SOURCE_A)}"(
                    local_id INTEGER, server_id INTEGER, sort_seq INTEGER,
                    real_sender_id INTEGER, create_time INTEGER,
                    message_content BLOB, compress_content BLOB
                )'''
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(PaymentSchemaError):
            self.store.payment_messages()


if __name__ == "__main__":
    unittest.main()
