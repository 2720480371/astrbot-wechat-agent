from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import types
import unittest

from _stubs import FakeContext, FakeEvent, install_astrbot_stubs

install_astrbot_stubs()

from context_compactor import (  # noqa: E402
    compact_conversation,
    compact_newapi_channels_payload,
    compact_sub2_accounts_payload,
    estimate_messages_tokens,
    split_message_rounds,
)
from main import Main  # noqa: E402


class _FakeConv:
    def __init__(self, cid: str, history: list[dict], token_usage: int = 0) -> None:
        self.cid = cid
        self.history = json.dumps(history, ensure_ascii=False)
        self.token_usage = token_usage


class _FakeConvManager:
    def __init__(self) -> None:
        self.curr_by_umo: dict[str, str] = {}
        self.convs: dict[str, _FakeConv] = {}
        self.updates: list[dict] = []

    async def get_curr_conversation_id(self, umo: str) -> str | None:
        return self.curr_by_umo.get(umo)

    async def get_conversation(self, umo: str, cid: str):
        return self.convs.get(cid)

    async def update_conversation(
        self,
        *,
        unified_msg_origin: str,
        conversation_id: str | None = None,
        history: list[dict] | None = None,
        token_usage: int | None = None,
        **kwargs,
    ) -> None:
        cid = conversation_id or self.curr_by_umo.get(unified_msg_origin)
        conv = self.convs[cid]
        if history is not None:
            conv.history = json.dumps(history, ensure_ascii=False)
        if token_usage is not None:
            conv.token_usage = token_usage
        self.updates.append({"umo": unified_msg_origin, "cid": cid, "history": history, "token_usage": token_usage})


class _FakeProvider:
    def __init__(self, reply: str = "", fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.calls: list[dict] = []

    async def text_chat(self, *, prompt: str = "", system_prompt: str = "", **kwargs):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt})
        if self.fail:
            raise TimeoutError("upstream slow")
        return types.SimpleNamespace(completion_text=self.reply)


class _CompactorContext(FakeContext):
    def __init__(self, conv_mgr: _FakeConvManager, provider: _FakeProvider | None = None) -> None:
        super().__init__()
        self.conversation_manager = conv_mgr
        self._prov = provider

    def get_using_provider(self, umo: str = ""):
        return self._prov


class ContextCompactorTests(unittest.IsolatedAsyncioTestCase):
    def test_split_message_rounds_preserves_system_and_tool_pairs(self) -> None:
        msgs = [
            {"role": "system", "content": "sys1"},
            {"role": "user", "content": "查一下状态"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "api_ops_system_status"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'},
            {"role": "assistant", "content": "系统正常"},
            {"role": "user", "content": "谢谢"},
            {"role": "assistant", "content": "不客气"},
        ]
        sys_msgs, rounds = split_message_rounds(msgs)
        self.assertEqual(len(sys_msgs), 1)
        self.assertEqual(sys_msgs[0]["content"], "sys1")
        self.assertEqual(len(rounds), 2)
        self.assertEqual([m["role"] for m in rounds[0]], ["user", "assistant", "tool", "assistant"])
        self.assertEqual([m["role"] for m in rounds[1]], ["user", "assistant"])

    def test_compact_newapi_channels_and_sub2_accounts_shrinks_bloat(self) -> None:
        huge_models = ",".join(f"model-name-{i:03d}" for i in range(120))
        raw = {
            "data": {
                "items": [
                    {
                        "id": idx,
                        "name": f"专线{idx}",
                        "type": 1,
                        "status": 1,
                        "group": "pro,plus",
                        "priority": 10,
                        "weight": 5,
                        "response_time": 420,
                        "models": huge_models,
                        "model_mapping": json.dumps({f"a{k}": f"b{k}" for k in range(80)}),
                        "other_info": "x" * 1000,
                    }
                    for idx in range(1, 21)
                ]
            }
        }
        before_snapshot = copy.deepcopy(raw)
        compacted = compact_newapi_channels_payload(raw)
        # Never mutates caller's dict
        self.assertEqual(raw, before_snapshot)

        before_len = len(json.dumps(raw, ensure_ascii=False))
        after_len = len(json.dumps(compacted, ensure_ascii=False))
        self.assertLess(after_len, before_len * 0.2)

        ch0 = compacted["data"]["items"][0]
        self.assertEqual(ch0["id"], 1)
        self.assertEqual(ch0["name"], "专线1")
        self.assertEqual(ch0["status"], 1)
        self.assertEqual(ch0["group"], "pro,plus")
        self.assertEqual(ch0["models_count"], 120)
        self.assertEqual(len(ch0["models_sample"]), 8)
        self.assertNotIn("model_mapping", ch0)
        self.assertNotIn("other_info", ch0)

        sub2_raw = {
            "data": {
                "items": [
                    {"id": 1, "name": "acc1", "status": "active", "notes": "Z" * 1500}
                ]
            }
        }
        sub2_comp = compact_sub2_accounts_payload(sub2_raw)
        self.assertIn("...[truncated]", sub2_comp["data"]["items"][0]["notes"])
        self.assertLess(len(sub2_comp["data"]["items"][0]["notes"]), 450)

    async def test_compact_conversation_e2e_and_timeout_fallback(self) -> None:
        huge_tool = json.dumps({"channels": [{"id": i, "models": "m," * 100} for i in range(40)]}, ensure_ascii=False)
        history = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "查看全部渠道"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "function": {"name": "api_ops_newapi_list_channels"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": huge_tool},
            {"role": "assistant", "content": "共20个渠道，启用15个。"},
            {"role": "user", "content": "查一下状态"},
            {"role": "assistant", "content": "双站健康正常。"},
            {"role": "user", "content": "最近那条公告是什么？"},
            {"role": "assistant", "content": "昨天发布了国模升级公告。"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好。"},
        ]
        mgr = _FakeConvManager()
        umo = "wechat_desktop:FriendMessage:wxid_owner"
        mgr.curr_by_umo[umo] = "conv_1"
        mgr.convs["conv_1"] = _FakeConv("conv_1", history, token_usage=34056)

        prov = _FakeProvider(reply="1. 【用户目标与偏好】：运维巡检。\n2. 【关键事实与结论】：20个渠道中15个启用。")
        ctx = _CompactorContext(mgr, prov)

        res = await compact_conversation(ctx, umo, keep_recent_turns=2)
        self.assertIn("对话历史压缩完成", res)
        self.assertIn("11 → 7 条", res)
        self.assertEqual(len(prov.calls), 1)
        # Summarizer prompt bounded instead of dumping the whole raw JSON
        self.assertIn("工具返回已截断", prov.calls[0]["prompt"])

        new_hist = json.loads(mgr.convs["conv_1"].history)
        self.assertEqual(new_hist[0]["content"], "system prompt")
        self.assertIn("【历史对话压缩摘要】", new_hist[1]["content"])
        self.assertEqual(new_hist[2]["role"], "assistant")
        # Recent 2 turns kept verbatim at tail
        self.assertEqual([m["content"] for m in new_hist[-4:]], ["最近那条公告是什么？", "昨天发布了国模升级公告。", "你好", "你好。"])
        self.assertLess(estimate_messages_tokens(new_hist), 500)
        self.assertEqual(mgr.convs["conv_1"].token_usage, estimate_messages_tokens(new_hist))

        # Test fail-safe fallback when LLM times out
        mgr.convs["conv_2"] = _FakeConv("conv_2", history, token_usage=12000)
        umo2 = "wechat_desktop:FriendMessage:wxid_other"
        mgr.curr_by_umo[umo2] = "conv_2"
        fail_ctx = _CompactorContext(mgr, _FakeProvider(fail=True))
        res_fail = await compact_conversation(fail_ctx, umo2, keep_recent_turns=2)
        self.assertIn("对话历史压缩完成", res_fail)
        fb_hist = json.loads(mgr.convs["conv_2"].history)
        self.assertIn("【历史概览】", fb_hist[1]["content"])

    async def test_main_dispatches_compact_and_isolation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        secret_file = Path(tmp.name) / "api_ops.json"
        secret_file.write_text(
            json.dumps(
                {
                    "sub2api": {"base_url": "https://sub2.example.com", "read_key": "sk-read-123456"},
                    "newapi": {"base_url": "https://newapi.example.com", "admin_token": "tok-123456", "user_id": "4"},
                    "owner_wxids": ["wxid_owner"],
                }
            ),
            encoding="utf-8",
        )
        mgr = _FakeConvManager()
        umo_a = "wechat_desktop:FriendMessage:wxid_owner"
        umo_b = "wechat_desktop:FriendMessage:wxid_other"
        mgr.curr_by_umo[umo_a] = "cid_a"
        mgr.curr_by_umo[umo_b] = "cid_b"
        hist_a = [
            {"role": "user", "content": "A1"},
            {"role": "assistant", "content": "R1"},
            {"role": "user", "content": "A2"},
            {"role": "assistant", "content": "R2"},
            {"role": "user", "content": "A3"},
            {"role": "assistant", "content": "R3"},
        ]
        mgr.convs["cid_a"] = _FakeConv("cid_a", hist_a, token_usage=4000)
        mgr.convs["cid_b"] = _FakeConv("cid_b", copy.deepcopy(hist_a), token_usage=4000)
        ctx = _CompactorContext(mgr, _FakeProvider(reply="摘要A"))

        old_data, old_sec = os.environ.get("API_OPS_DATA_DIR"), os.environ.get("API_OPS_SECRET_FILE")
        os.environ["API_OPS_DATA_DIR"] = str(Path(tmp.name) / "data")
        os.environ["API_OPS_SECRET_FILE"] = str(secret_file)
        try:
            plugin = Main(context=ctx, config={"owner_wxids": ["wxid_owner"]})
            await plugin.initialize()
            try:
                ev1 = FakeEvent(platform="wechat_desktop", sender_id="wxid_owner", unified_msg_origin=umo_a, message_str="/compact")
                out1 = [m async for m in plugin.on_qqbot_message(ev1)]
                self.assertEqual(len(out1), 1)
                self.assertTrue(getattr(ev1, "_stopped", False))
                self.assertIn("对话历史压缩完成", out1[0])
                # Conversation B untouched!
                self.assertEqual(len(json.loads(mgr.convs["cid_b"].history)), 6)

                ev2 = FakeEvent(platform="wechat_desktop", sender_id="wxid_other", unified_msg_origin=umo_b, message_str="压缩")
                out2 = [m async for m in plugin.on_qqbot_message(ev2)]
                self.assertEqual(len(out2), 1)
                self.assertTrue(getattr(ev2, "_stopped", False))
                self.assertIn("对话历史压缩完成", out2[0])
            finally:
                await plugin.terminate()
        finally:
            if old_data is None:
                os.environ.pop("API_OPS_DATA_DIR", None)
            else:
                os.environ["API_OPS_DATA_DIR"] = old_data
            if old_sec is None:
                os.environ.pop("API_OPS_SECRET_FILE", None)
            else:
                os.environ["API_OPS_SECRET_FILE"] = old_sec


if __name__ == "__main__":
    unittest.main()
