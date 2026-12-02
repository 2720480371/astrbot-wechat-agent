from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

try:
    import zstandard
except ImportError:
    zstandard = None

NATIVE_DATA = Path(__file__).resolve().parents[1]
if str(NATIVE_DATA) not in sys.path:
    sys.path.insert(0, str(NATIVE_DATA))

import message_store
from message_store import (
    CompressionLimitExceeded,
    CompressionUnavailable,
    MAX_DECOMPRESSED_BYTES,
    MessageStore,
    SelfUsernameMismatch,
    TargetAmbiguous,
    UnsupportedCompression,
    ZSTD_MAGIC,
    _decode_text_message,
    _sanitize_text,
    _zstd_decompress,
)
import relay


SELF_USERNAME = "wxid_self"
TARGET_USERNAME = "wxid_friend"
TARGET_NAME = "示例联系人"
SNS_SIGNED_TID = -3386435188850478499
SNS_UNSIGNED_TID = "15060308884859073117"
SNS_CONTENT = (
    "<SnsDataItem>"
    "<TimelineObject>"
    f"<id>{SNS_UNSIGNED_TID}</id>"
    "<username>wxid_friend</username>"
    "<createTime>1700000004</createTime>"
    "<contentDesc>朋友圈正文</contentDesc>"
    "</TimelineObject>"
    "<LocalExtraInfo>"
    "<like_flag>1</like_flag>"
    "<like_user_list>"
    "<like_user>"
    "<username>wxid_self</username>"
    "<nickname>自己</nickname>"
    "<type>2</type>"
    "<create_time>1700000010</create_time>"
    "<is_local_added>1</is_local_added>"
    "<comment_id>0</comment_id>"
    "<comment_64id>0</comment_64id>"
    "<b_deleted>0</b_deleted>"
    "</like_user>"
    "</like_user_list>"
    "<user_comment>"
    "<comment_user_list>"
    "<comment>"
    "<username>wxid_friend</username>"
    "<nickname>目标昵称</nickname>"
    "<type>1</type>"
    "<create_time>1700000011</create_time>"
    "<is_local_added>0</is_local_added>"
    "<comment_id>23</comment_id>"
    "<comment_64id>2300000000000000001</comment_64id>"
    "<b_deleted>0</b_deleted>"
    "<content>评论正文</content>"
    "<comment_content>评论正文</comment_content>"
    "</comment>"
    "</comment_user_list>"
    "<username>wxid_unrelated</username>"
    "</user_comment>"
    "</LocalExtraInfo>"
    "</SnsDataItem>"
)


def _message_table(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


class MessageStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        account = Path(self.temporary.name) / f"{SELF_USERNAME}_7127"
        self.root = account / "db_storage"
        for relative in ("contact", "session", "message", "sns"):
            (self.root / relative).mkdir(parents=True, exist_ok=True)
        self._create_contact_db()
        self._create_session_db()
        self._create_message_db()
        self._create_sns_db()
        self.store = MessageStore(
            self.root,
            SELF_USERNAME,
            {
                "contact/contact.db": object(),
                "session/session.db": object(),
                "message/message_0.db": object(),
                "sns/sns.db": object(),
            },
            snapshot_reader=self._open_plain_snapshot,
        )

    @staticmethod
    def _open_plain_snapshot(path: Path, _key: object) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)

    def _execute(self, relative: str, statements: list[str]) -> None:
        connection = sqlite3.connect(self.root / relative)
        try:
            connection.executescript(
                ";\n".join(statement.rstrip(";") for statement in statements)
            )
            connection.commit()
        finally:
            connection.close()

    def _create_contact_db(self) -> None:
        self._execute(
            "contact/contact.db",
            [
                """CREATE TABLE contact(
                       username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, alias TEXT
                   )""",
                f"""INSERT INTO contact VALUES
                   ('wxid_self', '自己', '', 'self'),
                   ('wxid_friend', '目标昵称', '{TARGET_NAME}', 'target'),
                   ('wxid_duplicate_a', '同名', '', ''),
                   ('wxid_duplicate_b', '另一人', '同名', ''),
                   ('group_room@chatroom', '测试群', '测试群', '')""",
            ],
        )

    def _create_session_db(self) -> None:
        self._execute(
            "session/session.db",
            [
                """CREATE TABLE SessionTable(
                       username TEXT, summary TEXT, unread_count INTEGER,
                       last_timestamp INTEGER, last_msg_locald_id INTEGER,
                       last_msg_sender INTEGER
                   )""",
                """INSERT INTO SessionTable VALUES
                   ('wxid_friend', '最后一条', 2, 1700000000, 3, 2),
                   ('group_room@chatroom', '群消息', 1, 1700000001, 1, 4)""",
            ],
        )

    def _create_message_db(self) -> None:
        target_table = _message_table(TARGET_USERNAME)
        group_table = _message_table("group_room@chatroom")
        self._execute(
            "message/message_0.db",
            [
                "CREATE TABLE Name2Id("
                "user_name TEXT PRIMARY KEY, is_session INTEGER)",
                """INSERT INTO Name2Id(rowid, user_name, is_session) VALUES
                   (1, 'wxid_self', 0),
                   (2, 'wxid_friend', 0),
                   (3, 'group_room@chatroom', 1),
                   (4, 'wxid_member', 0)""",
                f"""CREATE TABLE "{target_table}"(
                    local_id INTEGER, server_id INTEGER, local_type INTEGER,
                    sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                    status INTEGER, message_content BLOB, compress_content BLOB,
                    WCDB_CT_message_content INTEGER
                )""",
                f"""INSERT INTO "{target_table}" VALUES
                   (1, 100, 1, 10, 2, 1700000000, 2, '重复正文', NULL, 0),
                   (2, 0, 1, 11, 1, 1700000001, 2, '重复正文', NULL, 0),
                   (3, 101, 0x100000003, 12, 2, 1700000002, 2, NULL, NULL, 0)""",
                f"""CREATE TABLE "{group_table}"(
                    local_id INTEGER, server_id INTEGER, local_type INTEGER,
                    sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                    status INTEGER, message_content BLOB, compress_content BLOB,
                    WCDB_CT_message_content INTEGER
                )""",
                f"""INSERT INTO "{group_table}" VALUES
                   (9, -1, 1, 20, 4, 1700000003, 2,
                    'wxid_member:
群消息正文', NULL, 0)""",
            ],
        )

    def _create_sns_db(self) -> None:
        self._execute(
            "sns/sns.db",
            [
                """CREATE TABLE SnsTimeLine(
                       tid INTEGER, user_name TEXT, content TEXT, pack_info_buf BLOB
                   )""",
                f"""INSERT INTO SnsTimeLine VALUES
                   ({SNS_SIGNED_TID}, 'wxid_friend', '{SNS_CONTENT}', X'00')""",
                """CREATE TABLE SnsErrorMessage(
                       local_id INTEGER, error_type INTEGER, creat_time INTEGER,
                       tid INTEGER, packed_info_data TEXT
                   )""",
                """INSERT INTO SnsErrorMessage VALUES
                   (9, 17, 1700000005, -3386435188850478499,
                    CAST(X'80FF00' AS TEXT))""",
            ],
        )

    def _insert_stored_message(
        self,
        *,
        local_id: int,
        local_type: int,
        sort_seq: int,
        message_content: str | bytes,
        compression_type: int,
    ) -> None:
        connection = sqlite3.connect(self.root / "message/message_0.db")
        try:
            connection.execute(
                f'''INSERT INTO "{_message_table(TARGET_USERNAME)}" VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    local_id,
                    local_id,
                    local_type,
                    sort_seq,
                    2,
                    1700000010 + local_id,
                    2,
                    message_content,
                    None,
                    compression_type,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def test_schema_mapping_direction_duplicates_and_stable_order(self) -> None:
        result = self.store.messages(TARGET_NAME, 100)

        self.assertEqual(result["target"], TARGET_NAME)
        self.assertEqual(result["username"], TARGET_USERNAME)
        self.assertEqual(result["self_username"], SELF_USERNAME)
        self.assertEqual(
            result["resolve"],
            {"username": TARGET_USERNAME, "display_name": TARGET_NAME},
        )
        self.assertEqual([item["local_id"] for item in result["messages"]], [1, 2, 3])
        self.assertEqual(
            [item["direction"] for item in result["messages"]],
            ["incoming", "outgoing", "incoming"],
        )
        self.assertEqual(
            [item["text"] for item in result["messages"]],
            ["重复正文", "重复正文", None],
        )
        self.assertEqual(result["messages"][0]["id"], "100")
        self.assertEqual(
            result["messages"][1]["id"],
            f"message/message_0.db:{_message_table(TARGET_USERNAME)}:2",
        )
        self.assertEqual(result["messages"][2]["type"], 3)
        self.assertNotIn("app_message", result["messages"][0])
        self.assertNotIn("metadata", result["messages"][2])

    def test_compressed_app_message_exposes_title_and_description_only(self) -> None:
        app_xml = (
            "<msg><appmsg>"
            "<type>57</type>"
            "<title>微信安全提醒</title>"
            "<des>新设备首次登录24小时内发表朋友圈或评论暂不可用。</des>"
            "<url>https://example.invalid/private</url>"
            "<token>secret-token</token>"
            "</appmsg></msg>"
        )
        self._insert_stored_message(
            local_id=4,
            local_type=49,
            sort_seq=13,
            message_content=ZSTD_MAGIC + b"compressed-frame",
            compression_type=4,
        )

        with mock.patch.object(
            message_store,
            "_zstd_decompress",
            return_value=app_xml.encode("utf-8"),
        ):
            message = self.store.messages(TARGET_NAME, 100)["messages"][-1]

        self.assertEqual(message["type"], 49)
        self.assertEqual(message["direction"], "incoming")
        self.assertEqual(
            message["text"],
            "微信安全提醒\n新设备首次登录24小时内发表朋友圈或评论暂不可用。",
        )
        self.assertEqual(
            message["app_message"],
            {
                "type": 57,
                "title": "微信安全提醒",
                "description": "新设备首次登录24小时内发表朋友圈或评论暂不可用。",
            },
        )
        serialized = json.dumps(message, ensure_ascii=False)
        self.assertNotIn("<appmsg", serialized)
        self.assertNotIn("https://example.invalid/private", serialized)
        self.assertNotIn("secret-token", serialized)

    def test_app_message_duplicate_title_and_description_are_not_repeated(self) -> None:
        app_xml = (
            "<appmsg><type>57</type><title>微信安全提醒</title>"
            "<des>微信安全提醒</des></appmsg>"
        )
        self._insert_stored_message(
            local_id=5,
            local_type=49,
            sort_seq=14,
            message_content=app_xml,
            compression_type=0,
        )

        message = self.store.messages(TARGET_NAME, 100)["messages"][-1]
        self.assertEqual(message["text"], "微信安全提醒")

    def test_malformed_app_message_reports_parse_error_without_raw_xml(self) -> None:
        malformed = "<appmsg><title>微信安全提醒"
        self._insert_stored_message(
            local_id=6,
            local_type=49,
            sort_seq=15,
            message_content=malformed,
            compression_type=0,
        )

        message = self.store.messages(TARGET_NAME, 100)["messages"][-1]
        self.assertIsNone(message["text"])
        self.assertEqual(
            message["metadata"],
            {"parse_error": "invalid_appmsg_xml"},
        )
        self.assertNotIn("app_message", message)
        self.assertNotIn(malformed, json.dumps(message, ensure_ascii=False))

    def test_image_message_extracts_safe_dimensions_and_strips_aeskey(self) -> None:
        img_xml = (
            '<msg><img aeskey="super-secret-aes-key" '
            'cdnimgurl="https://cdn.example.com/secret" '
            'cdnbigimgwidth="1440" cdnbigimgheight="900" '
            'hdlength="204800" md5="0123456789ABCDEF0123456789ABCDEF" /></msg>'
        )
        self._insert_stored_message(
            local_id=7,
            local_type=3,
            sort_seq=16,
            message_content=img_xml,
            compression_type=0,
        )
        message = self.store.messages(TARGET_NAME, 100)["messages"][-1]
        self.assertEqual(message["type"], 3)
        self.assertEqual(
            message["image"],
            {
                "length": 204800,
                "width": 1440,
                "height": 900,
                "md5": "0123456789abcdef0123456789abcdef",
            },
        )
        serialized = json.dumps(message, ensure_ascii=False)
        self.assertNotIn("super-secret-aes-key", serialized)
        self.assertNotIn("cdn.example.com", serialized)

    def test_group_prefix_is_removed_only_with_mapped_sender(self) -> None:
        result = self.store.messages("测试群", 100)
        item = result["messages"][0]
        self.assertEqual(item["sender"], "wxid_member")
        self.assertEqual(item["text"], "群消息正文")
        self.assertEqual(item["direction"], "incoming")

    def test_ambiguous_name_is_rejected_but_exact_username_wins(self) -> None:
        with self.assertRaises(TargetAmbiguous):
            self.store.messages("同名", 100)
        resolved = self.store.resolve("wxid_duplicate_a")
        self.assertEqual(resolved["username"], "wxid_duplicate_a")

    def test_wrong_self_username_is_rejected(self) -> None:
        with self.assertRaises(SelfUsernameMismatch):
            MessageStore(
                self.root,
                "wxid_wrong",
                {},
                snapshot_reader=self._open_plain_snapshot,
            )

    def test_contacts_and_sessions_are_target_scoped(self) -> None:
        contacts = self.store.contacts(TARGET_NAME, 100)
        sessions = self.store.sessions(TARGET_NAME, 100)
        self.assertEqual(contacts["contacts"][0]["username"], TARGET_USERNAME)
        self.assertEqual(sessions["sessions"][0]["summary"], "最后一条")

    def test_sns_data_item_moments_include_true_tid_and_local_interactions(self) -> None:
        moment = self.store.moments(TARGET_NAME, 100)["moments"][0]

        self.assertEqual(moment["content"], SNS_CONTENT)
        self.assertEqual(moment["tid"], SNS_UNSIGNED_TID)
        self.assertEqual(moment["storage_tid"], str(SNS_SIGNED_TID))
        self.assertEqual(moment["author"], TARGET_USERNAME)
        self.assertEqual(moment["content_text"], "朋友圈正文")
        self.assertEqual(moment["create_time"], 1700000004)
        self.assertEqual(moment["like_flag"], 1)
        self.assertEqual(
            moment["likes"],
            [
                {
                    "username": SELF_USERNAME,
                    "nickname": "自己",
                    "type": 2,
                    "create_time": 1700000010,
                    "is_local_added": 1,
                    "comment_id": 0,
                    "comment_64id": 0,
                    "b_deleted": 0,
                }
            ],
        )
        self.assertEqual(
            moment["comments"],
            [
                {
                    "username": TARGET_USERNAME,
                    "nickname": "目标昵称",
                    "type": 1,
                    "create_time": 1700000011,
                    "is_local_added": 0,
                    "comment_id": 23,
                    "comment_64id": 2300000000000000001,
                    "b_deleted": 0,
                    "content": "评论正文",
                    "comment_content": "评论正文",
                }
            ],
        )

    def test_sns_errors_omit_non_utf8_protobuf_metadata(self) -> None:
        result = self.store.sns_errors()

        self.assertEqual(
            result,
            {
                "errors": [
                    {
                        "local_id": 9,
                        "error_type": 17,
                        "created_at": 1700000005,
                        "tid": SNS_UNSIGNED_TID,
                        "detail": "SNS 错误详情为 protobuf 二进制，已安全省略",
                    }
                ]
            },
        )
        json.dumps(result, ensure_ascii=False)
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("packed_info_data", serialized)
        self.assertNotIn("\\u0080", serialized)

    def test_unix_request_contract_returns_resolve_with_messages(self) -> None:
        raw = json.dumps(
            {"method": "messages", "target": TARGET_NAME, "limit": 2},
            ensure_ascii=False,
        ).encode("utf-8")
        response = relay.request_response(self.store, raw)
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["resolve"]["display_name"], TARGET_NAME)
        self.assertEqual(len(response["result"]["messages"]), 2)
        invalid = relay.request_response(
            self.store,
            json.dumps(
                {"method": "messages", "target": TARGET_NAME, "sql": "select 1"},
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        self.assertEqual(invalid["error"], "InvalidRequest")

    def test_relay_rejects_changed_process_path_or_account(self) -> None:
        with mock.patch.object(relay, "locate_account", return_value=(123, self.root, SELF_USERNAME)):
            relay.verify_store_identity(self.store, "wechat-selkies")
        for root, username in [(self.root, "wxid_other"), (self.root.parent / "other/db_storage", SELF_USERNAME)]:
            with mock.patch.object(relay, "locate_account", return_value=(456, root, username)):
                with self.assertRaises(SelfUsernameMismatch):
                    relay.verify_store_identity(self.store, "wechat-selkies")

    def _create_v2_group_table(self, group_username: str = "group_v2@chatroom") -> str:
        table = _message_table(group_username)
        self._execute(
            "contact/contact.db",
            [
                f"INSERT OR REPLACE INTO contact VALUES ('{group_username}', '二期测试群', '', '')",
            ],
        )
        self._execute(
            "message/message_0.db",
            [
                f"INSERT OR IGNORE INTO Name2Id(rowid, user_name, is_session) VALUES (5, '{group_username}', 1)",
                f"""CREATE TABLE IF NOT EXISTS "{table}"(
                    local_id INTEGER, server_id INTEGER, local_type INTEGER,
                    sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                    status INTEGER, message_content BLOB, compress_content BLOB,
                    WCDB_CT_message_content INTEGER,
                    source BLOB, WCDB_CT_source INTEGER
                )""",
            ],
        )
        return table

    def _insert_v2_message(
        self,
        table: str,
        *,
        local_id: int,
        local_type: int,
        sort_seq: int,
        sender_id: int,
        message_content: str | bytes | None,
        compression_type: int = 0,
        source: str | bytes | None = None,
        source_compression_type: int | None = 0,
    ) -> None:
        connection = sqlite3.connect(self.root / "message/message_0.db")
        try:
            connection.execute(
                f'''INSERT INTO "{table}" VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    local_id,
                    1000 + local_id,
                    local_type,
                    sort_seq,
                    sender_id,
                    1700000100 + local_id,
                    2,
                    message_content,
                    None,
                    compression_type,
                    source,
                    source_compression_type,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def test_legacy_ten_column_messages_include_is_group_and_empty_mentions(self) -> None:
        dm = self.store.messages(TARGET_NAME, 100)
        group = self.store.messages("测试群", 100)

        self.assertIs(dm["is_group"], False)
        self.assertIs(group["is_group"], True)
        expected_empty = {"at_user_ids": [], "at_self": False, "at_all": False}
        self.assertEqual(dm["messages"][0]["mentions"], expected_empty)
        self.assertEqual(group["messages"][0]["mentions"], expected_empty)

    def test_source_atuserlist_mentions_plain_cdata_and_malformed_resilience(self) -> None:
        table = self._create_v2_group_table()
        self._insert_v2_message(
            table,
            local_id=1,
            local_type=1,
            sort_seq=1,
            sender_id=4,
            message_content="wxid_member:\n@我",
            source=(
                "<msgsource><atuserlist>"
                "<![CDATA[wxid_member, wxid_self\n wxid_member , wxid_other]]>"
                "</atuserlist></msgsource>"
            ),
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=2,
            local_type=1,
            sort_seq=2,
            sender_id=4,
            message_content="wxid_member:\n@所有人",
            source="<msgsource><atuserlist>notify@all, wxid_other</atuserlist></msgsource>",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=3,
            local_type=1,
            sort_seq=3,
            sender_id=4,
            message_content="wxid_member:\n@ALL lowercase",
            source="<msgsource><atuserlist>all</atuserlist></msgsource>",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=4,
            local_type=1,
            sort_seq=4,
            sender_id=4,
            message_content="wxid_member:\nbroken source",
            source="not valid xml <atuserlist>wxid_self",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=5,
            local_type=1,
            sort_seq=5,
            sender_id=4,
            message_content="wxid_member:\nempty compressed source",
            source=b"",
            source_compression_type=4,
        )
        self._insert_v2_message(
            table,
            local_id=6,
            local_type=1,
            sort_seq=6,
            sender_id=4,
            message_content="wxid_member:\nnull compressed source",
            source=None,
            source_compression_type=4,
        )

        result = self.store.messages("group_v2@chatroom", 100)
        self.assertIs(result["is_group"], True)
        msgs = result["messages"]

        self.assertEqual(
            msgs[0]["mentions"],
            {
                "at_user_ids": ["wxid_member", "wxid_self", "wxid_other"],
                "at_self": True,
                "at_all": False,
            },
        )
        self.assertEqual(
            msgs[1]["mentions"],
            {
                "at_user_ids": ["notify@all", "wxid_other"],
                "at_self": False,
                "at_all": True,
            },
        )
        self.assertEqual(
            msgs[2]["mentions"],
            {
                "at_user_ids": ["all"],
                "at_self": False,
                "at_all": True,
            },
        )
        empty = {"at_user_ids": [], "at_self": False, "at_all": False}
        self.assertEqual(msgs[3]["mentions"], empty)
        self.assertEqual(msgs[4]["mentions"], empty)
        self.assertEqual(msgs[5]["mentions"], empty)

    @unittest.skipIf(zstandard is None, "requires zstandard package")
    def test_zstd_compressed_source_and_corrupt_source_errors(self) -> None:
        table = self._create_v2_group_table("group_zstd@chatroom")
        compressor = zstandard.ZstdCompressor()
        compressed_source = compressor.compress(
            b"<msgsource><atuserlist>wxid_self,notify@all</atuserlist></msgsource>"
        )
        self._insert_v2_message(
            table,
            local_id=1,
            local_type=1,
            sort_seq=1,
            sender_id=4,
            message_content="wxid_member:\nhello",
            source=compressed_source,
            source_compression_type=4,
        )
        result = self.store.messages("group_zstd@chatroom", 100)
        self.assertEqual(
            result["messages"][0]["mentions"],
            {
                "at_user_ids": ["wxid_self", "notify@all"],
                "at_self": True,
                "at_all": True,
            },
        )

        corrupt_table = self._create_v2_group_table("group_badzstd@chatroom")
        self._insert_v2_message(
            corrupt_table,
            local_id=1,
            local_type=1,
            sort_seq=1,
            sender_id=4,
            message_content="wxid_member:\nhello",
            source=ZSTD_MAGIC + b"corrupt-payload",
            source_compression_type=4,
        )
        with self.assertRaises(UnsupportedCompression):
            self.store.messages("group_badzstd@chatroom", 100)

    def test_type49_refermsg_group_prefix_sanitization_and_parse_error(self) -> None:
        table = self._create_v2_group_table("group_refer@chatroom")
        refer_xml = (
            "wxid_member:\n"
            "<msg><appmsg>"
            "<type>57</type>"
            "<title>回复一句</title>"
            "<refermsg>"
            "<svrid>987654321</svrid>"
            "<type>49</type>"
            "<fromusr>wxid_friend</fromusr>"
            "<chatusr>group_refer@chatroom</chatusr>"
            "<displayname>好友A https://evil.invalid/u?token=disp-secret</displayname>"
            "<content>&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;引用标题&lt;/title&gt;"
            "&lt;des&gt;引用摘要 token=leak-kv Bearer leak-bearer sk-1234567890&lt;/des&gt;"
            "&lt;url&gt;https://example.invalid/private?ticket=abc&lt;/url&gt;"
            "&lt;token&gt;nested-secret-token&lt;/token&gt;"
            "&lt;/appmsg&gt;&lt;/msg&gt;</content>"
            "</refermsg>"
            "</appmsg></msg>"
        )
        self._insert_v2_message(
            table,
            local_id=1,
            local_type=49,
            sort_seq=1,
            sender_id=4,
            message_content=refer_xml,
            compression_type=0,
            source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=2,
            local_type=49,
            sort_seq=2,
            sender_id=4,
            message_content=(
                "wxid_member:\n"
                "<msg><appmsg><type>57</type><title>嵌套直子元素</title>"
                "<refermsg><svrid>111</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
                "<chatusr>group_refer@chatroom</chatusr><displayname>好友B</displayname>"
                "<content><msg><appmsg><title>内层直节点</title><des>摘要</des>"
                "<url>https://direct.invalid/p</url><token>direct-secret</token>"
                "</appmsg></msg></content></refermsg></appmsg></msg>"
            ),
            compression_type=0,
            source="",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=3,
            local_type=49,
            sort_seq=3,
            sender_id=4,
            message_content="wxid_member:\n<msg><appmsg><title>broken",
            compression_type=0,
            source="",
            source_compression_type=0,
        )

        result = self.store.messages("group_refer@chatroom", 100)
        msg_ok, msg_direct, msg_bad = result["messages"]

        self.assertEqual(msg_ok["text"], "回复一句")
        self.assertEqual(msg_ok["app_message"]["type"], 57)
        self.assertEqual(msg_ok["app_message"]["title"], "回复一句")
        self.assertEqual(
            msg_ok["mentions"],
            {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
        )
        refer = msg_ok["metadata"]["refer"]
        self.assertEqual(refer["svrid"], "987654321")
        self.assertEqual(refer["type"], "49")
        self.assertEqual(refer["fromusr"], "wxid_friend")
        self.assertEqual(refer["chatusr"], "group_refer@chatroom")
        self.assertEqual(refer["displayname"], "好友A")
        self.assertEqual(refer["content"], "引用标题\n引用摘要")

        serialized = json.dumps(msg_ok, ensure_ascii=False)
        for leaked in (
            "https://evil.invalid",
            "https://example.invalid",
            "disp-secret",
            "leak-kv",
            "leak-bearer",
            "sk-1234567890",
            "nested-secret-token",
            "<appmsg",
            "<url>",
            "<token>",
        ):
            self.assertNotIn(leaked, serialized)

        self.assertIsNone(msg_bad["text"])
        self.assertEqual(msg_bad["metadata"], {"parse_error": "invalid_appmsg_xml"})
        self.assertNotIn("app_message", msg_bad)

        self.assertEqual(msg_direct["metadata"]["refer"]["content"], "内层直节点\n摘要")
        direct_serialized = json.dumps(msg_direct, ensure_ascii=False)
        self.assertNotIn("https://direct.invalid", direct_serialized)
        self.assertNotIn("direct-secret", direct_serialized)

    def test_sessions_star_joins_contact_display_name_is_group_and_invalidates_cache(self) -> None:
        self._execute(
            "contact/contact.db",
            [
                "INSERT INTO contact VALUES ('wxid_nick_only', '纯昵称好友', '', '')",
            ],
        )
        self._execute(
            "session/session.db",
            [
                """INSERT INTO SessionTable VALUES
                   ('wxid_nick_only', '昵称会话', 0, 1700000002, 1, 2),
                   ('wxid_unmapped', '未映射会话', 0, 1700000003, 1, 2)""",
            ],
        )

        first = self.store.sessions("*", 100)
        by_user = {item["username"]: item for item in first["sessions"]}
        self.assertEqual(by_user["wxid_friend"]["display_name"], TARGET_NAME)
        self.assertIs(by_user["wxid_friend"]["is_group"], False)
        self.assertEqual(by_user["group_room@chatroom"]["display_name"], "测试群")
        self.assertIs(by_user["group_room@chatroom"]["is_group"], True)
        self.assertEqual(by_user["wxid_nick_only"]["display_name"], "纯昵称好友")
        self.assertIs(by_user["wxid_nick_only"]["is_group"], False)
        self.assertEqual(by_user["wxid_unmapped"]["display_name"], "wxid_unmapped")
        self.assertIs(by_user["wxid_unmapped"]["is_group"], False)

        # Updating contact.db must invalidate cached sessions("*") results.
        self._execute(
            "contact/contact.db",
            [
                "UPDATE contact SET remark = '更新备注名称' WHERE username = 'wxid_friend'",
            ],
        )
        second = self.store.sessions("*", 100)
        by_user_after = {item["username"]: item for item in second["sessions"]}
        self.assertEqual(by_user_after["wxid_friend"]["display_name"], "更新备注名称")

    def test_non_utf8_source_bytes_degrade_cleanly_while_corrupt_zstd_still_fails(self) -> None:
        table = self._create_v2_group_table("group_nonutf8@chatroom")
        self._insert_v2_message(
            table,
            local_id=1,
            local_type=1,
            sort_seq=1,
            sender_id=4,
            message_content="wxid_member:\nbad bytes source",
            source=b"\xff\xfe<msgsource/>",
            source_compression_type=0,
        )
        self._insert_v2_message(
            table,
            local_id=2,
            local_type=1,
            sort_seq=2,
            sender_id=4,
            message_content="wxid_member:\nvalid mention after bad row",
            source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>",
            source_compression_type=0,
        )
        if zstandard is not None:
            compressed_bad = zstandard.ZstdCompressor().compress(b"\xff\xfe<msgsource/>")
            self._insert_v2_message(
                table,
                local_id=3,
                local_type=1,
                sort_seq=3,
                sender_id=4,
                message_content="wxid_member:\nzstd bad bytes source",
                source=compressed_bad,
                source_compression_type=4,
            )

        result = self.store.messages("group_nonutf8@chatroom", 100)
        msgs = result["messages"]
        empty = {"at_user_ids": [], "at_self": False, "at_all": False}
        self.assertEqual(msgs[0]["mentions"], empty)
        self.assertEqual(
            msgs[1]["mentions"],
            {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
        )
        if zstandard is not None:
            self.assertEqual(msgs[2]["mentions"], empty)

            corrupt_table = self._create_v2_group_table("group_badzstd_regress@chatroom")
            self._insert_v2_message(
                corrupt_table,
                local_id=1,
                local_type=1,
                sort_seq=1,
                sender_id=4,
                message_content="wxid_member:\ncorrupt zstd",
                source=ZSTD_MAGIC + b"corrupt-payload",
                source_compression_type=4,
            )
            with self.assertRaises(UnsupportedCompression):
                self.store.messages("group_badzstd_regress@chatroom", 100)

    def test_type49_sibling_refermsg_under_msg_and_secret_redaction(self) -> None:
        table = self._create_v2_group_table("group_sibling@chatroom")
        sibling_xml = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>回复</title></appmsg>"
            "<refermsg>"
            "<svrid>222</svrid>"
            "<type>1</type>"
            "<fromusr>wxid_friend</fromusr>"
            "<chatusr>group_sibling@chatroom</chatusr>"
            "<displayname>User Bearer abc+def/ghi== x-api-key: hyphen_secret_val</displayname>"
            '<content>Body token: "quoted_secret_val" password=\'single_quoted_pw\' '
            "api-key=dash_val Bearer zzz+111/222==</content>"
            "</refermsg></msg>"
        )
        self._insert_v2_message(
            table,
            local_id=1,
            local_type=49,
            sort_seq=1,
            sender_id=4,
            message_content=sibling_xml,
            compression_type=0,
            source="",
            source_compression_type=0,
        )

        result = self.store.messages("group_sibling@chatroom", 100)
        msg = result["messages"][0]
        self.assertEqual(msg["text"], "回复")
        refer = msg["metadata"]["refer"]
        self.assertEqual(refer["svrid"], "222")
        self.assertEqual(refer["type"], "1")
        self.assertEqual(refer["fromusr"], "wxid_friend")
        self.assertEqual(refer["chatusr"], "group_sibling@chatroom")
        self.assertEqual(refer["displayname"], "User")
        self.assertEqual(refer["content"], "Body")

        serialized = json.dumps(msg, ensure_ascii=False)
        for secret in (
            "abc+def/ghi==",
            "+def/ghi==",
            "hyphen_secret_val",
            "quoted_secret_val",
            "single_quoted_pw",
            "dash_val",
            "zzz+111/222==",
            "+111/222==",
        ):
            self.assertNotIn(secret, serialized)

    def test_sanitize_text_redacts_bearer_base64_quoted_and_hyphenated_secrets(self) -> None:
        self.assertEqual(_sanitize_text("User Bearer abc+def/ghi=="), "User")
        self.assertEqual(_sanitize_text('Header token: "quoted_secret_val" end'), "Header end")
        self.assertEqual(_sanitize_text("Pair password='secret_pw' ok"), "Pair ok")
        self.assertEqual(_sanitize_text("Key x-api-key: hyphen_secret_val done"), "Key done")
        self.assertEqual(
            _sanitize_text('Alt access-token="tok 123" refresh-token=ref_456'),
            "Alt",
        )
        self.assertEqual(_sanitize_text("Combo token: Bearer abc+def/ghi== ok"), "Combo ok")
        self.assertEqual(
            _sanitize_text("Harmless author: Alice signal: green"),
            "Harmless author: Alice signal: green",
        )

    def test_sanitize_text_regression_matrix_groups_1_to_6(self) -> None:
        # Group 1: Unclosed & multiline quotes
        unclosed_double = _sanitize_text('token="unclosed_secret_val')
        self.assertEqual(unclosed_double, "")
        self.assertNotIn("unclosed_secret_val", unclosed_double)

        unclosed_single = _sanitize_text("token='abc")
        self.assertEqual(unclosed_single, "")
        self.assertNotIn("abc", unclosed_single)

        multiline_closed = _sanitize_text('token="a\nhello"')
        self.assertEqual(multiline_closed, "")
        self.assertNotIn("hello", multiline_closed)

        self.assertEqual(_sanitize_text('token="a\nhello" trailing'), "trailing")
        self.assertEqual(
            _sanitize_text('token="unclosed\nNormal second line'),
            "Normal second line",
        )

        # Group 2: Prefixed snake/kebab/camelCase & quoted keys + CJK adjacency
        self.assertEqual(_sanitize_text("app_secret=wx_sec_12345"), "")
        self.assertEqual(_sanitize_text("bot_token: bot_12345"), "")
        self.assertEqual(_sanitize_text('client_secret="cs_12345"'), "")
        self.assertEqual(_sanitize_text("x-api-key: hyphen_secret_val"), "")
        self.assertEqual(
            _sanitize_text('wechat_secret=wx_01 appSecret="camel_sec" secret_key=sk_val'),
            "",
        )
        self.assertEqual(_sanitize_text("'api_key': 'k456'"), "")
        self.assertEqual(_sanitize_text("'api_key': 'k456' ok"), "ok")
        json_redacted = _sanitize_text('{"api_key": "k456", "name": "Alice"}')
        self.assertEqual(json_redacted, '{, "name": "Alice"}')
        self.assertNotIn("k456", json_redacted)
        self.assertNotIn("api_key", json_redacted)
        self.assertIn('"name": "Alice"', json_redacted)
        self.assertEqual(_sanitize_text("请看app_secret=wx_sec_12345 已更新"), "请看 已更新")

        # Group 3 (raw): Prefixed XML tags + sentinel forgery resistance
        self.assertEqual(
            _sanitize_text(
                "<app_secret>wx_sec_xml</app_secret> "
                "<bot_token>bot_tok_xml</bot_token> "
                "<client_secret>cs_xml</client_secret> "
                "<x-api-key>xak_xml</x-api-key> safe"
            ),
            "safe",
        )
        self.assertEqual(
            _sanitize_text("<token>sec_a</token> keep <url>https://x.test</url> <author>Bob</author>"),
            "keep Bob",
        )
        forged = _sanitize_text("token: \x00secret_leak")
        self.assertEqual(forged, "")
        self.assertNotIn("secret_leak", forged)

        # Group 4: key: Bearer/URL + trailing prose & newline boundary
        self.assertEqual(_sanitize_text("token: Bearer mySecret+1/2== 请回复"), "请回复")
        self.assertEqual(_sanitize_text("token: Bearer mySecret+1/2== hello world"), "hello world")
        self.assertEqual(_sanitize_text("Combo token: Bearer abc+def/ghi== ok"), "Combo ok")
        self.assertEqual(_sanitize_text("token: https://example.com/a?x=1 hello world"), "hello world")
        self.assertEqual(_sanitize_text("auth: https://x.test/a?k=1 收到请回"), "收到请回")
        self.assertEqual(
            _sanitize_text("Visit https://example.com/cb?token=abc&sig=123 for info"),
            "Visit for info",
        )
        self.assertEqual(_sanitize_text("token:\n请回复"), "token:\n请回复")
        self.assertEqual(_sanitize_text("token: \n请回复"), "token:\n请回复")

        # Group 5: Normal English & Chinese prose preservation
        for harmless in (
            "She was the bearer of good news for our team today.",
            "Bearer of bad news, the bearer must present ID.",
            "The bearer shares confidential updates with the ring bearer Alice.",
            "author: Bob",
            "Harmless author: Alice signal: green token_bucket: 10",
            "今天大家一起讨论了接口上线和身份验证的流程，请下午三点准时参加。",
        ):
            self.assertEqual(_sanitize_text(harmless), harmless)

        # Group 6 (direct): Real Bearer credentials
        self.assertEqual(_sanitize_text("User Bearer abc+def/ghi=="), "User")
        self.assertEqual(_sanitize_text('Bearer "quoted+b64/==" end'), "end")
        self.assertEqual(_sanitize_text("bearer my_tok_123 done"), "done")
        self.assertEqual(_sanitize_text("Bearer leak-bearer"), "")
        self.assertEqual(_sanitize_text("Bearer mySecretToken end"), "end")
        self.assertEqual(_sanitize_text("Authorization: bearer secret_tok_123"), "")
        self.assertEqual(_sanitize_text("Authorization: bearer secret_tok_123 请回复"), "请回复")

    def test_type49_refermsg_prefixed_xml_tags_sentinel_and_mixed_prose_e2e(self) -> None:
        table = self._create_v2_group_table("group_redaction_e2e@chatroom")
        direct_prefixed = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>直接前缀XML</title>"
            "<refermsg><svrid>301</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_redaction_e2e@chatroom</chatusr><displayname>好友A</displayname>"
            "<content><msg><app_secret>wx_sec_dir</app_secret><bot_token>bot_dir</bot_token>"
            "<client_secret>cs_dir</client_secret><x-api-key>xak_dir</x-api-key>"
            "SafeDir</msg></content></refermsg></appmsg></msg>"
        )
        escaped_prefixed = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>转义前缀XML</title>"
            "<refermsg><svrid>302</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_redaction_e2e@chatroom</chatusr><displayname>好友B</displayname>"
            "<content>&lt;msg&gt;&lt;app_secret&gt;wx_sec_esc&lt;/app_secret&gt;"
            "&lt;bot_token&gt;bot_esc&lt;/bot_token&gt;"
            "&lt;client_secret&gt;cs_esc&lt;/client_secret&gt;"
            "&lt;x-api-key&gt;xak_esc&lt;/x-api-key&gt;SafeEsc&lt;/msg&gt;</content>"
            "</refermsg></appmsg></msg>"
        )
        xml_sentinel_and_author = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>XML占位边界</title>"
            "<refermsg><svrid>303</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_redaction_e2e@chatroom</chatusr><displayname>好友C</displayname>"
            "<content>token: <url>https://x.test/sec</url> 请回复\n"
            "<app_secret>wx_sec_nested</app_secret> <bot_token>bot_nested</bot_token> "
            "<author>Bob</author></content>"
            "</refermsg></appmsg></msg>"
        )
        mixed_e2e = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>综合边界</title>"
            "<refermsg><svrid>304</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_redaction_e2e@chatroom</chatusr><displayname>好友D</displayname>"
            "<content>&lt;msg&gt;&lt;appmsg&gt;"
            "&lt;title&gt;引用标题&lt;app_secret&gt;title_sec&lt;/app_secret&gt;&lt;/title&gt;"
            "&lt;des&gt;app_secret=wx_mix_123\n"
            "token: Bearer mySecret+1/2== 请回复\n"
            "auth: https://x.test/a?k=1 收到请回\n"
            "She was the bearer of good news.\n"
            'token="unclosed_tail_secret&lt;/des&gt;'
            "&lt;/appmsg&gt;&lt;/msg&gt;</content>"
            "</refermsg></appmsg></msg>"
        )

        for idx, xml in enumerate(
            (direct_prefixed, escaped_prefixed, xml_sentinel_and_author, mixed_e2e),
            start=1,
        ):
            self._insert_v2_message(
                table,
                local_id=idx,
                local_type=49,
                sort_seq=idx,
                sender_id=4,
                message_content=xml,
                compression_type=0,
                source="",
                source_compression_type=0,
            )

        result = self.store.messages("group_redaction_e2e@chatroom", 100)
        msg_dir, msg_esc, msg_xml, msg_mix = result["messages"]

        self.assertEqual(msg_dir["metadata"]["refer"]["content"], "SafeDir")
        self.assertEqual(msg_esc["metadata"]["refer"]["content"], "SafeEsc")
        self.assertEqual(msg_xml["metadata"]["refer"]["content"], "请回复 Bob")

        mix_content = msg_mix["metadata"]["refer"]["content"]
        self.assertIn("引用标题", mix_content)
        self.assertIn("请回复", mix_content)
        self.assertIn("收到请回", mix_content)
        self.assertIn("She was the bearer of good news.", mix_content)

        serialized = json.dumps(result["messages"], ensure_ascii=False)
        for leaked in (
            "wx_sec_dir",
            "bot_dir",
            "cs_dir",
            "xak_dir",
            "wx_sec_esc",
            "bot_esc",
            "cs_esc",
            "xak_esc",
            "https://x.test",
            "wx_sec_nested",
            "bot_nested",
            "title_sec",
            "wx_mix_123",
            "mySecret+1/2==",
            "unclosed_tail_secret",
        ):
            self.assertNotIn(leaked, serialized)

    def test_sanitize_text_redos_linear_time_immunity(self) -> None:
        stress_cases = [
            ("Bearer " + "a." * 25000 + "!", ".!"),
            ("a.b." * 10000 + " end", "a.b." * 10000 + " end"),
            ("a.b." * 10000 + " end x=1", "a.b." * 10000 + " end x=1"),
            ("a_" * 25000 + " end", "a_" * 25000 + " end"),
            ("a-" * 25000 + " end", "a-" * 25000 + " end"),
            ("<token> " * 20000, ""),
            ("<app_secret>" * 6000, ""),
            ("<a " * 25000, ("<a " * 25000).strip()),
        ]
        for payload, expected in stress_cases:
            started = time.perf_counter()
            actual = _sanitize_text(payload)
            elapsed = time.perf_counter() - started
            self.assertEqual(actual, expected)
            self.assertLess(
                elapsed,
                0.5,
                f"ReDoS regression: payload len={len(payload)} took {elapsed:.3f}s",
            )

    def test_sanitize_text_unclosed_and_mismatched_xml_tags_and_e2e_refermsg(self) -> None:
        self.assertEqual(
            _sanitize_text("<token>secret_abc <url>https://b.test</url> tail"),
            "tail",
        )
        self.assertEqual(_sanitize_text("<app_secret>wx_sec_unclosed"), "")
        self.assertEqual(
            _sanitize_text("<app_secret>wx_sec_unclosed\nNormal line"),
            "Normal line",
        )
        self.assertEqual(
            _sanitize_text('<app_secret note="a>b">wx_sec_attr</app_secret> ok'),
            "ok",
        )
        self.assertEqual(
            _sanitize_text("<app_secret>outer <app_secret>inner</app_secret> rest</app_secret> ok"),
            "ok",
        )
        self.assertEqual(
            _sanitize_text("<app_secret><app_secret>inner</app_secret> tail"),
            "tail",
        )
        self.assertEqual(_sanitize_text("<app_secret /> ok"), "ok")

        table = self._create_v2_group_table("group_unclosed_xml@chatroom")
        unclosed_e2e = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>未闭合XML引用</title>"
            "<refermsg><svrid>401</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_unclosed_xml@chatroom</chatusr><displayname>好友E</displayname>"
            "<content>&lt;token&gt;leaked_unclosed_xml_secret</content>"
            "</refermsg></appmsg></msg>"
        )
        mismatched_e2e = (
            "wxid_member:\n"
            "<msg><appmsg><type>57</type><title>错配XML引用</title>"
            "<refermsg><svrid>402</svrid><type>49</type><fromusr>wxid_friend</fromusr>"
            "<chatusr>group_unclosed_xml@chatroom</chatusr><displayname>好友F</displayname>"
            "<content>&lt;token&gt;secret_abc &lt;url&gt;https://b.test&lt;/url&gt; tail</content>"
            "</refermsg></appmsg></msg>"
        )
        for idx, xml in enumerate((unclosed_e2e, mismatched_e2e), start=1):
            self._insert_v2_message(
                table,
                local_id=idx,
                local_type=49,
                sort_seq=idx,
                sender_id=4,
                message_content=xml,
                compression_type=0,
                source="",
                source_compression_type=0,
            )

        result = self.store.messages("group_unclosed_xml@chatroom", 100)
        msg_unclosed, msg_mismatched = result["messages"]
        self.assertEqual(msg_unclosed["metadata"]["refer"]["content"], "")
        self.assertEqual(msg_mismatched["metadata"]["refer"]["content"], "tail")
        serialized = json.dumps(result["messages"], ensure_ascii=False)
        self.assertNotIn("leaked_unclosed_xml_secret", serialized)
        self.assertNotIn("secret_abc", serialized)
        self.assertNotIn("https://b.test", serialized)

    def test_sanitize_text_mixed_prefixes_acronyms_leading_underscore_and_lowercase_bearer(
        self,
    ) -> None:
        for secret_text, expected in (
            ("my_appSecret=wx_sec_12345", ""),
            ("JWTToken=tok_12345", ""),
            ("APIKey=k_123", ""),
            ("HMACKey=h_123", ""),
            ("_token=sec_123", ""),
            ("_api_key=k_123", ""),
            ("appSecret=123 app_secret=123 x-api-key=123", ""),
            ("Bearer supersecretlowercase", ""),
            ("Bearer supersecretlowercase end", "end"),
        ):
            self.assertEqual(_sanitize_text(secret_text), expected)

        for harmless in (
            "author: Bob",
            "signal: green",
            "token_bucket: 10",
            "authentication: enabled",
            "signature_count: 5",
            "She was the bearer of good news for our team today.",
            "The bearer certificate is valid.",
        ):
            self.assertEqual(_sanitize_text(harmless), harmless)


class _FakeZstd:
    def __init__(self, frame_size: int) -> None:
        self.frame_size = frame_size

    def ZSTD_getFrameContentSize(self, _source: object, _length: int) -> int:
        return self.frame_size

    def ZSTD_decompress(
        self,
        _destination: object,
        _capacity: int,
        _source: object,
        _length: int,
    ) -> int:
        raise AssertionError("oversized frames must be rejected before decompression")


class CompressionTests(unittest.TestCase):
    def test_non_zstd_and_unknown_compression_are_rejected(self) -> None:
        with self.assertRaises(UnsupportedCompression):
            _decode_text_message(None, b"not-zstd", 4)
        with self.assertRaises(UnsupportedCompression):
            _decode_text_message("正文", b"", 9)

    def test_declared_zstd_output_over_two_mib_is_rejected(self) -> None:
        with mock.patch.object(
            message_store,
            "_load_zstd_library",
            return_value=_FakeZstd(MAX_DECOMPRESSED_BYTES + 1),
        ):
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(ZSTD_MAGIC + b"payload")

    def test_libzstd_unknown_size_and_error_frame_handling(self) -> None:
        class _FakeLibZstdFull:
            def __init__(self, frame_size: int, output: bytes | None = None, error_name: bytes | None = None) -> None:
                self.frame_size = frame_size
                self.output = output or b""
                self.error_name = error_name
                self.decompress_calls = 0

            def ZSTD_getFrameContentSize(self, _source: object, _length: int) -> int:
                return self.frame_size

            def ZSTD_decompress(
                self,
                destination: object,
                capacity: int,
                _source: object,
                _length: int,
            ) -> int:
                self.decompress_calls += 1
                if self.error_name is not None:
                    return 0xFFFFFFFFFFFFFFFF
                if len(self.output) > capacity:
                    self.error_name = b"Destination buffer is too small"
                    return 0xFFFFFFFFFFFFFFFF
                import ctypes

                ctypes.memmove(destination, self.output, len(self.output))
                return len(self.output)

            def ZSTD_isError(self, code: int) -> int:
                return 1 if self.error_name is not None else 0

            def ZSTD_getErrorName(self, _code: int) -> bytes:
                return self.error_name or b"No error detected"

        # 1. ZSTD_CONTENTSIZE_UNKNOWN with valid payload <= 2 MiB succeeds
        valid_lib = _FakeLibZstdFull(
            message_store.ZSTD_CONTENTSIZE_UNKNOWN,
            output=b"<msgsource><atuserlist>wxid_bot</atuserlist></msgsource>",
        )
        with mock.patch.object(message_store, "_load_zstd_library", return_value=valid_lib):
            self.assertEqual(
                _zstd_decompress(ZSTD_MAGIC + b"stream"),
                b"<msgsource><atuserlist>wxid_bot</atuserlist></msgsource>",
            )
            self.assertEqual(valid_lib.decompress_calls, 1)

        # 2. ZSTD_CONTENTSIZE_UNKNOWN bomb ("Destination buffer is too small") -> CompressionLimitExceeded
        bomb_lib = _FakeLibZstdFull(
            message_store.ZSTD_CONTENTSIZE_UNKNOWN,
            error_name=b"Destination buffer is too small",
        )
        with mock.patch.object(message_store, "_load_zstd_library", return_value=bomb_lib):
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(ZSTD_MAGIC + b"bomb")

        # 3. ZSTD_CONTENTSIZE_UNKNOWN decompressing to MAX_DECOMPRESSED_BYTES + 1 -> CompressionLimitExceeded
        boundary_bomb_lib = _FakeLibZstdFull(
            message_store.ZSTD_CONTENTSIZE_UNKNOWN,
            output=b"x" * (MAX_DECOMPRESSED_BYTES + 1),
        )
        with mock.patch.object(message_store, "_load_zstd_library", return_value=boundary_bomb_lib):
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(ZSTD_MAGIC + b"boundary-bomb")

        # 4. ZSTD_CONTENTSIZE_ERROR -> UnsupportedCompression before ZSTD_decompress
        err_lib = _FakeLibZstdFull(message_store.ZSTD_CONTENTSIZE_ERROR)
        with mock.patch.object(message_store, "_load_zstd_library", return_value=err_lib):
            with self.assertRaises(UnsupportedCompression):
                _zstd_decompress(ZSTD_MAGIC + b"corrupt")
            self.assertEqual(err_lib.decompress_calls, 0)

    @unittest.skipIf(zstandard is None, "requires zstandard package")
    def test_python_zstd_fallback_decompresses_and_enforces_limits(self) -> None:
        compressor = zstandard.ZstdCompressor()
        small_payload = compressor.compress(b"<msgsource><atuserlist>wxid_a</atuserlist></msgsource>")
        exact_known_payload = compressor.compress(b"k" * MAX_DECOMPRESSED_BYTES)
        exact_stream_comp = compressor.compressobj()
        exact_stream_payload = (
            exact_stream_comp.compress(b"s" * MAX_DECOMPRESSED_BYTES)
            + exact_stream_comp.flush()
        )
        oversized_payload = compressor.compress(b"x" * (MAX_DECOMPRESSED_BYTES + 1))
        streaming_comp = compressor.compressobj()
        unknown_size_oversized = (
            streaming_comp.compress(b"y" * (MAX_DECOMPRESSED_BYTES + 1))
            + streaming_comp.flush()
        )
        bomb_comp = compressor.compressobj()
        streaming_bomb_32m = (
            bomb_comp.compress(b"z" * (32 * 1024 * 1024))
            + bomb_comp.flush()
        )
        empty_frame_payload = compressor.compress(b"")

        with mock.patch.object(
            message_store,
            "_load_zstd_library",
            side_effect=CompressionUnavailable,
        ):
            self.assertEqual(
                _zstd_decompress(small_payload),
                b"<msgsource><atuserlist>wxid_a</atuserlist></msgsource>",
            )
            self.assertEqual(_zstd_decompress(empty_frame_payload), b"")
            self.assertEqual(
                _zstd_decompress(exact_known_payload),
                b"k" * MAX_DECOMPRESSED_BYTES,
            )
            self.assertEqual(
                _zstd_decompress(exact_stream_payload),
                b"s" * MAX_DECOMPRESSED_BYTES,
            )
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(oversized_payload)
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(unknown_size_oversized)
            with self.assertRaises(CompressionLimitExceeded):
                _zstd_decompress(streaming_bomb_32m)
            with self.assertRaises(UnsupportedCompression):
                _zstd_decompress(ZSTD_MAGIC + b"corrupt")

    @unittest.skipIf(zstandard is None, "requires zstandard package")
    def test_python_zstd_fallback_rejects_truncated_frames_and_trailing_garbage(self) -> None:
        compressor = zstandard.ZstdCompressor()
        body_plain = b"hello world this is a real wechat message payload!"
        body_compressed = compressor.compress(body_plain)
        source_plain = b"<msgsource><atuserlist>wxid_self</atuserlist></msgsource>"
        source_compressed = compressor.compress(source_plain)

        truncated_body_cases = [
            body_compressed[:-1],
            body_compressed[:10],
            body_compressed[:6],
            body_compressed[:4],
            ZSTD_MAGIC + b"\x00\x01",
            body_compressed + b"trailing-garbage",
            body_compressed + body_compressed,
        ]
        truncated_source_cases = [
            source_compressed[:-1],
            source_compressed[:10],
            source_compressed[:6],
            source_compressed[:4],
            ZSTD_MAGIC + b"\x00\x01",
            source_compressed + b"trailing-garbage",
            source_compressed + source_compressed,
        ]

        with mock.patch.object(
            message_store,
            "_load_zstd_library",
            side_effect=CompressionUnavailable,
        ):
            for bad_body in truncated_body_cases:
                with self.subTest(kind="body", length=len(bad_body)), self.assertRaises(UnsupportedCompression):
                    _decode_text_message(bad_body, None, 4)

            for bad_source in truncated_source_cases:
                with self.subTest(kind="source_direct", length=len(bad_source)), self.assertRaises(UnsupportedCompression):
                    _decode_text_message(bad_source, None, 4)

            with tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir) / f"{SELF_USERNAME}_7127" / "db_storage"
                for relative in ("contact", "message"):
                    (root / relative).mkdir(parents=True, exist_ok=True)
                contact_conn = sqlite3.connect(root / "contact/contact.db")
                try:
                    contact_conn.executescript(
                        """
                        CREATE TABLE contact(
                            username TEXT PRIMARY KEY, nick_name TEXT, remark TEXT, alias TEXT
                        );
                        INSERT INTO contact VALUES
                            ('wxid_self', '自己', '', ''),
                            ('group_trunc@chatroom', '截断测试群', '', '');
                        """
                    )
                    contact_conn.commit()
                finally:
                    contact_conn.close()

                table = _message_table("group_trunc@chatroom")
                msg_conn = sqlite3.connect(root / "message/message_0.db")
                try:
                    msg_conn.executescript(
                        f"""
                        CREATE TABLE Name2Id(user_name TEXT PRIMARY KEY, is_session INTEGER);
                        INSERT INTO Name2Id(rowid, user_name, is_session) VALUES
                            (1, 'wxid_self', 0),
                            (2, 'wxid_member', 0),
                            (3, 'group_trunc@chatroom', 1);
                        CREATE TABLE "{table}"(
                            local_id INTEGER, server_id INTEGER, local_type INTEGER,
                            sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER,
                            status INTEGER, message_content BLOB, compress_content BLOB,
                            WCDB_CT_message_content INTEGER,
                            source BLOB, WCDB_CT_source INTEGER
                        );
                        """
                    )
                    msg_conn.commit()
                finally:
                    msg_conn.close()

                store = MessageStore(
                    root,
                    SELF_USERNAME,
                    {
                        "contact/contact.db": object(),
                        "message/message_0.db": object(),
                    },
                    snapshot_reader=MessageStoreTests._open_plain_snapshot,
                )

                for idx, bad_payload in enumerate(truncated_body_cases, start=1):
                    with self.subTest(kind="store_message_body", idx=idx):
                        conn = sqlite3.connect(root / "message/message_0.db")
                        try:
                            conn.execute(f'DELETE FROM "{table}"')
                            conn.execute(
                                f'INSERT INTO "{table}" VALUES (?, ?, 1, ?, 2, 1700000100, 2, ?, NULL, 4, NULL, 0)',
                                (idx, 100 + idx, idx, bad_payload),
                            )
                            conn.commit()
                        finally:
                            conn.close()
                        with self.assertRaises(UnsupportedCompression):
                            store.messages("group_trunc@chatroom", 100)

                for idx, bad_source in enumerate(truncated_source_cases, start=1):
                    with self.subTest(kind="store_wcdb_ct_source_4", idx=idx):
                        conn = sqlite3.connect(root / "message/message_0.db")
                        try:
                            conn.execute(f'DELETE FROM "{table}"')
                            conn.execute(
                                f'INSERT INTO "{table}" VALUES (?, ?, 1, ?, 2, 1700000200, 2, ?, NULL, 0, ?, 4)',
                                (idx, 200 + idx, idx, "wxid_member:\nhello", bad_source),
                            )
                            conn.commit()
                        finally:
                            conn.close()
                        with self.assertRaises(UnsupportedCompression):
                            store.messages("group_trunc@chatroom", 100)

                # Empty source with WCDB_CT_source == 4 must still degrade cleanly.
                conn = sqlite3.connect(root / "message/message_0.db")
                try:
                    conn.execute(f'DELETE FROM "{table}"')
                    conn.execute(
                        f'INSERT INTO "{table}" VALUES (99, 299, 1, 99, 2, 1700000300, 2, ?, NULL, 0, ?, 4)',
                        ("wxid_member:\nok", b""),
                    )
                    conn.commit()
                finally:
                    conn.close()
                ok_res = store.messages("group_trunc@chatroom", 100)
                self.assertEqual(
                    ok_res["messages"][0]["mentions"],
                    {"at_user_ids": [], "at_self": False, "at_all": False},
                )


if __name__ == "__main__":
    unittest.main()
