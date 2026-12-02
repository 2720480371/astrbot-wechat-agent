"""Opaque-box E2E tests for Features F2, F3, and F4 (`native_data.message_store`)."""

from __future__ import annotations

import unittest

from native_data.message_store import (
    APP_MESSAGE_TYPE,
    CompressionLimitExceeded,
    DatabaseQueryError,
    DatabaseSnapshotError,
    MAX_DECOMPRESSED_BYTES,
    NO_COMPRESSION,
    TEXT_MESSAGE_TYPE,
    TargetAmbiguous,
    TargetNotFound,
    TextDecodeError,
    UnsupportedCompression,
    ZSTD_COMPRESSION,
    ZSTD_MAGIC,
)
from tests_e2e.harness import SyntheticWeChatDBBuilder


class _NativeDataE2EBase(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = SyntheticWeChatDBBuilder(self_username="wxid_self")
        self.addCleanup(self.builder.cleanup)


# ---------------------------------------------------------------------------
# Feature F2 — Dynamic `source` & Zstd (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestNativeDataF2DynamicSourceZstdTier1(_NativeDataE2EBase):
    """Tier 1 happy-path tests for dynamic `source` column & Zstd decoding (F2)."""

    def test_f2_t1_01_plain_source_xml_with_wcdb_ct_zero(self) -> None:
        self.builder.upsert_contact("wxid_group@chatroom", nick_name="测试群")
        sender_id = self.builder.register_name2id("wxid_alice")
        self.builder.insert_message(
            "wxid_group@chatroom",
            local_id=1,
            sort_seq=10,
            real_sender_id=sender_id,
            local_type=TEXT_MESSAGE_TYPE,
            message_content="wxid_alice:\n@我 看一下",
            source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>",
            wc_source=NO_COMPRESSION,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_group@chatroom")
        self.assertTrue(res["is_group"])
        self.assertEqual(len(res["messages"]), 1)
        self.assertEqual(
            res["messages"][0]["mentions"],
            {"at_user_ids": ["wxid_self"], "at_self": True, "at_all": False},
        )

    def test_f2_t1_02_zstd_compressed_source_with_wcdb_ct_four(self) -> None:
        self.builder.upsert_contact("wxid_group@chatroom", nick_name="压缩群")
        sender_id = self.builder.register_name2id("wxid_bob")
        compressed_source = self.builder.zstd_compress(
            "<msgsource><atuserlist>wxid_self,wxid_other</atuserlist></msgsource>"
        )
        self.builder.insert_message(
            "wxid_group@chatroom",
            local_id=2,
            sort_seq=20,
            real_sender_id=sender_id,
            local_type=TEXT_MESSAGE_TYPE,
            message_content="wxid_bob:\n@self @other",
            source=compressed_source,
            wc_source=ZSTD_COMPRESSION,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_group@chatroom")
        self.assertEqual(
            res["messages"][0]["mentions"],
            {
                "at_user_ids": ["wxid_self", "wxid_other"],
                "at_self": True,
                "at_all": False,
            },
        )

    def test_f2_t1_03_legacy_ten_column_table_without_source_columns(self) -> None:
        self.builder.upsert_contact("wxid_friend", nick_name="老表好友")
        sender_id = self.builder.register_name2id("wxid_friend")
        self.builder.insert_message(
            "wxid_friend",
            local_id=3,
            sort_seq=30,
            real_sender_id=sender_id,
            local_type=TEXT_MESSAGE_TYPE,
            message_content="hello legacy schema",
            include_source_columns=False,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_friend")
        self.assertFalse(res["is_group"])
        self.assertEqual(res["messages"][0]["text"], "hello legacy schema")
        self.assertEqual(
            res["messages"][0]["mentions"],
            {"at_user_ids": [], "at_self": False, "at_all": False},
        )

    def test_f2_t1_04_dynamic_pragma_partial_source_column_only(self) -> None:
        self.builder.upsert_contact("wxid_partial@chatroom", nick_name="部分列群")
        sender_id = self.builder.register_name2id("wxid_carol")
        self.builder.insert_message(
            "wxid_partial@chatroom",
            local_id=4,
            sort_seq=40,
            real_sender_id=sender_id,
            local_type=TEXT_MESSAGE_TYPE,
            message_content="wxid_carol:\nping",
            source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>",
            include_source_columns=True,
            include_ct_source_column=False,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_partial@chatroom")
        self.assertTrue(res["messages"][0]["mentions"]["at_self"])

    def test_f2_t1_05_mixed_plain_and_zstd_rows_in_same_table(self) -> None:
        self.builder.upsert_contact("wxid_mix@chatroom", nick_name="混合群")
        sender_id = self.builder.register_name2id("wxid_dave")
        self.builder.insert_message(
            "wxid_mix@chatroom",
            local_id=10,
            sort_seq=100,
            real_sender_id=sender_id,
            message_content="wxid_dave:\nfirst plain",
            source="<msgsource><atuserlist>wxid_one</atuserlist></msgsource>",
            wc_source=NO_COMPRESSION,
        )
        self.builder.insert_message(
            "wxid_mix@chatroom",
            local_id=11,
            sort_seq=200,
            real_sender_id=sender_id,
            message_content="wxid_dave:\nsecond zstd",
            source=self.builder.zstd_compress(
                "<msgsource><atuserlist>wxid_self</atuserlist></msgsource>"
            ),
            wc_source=ZSTD_COMPRESSION,
        )
        self.builder.insert_message(
            "wxid_mix@chatroom",
            local_id=12,
            sort_seq=300,
            real_sender_id=sender_id,
            message_content="wxid_dave:\nthird null",
            source=None,
            wc_source=None,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_mix@chatroom")
        msgs = res["messages"]
        self.assertEqual([m["sort_seq"] for m in msgs], [100, 200, 300])
        self.assertEqual(msgs[0]["mentions"]["at_user_ids"], ["wxid_one"])
        self.assertTrue(msgs[1]["mentions"]["at_self"])
        self.assertEqual(msgs[2]["mentions"]["at_user_ids"], [])

    def test_f2_t1_06_zstd_compressed_type49_message_content(self) -> None:
        self.builder.upsert_contact("wxid_app", nick_name="应用消息")
        sender_id = self.builder.register_name2id("wxid_app")
        xml = (
            "<msg><appmsg><type>57</type><title>回复内容</title>"
            "<des>补充说明</des></appmsg></msg>"
        )
        self.builder.insert_message(
            "wxid_app",
            local_id=20,
            sort_seq=50,
            real_sender_id=sender_id,
            local_type=APP_MESSAGE_TYPE,
            message_content=None,
            compress_content=self.builder.zstd_compress(xml),
            wc_content=ZSTD_COMPRESSION,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_app")
        msg = res["messages"][0]
        self.assertEqual(msg["type"], APP_MESSAGE_TYPE)
        self.assertEqual(msg["app_message"]["title"], "回复内容")
        self.assertIn("回复内容", msg["text"])


class TestNativeDataF2DynamicSourceZstdTier2(_NativeDataE2EBase):
    """Tier 2 boundary & error tests for dynamic `source` & Zstd decoding (F2)."""

    def test_f2_t2_01_corrupt_zstd_source_and_missing_magic_raise_unsupported_compression(self) -> None:
        self.builder.upsert_contact("wxid_bad_zstd", nick_name="坏Zstd")
        sender_id = self.builder.register_name2id("wxid_bad_zstd")
        self.builder.insert_message(
            "wxid_bad_zstd",
            local_id=1,
            sort_seq=1,
            real_sender_id=sender_id,
            message_content="hi",
            source=ZSTD_MAGIC + b"corrupted-payload",
            wc_source=ZSTD_COMPRESSION,
        )
        store = self.builder.open_store()
        with self.assertRaises(UnsupportedCompression):
            store.messages("wxid_bad_zstd")

        self.builder.upsert_contact("wxid_no_magic", nick_name="无Magic")
        sender_id2 = self.builder.register_name2id("wxid_no_magic")
        self.builder.insert_message(
            "wxid_no_magic",
            local_id=2,
            sort_seq=2,
            real_sender_id=sender_id2,
            message_content="hi",
            source=b"plain-without-magic",
            wc_source=ZSTD_COMPRESSION,
        )
        with self.assertRaises(UnsupportedCompression):
            store.messages("wxid_no_magic")

    def test_f2_t2_02_non_utf8_bytes_in_message_content_raise_text_decode_error(self) -> None:
        self.builder.upsert_contact("wxid_utf8_plain", nick_name="坏UTF8")
        sender_id = self.builder.register_name2id("wxid_utf8_plain")
        self.builder.insert_message(
            "wxid_utf8_plain",
            local_id=1,
            sort_seq=1,
            real_sender_id=sender_id,
            message_content=b"\xff\xfe\xfd",
            wc_content=NO_COMPRESSION,
        )
        store = self.builder.open_store()
        with self.assertRaises(TextDecodeError):
            store.messages("wxid_utf8_plain")

        self.builder.upsert_contact("wxid_utf8_zstd", nick_name="坏ZstdUTF8")
        sender_id2 = self.builder.register_name2id("wxid_utf8_zstd")
        self.builder.insert_message(
            "wxid_utf8_zstd",
            local_id=2,
            sort_seq=2,
            real_sender_id=sender_id2,
            message_content=None,
            compress_content=self.builder.zstd_compress(b"\xff\xfe\xfd"),
            wc_content=ZSTD_COMPRESSION,
        )
        with self.assertRaises(TextDecodeError):
            store.messages("wxid_utf8_zstd")

        # Non-UTF-8 bytes in `source` degrade cleanly to empty mentions.
        self.builder.upsert_contact("wxid_utf8_src", nick_name="源坏UTF8")
        sender_id3 = self.builder.register_name2id("wxid_utf8_src")
        self.builder.insert_message(
            "wxid_utf8_src",
            local_id=3,
            sort_seq=3,
            real_sender_id=sender_id3,
            message_content="valid text",
            source=b"\xff\xfe\xfd",
            wc_source=NO_COMPRESSION,
        )
        res = store.messages("wxid_utf8_src")
        self.assertEqual(res["messages"][0]["mentions"]["at_user_ids"], [])

    def test_f2_t2_03_zstd_decompressed_over_2mib_rejected_known_and_streaming(self) -> None:
        oversized = b"A" * (MAX_DECOMPRESSED_BYTES + 1)

        self.builder.upsert_contact("wxid_big_known", nick_name="已知超限")
        s1 = self.builder.register_name2id("wxid_big_known")
        self.builder.insert_message(
            "wxid_big_known",
            local_id=1,
            sort_seq=1,
            real_sender_id=s1,
            message_content="big",
            source=self.builder.zstd_compress(oversized, streaming_unknown_size=False),
            wc_source=ZSTD_COMPRESSION,
        )
        store = self.builder.open_store()
        with self.assertRaises(CompressionLimitExceeded):
            store.messages("wxid_big_known")

        self.builder.upsert_contact("wxid_big_stream", nick_name="流式超限")
        s2 = self.builder.register_name2id("wxid_big_stream")
        self.builder.insert_message(
            "wxid_big_stream",
            local_id=2,
            sort_seq=2,
            real_sender_id=s2,
            message_content="big stream",
            source=self.builder.zstd_compress(oversized, streaming_unknown_size=True),
            wc_source=ZSTD_COMPRESSION,
        )
        with self.assertRaises(CompressionLimitExceeded):
            store.messages("wxid_big_stream")

    def test_f2_t2_04_unknown_wcdb_ct_source_compression_raises_unsupported(self) -> None:
        self.builder.upsert_contact("wxid_ct9", nick_name="未知压缩")
        sid = self.builder.register_name2id("wxid_ct9")
        self.builder.insert_message(
            "wxid_ct9",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            message_content="hi",
            source=b"<msgsource/>",
            wc_source=9,
        )
        store = self.builder.open_store()
        with self.assertRaises(UnsupportedCompression):
            store.messages("wxid_ct9")

    def test_f2_t2_05_empty_or_null_source_with_ct_zero_or_four_degrades_cleanly(self) -> None:
        self.builder.upsert_contact("wxid_emptysrc", nick_name="空源")
        sid = self.builder.register_name2id("wxid_emptysrc")
        for idx, (src, ct) in enumerate(
            [(None, 0), ("", 0), (b"", 0), (None, 4), ("", 4), (b"", 4)],
            start=1,
        ):
            self.builder.insert_message(
                "wxid_emptysrc",
                local_id=idx,
                sort_seq=idx,
                real_sender_id=sid,
                message_content=f"msg-{idx}",
                source=src,
                wc_source=ct,
            )
        store = self.builder.open_store()
        res = store.messages("wxid_emptysrc")
        self.assertEqual(len(res["messages"]), 6)
        for msg in res["messages"]:
            self.assertEqual(
                msg["mentions"],
                {"at_user_ids": [], "at_self": False, "at_all": False},
            )

    def test_f2_t2_06_cdata_and_malformed_xml_in_source_handled_without_crash(self) -> None:
        self.builder.upsert_contact("wxid_cdata@chatroom", nick_name="CDATA群")
        sid = self.builder.register_name2id("wxid_alice")
        self.builder.insert_message(
            "wxid_cdata@chatroom",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            message_content="wxid_alice:\nhi",
            source="<msgsource><atuserlist><![CDATA[wxid_self]]></atuserlist></msgsource>",
            wc_source=NO_COMPRESSION,
        )
        self.builder.insert_message(
            "wxid_cdata@chatroom",
            local_id=2,
            sort_seq=2,
            real_sender_id=sid,
            message_content="wxid_alice:\nbroken",
            source="<msgsource><atuserlist>wxid_self",
            wc_source=NO_COMPRESSION,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_cdata@chatroom")
        self.assertTrue(res["messages"][0]["mentions"]["at_self"])
        self.assertEqual(
            res["messages"][1]["mentions"],
            {"at_user_ids": [], "at_self": False, "at_all": False},
        )


# ---------------------------------------------------------------------------
# Feature F3 — Mentions, `<refermsg>`, and `is_group` (6 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestNativeDataF3MentionsReferGroupTier1(_NativeDataE2EBase):
    """Tier 1 happy-path tests for mentions, `<refermsg>`, and `is_group` (F3)."""

    def test_f3_t1_01_atuserlist_single_and_multi_wxids(self) -> None:
        self.builder.upsert_contact("wxid_g1@chatroom", nick_name="多人AT群")
        sid = self.builder.register_name2id("wxid_a")
        self.builder.insert_message(
            "wxid_g1@chatroom",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            message_content="wxid_a:\n@A",
            source="<msgsource><atuserlist>wxid_a</atuserlist></msgsource>",
        )
        self.builder.insert_message(
            "wxid_g1@chatroom",
            local_id=2,
            sort_seq=2,
            real_sender_id=sid,
            message_content="wxid_a:\n@A @B @self",
            source="<msgsource><atuserlist>wxid_a,wxid_b,wxid_self</atuserlist></msgsource>",
        )
        store = self.builder.open_store()
        msgs = store.messages("wxid_g1@chatroom")["messages"]
        self.assertEqual(msgs[0]["mentions"]["at_user_ids"], ["wxid_a"])
        self.assertEqual(
            msgs[1]["mentions"]["at_user_ids"],
            ["wxid_a", "wxid_b", "wxid_self"],
        )

    def test_f3_t1_02_at_self_true_only_when_matching_self_username(self) -> None:
        self.builder.upsert_contact("wxid_g2@chatroom", nick_name="匹配群")
        sid = self.builder.register_name2id("wxid_a")
        self.builder.insert_message(
            "wxid_g2@chatroom",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            message_content="wxid_a:\n@self",
            source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>",
        )
        self.builder.insert_message(
            "wxid_g2@chatroom",
            local_id=2,
            sort_seq=2,
            real_sender_id=sid,
            message_content="wxid_a:\n@other",
            source="<msgsource><atuserlist>wxid_self_other</atuserlist></msgsource>",
        )
        store = self.builder.open_store()
        msgs = store.messages("wxid_g2@chatroom")["messages"]
        self.assertTrue(msgs[0]["mentions"]["at_self"])
        self.assertFalse(msgs[1]["mentions"]["at_self"])

    def test_f3_t1_03_notify_at_all_and_lowercase_all_set_at_all(self) -> None:
        self.builder.upsert_contact("wxid_g3@chatroom", nick_name="全体群")
        sid = self.builder.register_name2id("wxid_a")
        self.builder.insert_message(
            "wxid_g3@chatroom",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            message_content="wxid_a:\n@所有人 通知",
            source="<msgsource><atuserlist>notify@all</atuserlist></msgsource>",
        )
        self.builder.insert_message(
            "wxid_g3@chatroom",
            local_id=2,
            sort_seq=2,
            real_sender_id=sid,
            message_content="wxid_a:\n@所有人 再次通知",
            source="<msgsource><atuserlist>all</atuserlist></msgsource>",
        )
        store = self.builder.open_store()
        msgs = store.messages("wxid_g3@chatroom")["messages"]
        for msg in msgs:
            self.assertTrue(msg["mentions"]["at_all"])
            self.assertFalse(msg["mentions"]["at_self"])

    def test_f3_t1_04_type49_refermsg_populates_metadata_refer(self) -> None:
        self.builder.upsert_contact("wxid_g4@chatroom", nick_name="引用群")
        sid = self.builder.register_name2id("wxid_sender")
        xml = (
            "wxid_sender:\n"
            "<msg><appmsg><type>57</type><title>我来回答</title>"
            "<refermsg>"
            "<svrid>998877</svrid><type>1</type>"
            "<fromusr>wxid_orig</fromusr><chatusr>wxid_g4@chatroom</chatusr>"
            "<displayname>原发送者</displayname><content>原始问题文本</content>"
            "</refermsg></appmsg></msg>"
        )
        self.builder.insert_message(
            "wxid_g4@chatroom",
            local_id=1,
            sort_seq=1,
            real_sender_id=sid,
            local_type=APP_MESSAGE_TYPE,
            message_content=xml,
        )
        store = self.builder.open_store()
        res = store.messages("wxid_g4@chatroom")
        msg = res["messages"][0]
        self.assertEqual(msg["app_message"]["title"], "我来回答")
        self.assertEqual(
            msg["metadata"]["refer"],
            {
                "svrid": "998877",
                "type": "1",
                "fromusr": "wxid_orig",
                "chatusr": "wxid_g4@chatroom",
                "displayname": "原发送者",
                "content": "原始问题文本",
            },
        )

    def test_f3_t1_05_top_level_is_group_true_for_chatroom_and_false_for_dm(self) -> None:
        self.builder.upsert_contact("wxid_room@chatroom", nick_name="群聊")
        self.builder.upsert_contact("wxid_dm", nick_name="私聊")
        self.builder.upsert_contact("wxid_sess_flag", nick_name="会话标记群")
        r_sid = self.builder.register_name2id("wxid_room@chatroom", is_session=0)
        d_sid = self.builder.register_name2id("wxid_dm", is_session=0)
        s_sid = self.builder.register_name2id("wxid_sess_flag", is_session=1)
        self.builder.insert_message("wxid_room@chatroom", local_id=1, real_sender_id=r_sid, message_content="g")
        self.builder.insert_message("wxid_dm", local_id=2, real_sender_id=d_sid, message_content="d")
        self.builder.insert_message("wxid_sess_flag", local_id=3, real_sender_id=s_sid, message_content="s")
        store = self.builder.open_store()
        self.assertTrue(store.messages("wxid_room@chatroom")["is_group"])
        self.assertFalse(store.messages("wxid_dm")["is_group"])
        self.assertTrue(store.messages("wxid_sess_flag")["is_group"])

    def test_f3_t1_06_type49_sibling_refermsg_under_msg_parsed(self) -> None:
        self.builder.upsert_contact("wxid_sibling", nick_name="兄弟节点")
        sid = self.builder.register_name2id("wxid_sibling")
        xml = (
            "<msg><appmsg><type>57</type><title>回复</title></appmsg>"
            "<refermsg><svrid>555</svrid><type>1</type>"
            "<fromusr>wxid_u</fromusr><chatusr>wxid_sibling</chatusr>"
            "<displayname>好友U</displayname><content>上一句</content></refermsg></msg>"
        )
        self.builder.insert_message(
            "wxid_sibling",
            local_id=1,
            real_sender_id=sid,
            local_type=APP_MESSAGE_TYPE,
            message_content=xml,
        )
        store = self.builder.open_store()
        msg = store.messages("wxid_sibling")["messages"][0]
        self.assertEqual(msg["metadata"]["refer"]["svrid"], "555")
        self.assertEqual(msg["metadata"]["refer"]["content"], "上一句")


class TestNativeDataF3MentionsReferGroupTier2(_NativeDataE2EBase):
    """Tier 2 boundary & corner tests for mentions, `<refermsg>`, and `is_group` (F3)."""

    def test_f3_t2_01_empty_atuserlist_returns_empty_mentions(self) -> None:
        self.builder.upsert_contact("wxid_g_empty@chatroom", nick_name="空AT群")
        sid = self.builder.register_name2id("wxid_a")
        self.builder.insert_message(
            "wxid_g_empty@chatroom",
            local_id=1,
            real_sender_id=sid,
            message_content="wxid_a:\nhi",
            source="<msgsource><atuserlist>   </atuserlist></msgsource>",
        )
        store = self.builder.open_store()
        self.assertEqual(
            store.messages("wxid_g_empty@chatroom")["messages"][0]["mentions"],
            {"at_user_ids": [], "at_self": False, "at_all": False},
        )

    def test_f3_t2_02_whitespace_newlines_and_duplicate_wxids_deduplicated(self) -> None:
        self.builder.upsert_contact("wxid_g_dup@chatroom", nick_name="去重群")
        sid = self.builder.register_name2id("wxid_a")
        self.builder.insert_message(
            "wxid_g_dup@chatroom",
            local_id=1,
            real_sender_id=sid,
            message_content="wxid_a:\nhi",
            source="<msgsource><atuserlist> wxid_a , \n wxid_self, wxid_a </atuserlist></msgsource>",
        )
        store = self.builder.open_store()
        self.assertEqual(
            store.messages("wxid_g_dup@chatroom")["messages"][0]["mentions"],
            {"at_user_ids": ["wxid_a", "wxid_self"], "at_self": True, "at_all": False},
        )

    def test_f3_t2_03_type49_missing_refermsg_keeps_app_message_without_refer(self) -> None:
        self.builder.upsert_contact("wxid_app_noref", nick_name="无引用应用")
        sid = self.builder.register_name2id("wxid_app_noref")
        xml = "<msg><appmsg><type>5</type><title>普通卡片</title><des>描述</des></appmsg></msg>"
        self.builder.insert_message(
            "wxid_app_noref",
            local_id=1,
            real_sender_id=sid,
            local_type=APP_MESSAGE_TYPE,
            message_content=xml,
        )
        store = self.builder.open_store()
        msg = store.messages("wxid_app_noref")["messages"][0]
        self.assertEqual(msg["app_message"]["title"], "普通卡片")
        self.assertNotIn("metadata", msg)

    def test_f3_t2_04_refermsg_urls_tokens_bearer_sk_jwt_sanitized(self) -> None:
        self.builder.upsert_contact("wxid_sec", nick_name="脱敏测试")
        sid = self.builder.register_name2id("wxid_sec")
        xml = (
            "<msg><appmsg><type>57</type><title>请核对</title>"
            "<refermsg><svrid>777</svrid><type>1</type>"
            "<fromusr>wxid_u</fromusr><chatusr>wxid_sec</chatusr>"
            "<displayname>用户 https://evil.example/a Bearer secret-b</displayname>"
            "<content>安全文本 https://leak.example/x?k=1 <token>abc</token> "
            "api_key=leak_val Bearer my-jwt-token sk-1234567890abcdef "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig123</content>"
            "</refermsg></appmsg></msg>"
        )
        self.builder.insert_message(
            "wxid_sec",
            local_id=1,
            real_sender_id=sid,
            local_type=APP_MESSAGE_TYPE,
            message_content=xml,
        )
        store = self.builder.open_store()
        refer = store.messages("wxid_sec")["messages"][0]["metadata"]["refer"]
        combined = refer["displayname"] + " " + refer["content"]
        self.assertIn("安全文本", refer["content"])
        for sensitive in (
            "https://evil.example",
            "https://leak.example",
            "secret-b",
            "leak_val",
            "my-jwt-token",
            "sk-1234567890abcdef",
            "eyJhbGciOiJIUzI1NiJ9",
            "<token>",
        ):
            self.assertNotIn(sensitive, combined)

    def test_f3_t2_05_non_49_message_with_refermsg_text_does_not_fabricate_refer(self) -> None:
        self.builder.upsert_contact("wxid_txt", nick_name="纯文本")
        sid = self.builder.register_name2id("wxid_txt")
        literal = "<refermsg><svrid>1</svrid><content>fake</content></refermsg>"
        self.builder.insert_message(
            "wxid_txt",
            local_id=1,
            real_sender_id=sid,
            local_type=TEXT_MESSAGE_TYPE,
            message_content=literal,
        )
        store = self.builder.open_store()
        msg = store.messages("wxid_txt")["messages"][0]
        self.assertEqual(msg["text"], literal)
        self.assertNotIn("metadata", msg)
        self.assertNotIn("app_message", msg)

    def test_f3_t2_06_malformed_type49_xml_sets_parse_error_without_raw_xml_leak(self) -> None:
        self.builder.upsert_contact("wxid_badxml", nick_name="坏XML")
        sid = self.builder.register_name2id("wxid_badxml")
        broken_xml = "<msg><appmsg><title>UNCLOSED_SECRET_MARKER"
        self.builder.insert_message(
            "wxid_badxml",
            local_id=1,
            real_sender_id=sid,
            local_type=APP_MESSAGE_TYPE,
            message_content=broken_xml,
        )
        store = self.builder.open_store()
        msg = store.messages("wxid_badxml")["messages"][0]
        self.assertIsNone(msg["text"])
        self.assertEqual(msg["metadata"], {"parse_error": "invalid_appmsg_xml"})
        self.assertNotIn("app_message", msg)
        self.assertNotIn("UNCLOSED_SECRET_MARKER", str(msg))


# ---------------------------------------------------------------------------
# Feature F4 — `sessions("*")` Contact Join (5 Tier 1 + 6 Tier 2)
# ---------------------------------------------------------------------------


class TestNativeDataF4SessionsContactJoinTier1(_NativeDataE2EBase):
    """Tier 1 happy-path tests for `sessions("*")` contact join (F4)."""

    def test_f4_t1_01_remark_takes_priority_over_nick_name(self) -> None:
        self.builder.upsert_contact("wxid_a", nick_name="昵称A", remark="备注A")
        self.builder.insert_session("wxid_a", summary="hi", last_timestamp=100)
        store = self.builder.open_store()
        sess = store.sessions("*")["sessions"][0]
        self.assertEqual(sess["display_name"], "备注A")

    def test_f4_t1_02_nick_name_fallback_when_remark_empty(self) -> None:
        self.builder.upsert_contact("wxid_b", nick_name="纯昵称", remark="")
        self.builder.insert_session("wxid_b", summary="hello", last_timestamp=200)
        store = self.builder.open_store()
        sess = store.sessions("*")["sessions"][0]
        self.assertEqual(sess["display_name"], "纯昵称")

    def test_f4_t1_03_username_fallback_when_contact_absent(self) -> None:
        self.builder.insert_session("wxid_ghost", summary="ghost", last_timestamp=300)
        store = self.builder.open_store()
        sess = store.sessions("*")["sessions"][0]
        self.assertEqual(sess["display_name"], "wxid_ghost")

    def test_f4_t1_04_is_group_flag_true_for_chatroom_false_for_friend(self) -> None:
        self.builder.upsert_contact("room_1@chatroom", nick_name="一群")
        self.builder.upsert_contact("wxid_pal", nick_name="朋友")
        self.builder.insert_session("room_1@chatroom", last_timestamp=500)
        self.builder.insert_session("wxid_pal", last_timestamp=400)
        store = self.builder.open_store()
        sessions = {s["username"]: s for s in store.sessions("*")["sessions"]}
        self.assertTrue(sessions["room_1@chatroom"]["is_group"])
        self.assertFalse(sessions["wxid_pal"]["is_group"])

    def test_f4_t1_05_preserves_session_fields_and_descending_timestamp_order(self) -> None:
        self.builder.upsert_contact("wxid_old", nick_name="旧会话")
        self.builder.upsert_contact("wxid_new", nick_name="新会话")
        self.builder.insert_session(
            "wxid_old",
            summary="older",
            unread_count=1,
            last_timestamp=1000,
            last_msg_locald_id=11,
            last_msg_sender=2,
        )
        self.builder.insert_session(
            "wxid_new",
            summary="newer",
            unread_count=3,
            last_timestamp=2000,
            last_msg_locald_id=22,
            last_msg_sender=3,
        )
        call_log = []
        store = self.builder.open_store(call_log=call_log)
        first = store.sessions("*")
        self.assertEqual([s["username"] for s in first["sessions"]], ["wxid_new", "wxid_old"])
        self.assertEqual(first["sessions"][0]["summary"], "newer")
        self.assertEqual(first["sessions"][0]["unread_count"], 3)
        self.assertEqual(first["sessions"][0]["last_timestamp"], 2000)
        self.assertEqual(first["sessions"][0]["last_msg_locald_id"], 22)
        self.assertEqual(first["sessions"][0]["last_msg_sender"], 3)

        # Updating contact.db invalidates cache and reflects updated remark.
        self.builder.upsert_contact("wxid_new", nick_name="新会话", remark="置顶备注")
        refreshed = store.sessions("*")
        self.assertEqual(refreshed["sessions"][0]["display_name"], "置顶备注")
        self.assertGreaterEqual(len(call_log), 4)


class TestNativeDataF4SessionsContactJoinTier2(_NativeDataE2EBase):
    """Tier 2 boundary & error tests for `sessions("*")` contact join (F4)."""

    def test_f4_t2_01_empty_session_table_returns_empty_list(self) -> None:
        store = self.builder.open_store()
        self.assertEqual(store.sessions("*"), {"target": "*", "sessions": []})

    def test_f4_t2_02_missing_contact_db_raises_snapshot_error_and_empty_contact_table_falls_back(self) -> None:
        self.builder.insert_session("wxid_only", summary="s", last_timestamp=100)
        store = self.builder.open_store()
        # Empty contact table -> fallback to username
        self.assertEqual(store.sessions("*")["sessions"][0]["display_name"], "wxid_only")

        # Missing contact.db file -> clean DatabaseSnapshotError (not FileNotFoundError)
        self.builder.remove_contact_db()
        with self.assertRaises(DatabaseSnapshotError):
            store.sessions("*")

    def test_f4_t2_03_duplicate_remark_or_nickname_resolves_without_ambiguity_in_sessions_star(self) -> None:
        self.builder.upsert_contact("wxid_dup_a", nick_name="甲", remark="同名")
        self.builder.upsert_contact("wxid_dup_b", nick_name="乙", remark="同名")
        self.builder.insert_session("wxid_dup_a", last_timestamp=200)
        self.builder.insert_session("wxid_dup_b", last_timestamp=100)
        store = self.builder.open_store()
        sessions = store.sessions("*")["sessions"]
        self.assertEqual([s["username"] for s in sessions], ["wxid_dup_a", "wxid_dup_b"])
        self.assertEqual([s["display_name"] for s in sessions], ["同名", "同名"])

    def test_f4_t2_04_invalid_limits_zero_101_bool_rejected(self) -> None:
        store = self.builder.open_store()
        for bad_limit in (0, 101, True, False, -1):
            with self.assertRaises(DatabaseQueryError):
                store.sessions("*", limit=bad_limit)  # type: ignore[arg-type]

    def test_f4_t2_05_empty_or_whitespace_target_rejected(self) -> None:
        store = self.builder.open_store()
        for bad_target in ("", "   ", " wxid_friend", "wxid_friend "):
            with self.assertRaises(TargetNotFound):
                store.sessions(bad_target)
            with self.assertRaises(TargetNotFound):
                store.resolve(bad_target)

    def test_f4_t2_06_single_target_sessions_with_ambiguous_name_rejected_while_username_succeeds(self) -> None:
        self.builder.upsert_contact("wxid_dup_a", nick_name="甲", remark="同名")
        self.builder.upsert_contact("wxid_dup_b", nick_name="乙", remark="同名")
        self.builder.insert_session("wxid_dup_a", last_timestamp=200)
        self.builder.insert_session("wxid_dup_b", last_timestamp=100)
        store = self.builder.open_store()

        with self.assertRaises(TargetAmbiguous):
            store.sessions("同名")

        single = store.sessions("wxid_dup_a")
        self.assertEqual(single["resolve"], {"username": "wxid_dup_a", "display_name": "同名"})
        self.assertEqual(len(single["sessions"]), 1)
        self.assertEqual(single["sessions"][0]["display_name"], "同名")


if __name__ == "__main__":
    unittest.main()
