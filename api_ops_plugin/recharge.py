"""Paid recharge workflow. Chat text declares intent; only native receipts authorize credit."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import uuid
from weakref import WeakValueDictionary
from decimal import Decimal
from pathlib import Path
from collections.abc import Mapping

if __package__:
    from .branding import site_label
else:
    from branding import site_label


INTENT_TTL = 900
SITE_PATTERNS = {
    "fuhuayun": re.compile(r"站点A|站点a|(?<![a-z])(?:sub2api|fuhuayun)(?![a-z])", re.IGNORECASE),
    "haina": re.compile(r"站点B|站点b|(?<![a-z])(?:newapi|haina)(?![a-z])", re.IGNORECASE),
}
MONEY_RE = re.compile(r"(?:[¥￥]\s*)?([0-9]{1,6}(?:\.[0-9]{1,2})?)\s*(?:元)?")


def parse_cny(value: str) -> Decimal:
    match = MONEY_RE.fullmatch(str(value).strip())
    if match is None:
        raise ValueError("无法确认转账币种和人民币金额，暂不领取。")
    amount = Decimal(match[1])
    if amount <= 0:
        raise ValueError("充值金额必须大于零。")
    return amount


def recharge_site(text: str) -> str | None:
    if re.match(r"^/?充值核对(?:\s|$)", text):
        return None
    if not re.search(r"充值|充到|充入|充进|充点|充个", text):
        return None
    if re.search(r"[？?]|怎么|如何|为什么|多久|能否|教程|吗[。！!\s]*$", text):
        return None
    command = text.strip().lstrip("/")
    if not re.match(r"^(?:请|麻烦)?\s*(?:(?:帮我|给我|替我|我要|我想要?|我需要)\s*)?(?:充值|充到|充入|充进|充点|充个)", command):
        return None
    sites = [site for site, pattern in SITE_PATTERNS.items() if pattern.search(text)]
    if len(sites) != 1:
        raise ValueError("请明确一个充值站点：站点A或站点B，例如“帮我充值到站点A”。")
    return sites[0]


class RechargeStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS recharge_intents (
                receiver TEXT NOT NULL, payer TEXT NOT NULL, group_id TEXT NOT NULL,
                site TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                PRIMARY KEY (receiver, payer)
            );
            CREATE TABLE IF NOT EXISTS recharge_orders (
                order_id TEXT PRIMARY KEY, receiver TEXT NOT NULL, transfer_id TEXT NOT NULL,
                payer TEXT NOT NULL, group_id TEXT NOT NULL, session_id TEXT NOT NULL,
                site TEXT NOT NULL, username TEXT NOT NULL, user_id TEXT NOT NULL,
                amount_cny TEXT NOT NULL, amount_usd TEXT NOT NULL, quota INTEGER,
                message_id TEXT NOT NULL, phase TEXT NOT NULL, receipt TEXT,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                UNIQUE (receiver, transfer_id)
            );
        """)

    def pending(self, receiver: str, payer: str):
        return self.conn.execute(
            "SELECT * FROM recharge_orders WHERE receiver=? AND payer=? AND phase!='credited' LIMIT 1",
            (receiver, payer),
        ).fetchone()

    def intent(self, receiver: str, payer: str):
        return self.conn.execute(
            "SELECT * FROM recharge_intents WHERE receiver=? AND payer=?", (receiver, payer),
        ).fetchone()

    def set_intent(self, receiver: str, payer: str, group: str, site: str, timestamp: int):
        self.conn.execute(
            "INSERT INTO recharge_intents VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(receiver,payer) DO UPDATE SET group_id=excluded.group_id,site=excluded.site,"
            "created_at=excluded.created_at,expires_at=excluded.expires_at",
            (receiver, payer, group, site, timestamp, timestamp + INTENT_TTL),
        )

    def order(self, receiver: str, transfer_id: str):
        return self.conn.execute(
            "SELECT * FROM recharge_orders WHERE receiver=? AND transfer_id=?", (receiver, transfer_id),
        ).fetchone()

    def phase(self, order_id: str, expected: str, phase: str, *, receipt=None):
        changed = self.conn.execute(
            "UPDATE recharge_orders SET phase=?,updated_at=?,receipt=COALESCE(?,receipt) "
            "WHERE order_id=? AND phase=?",
            (phase, int(time.time()), json.dumps(receipt, ensure_ascii=False) if receipt else None,
             order_id, expected),
        ).rowcount
        if changed != 1:
            raise RuntimeError("充值订单状态已变化，停止重复执行。")

    def reserve(self, *, receiver, payer, group, session, site, username, user_id,
                amount, amount_usd, quota, message_id, transfer_id):
        timestamp = int(time.time())
        order_id = uuid.uuid4().hex
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.pending(receiver, payer) or self.order(receiver, transfer_id):
                raise ValueError("已有待核对充值或相同转账，禁止重复领取、入账。")
            self.conn.execute(
                "INSERT INTO recharge_orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, receiver, transfer_id, payer, group, session, site, username, user_id,
                 str(amount), str(amount_usd), quota, message_id, "receiving", None,
                 timestamp, timestamp),
            )
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return self.order(receiver, transfer_id)


class RechargeService:
    def __init__(
        self,
        path: Path,
        *,
        sub2_getter,
        newapi_getter,
        enabled: bool = True,
        rates: Mapping[str, Decimal | str | float] | None = None,
    ):
        self.store = RechargeStore(path)
        self.sub2_getter = sub2_getter
        self.newapi_getter = newapi_getter
        self.enabled = enabled
        self.rates = {
            site: Decimal(str(value))
            for site, value in (rates or {}).items()
            if str(value).strip()
        }
        self._payer_locks = WeakValueDictionary()

    async def handle(self, event, actor, text: str) -> str | None:
        if not self.enabled:
            return None
        if actor.platform != "wechat_desktop":
            return None
        message_obj = getattr(event, "message_obj", None)
        raw = getattr(message_obj, "raw_message", None)
        if not isinstance(raw, dict):
            return None
        app = raw.get("app_message") or {}
        if not isinstance(app, dict):
            return None
        is_transfer = raw.get("type") == 49 and app.get("type") == 2000
        # Rich media titles and quoted messages cannot create payment instructions.
        site = recharge_site(text) if raw.get("type") == 1 else None
        if not is_transfer and site is None:
            return None
        receiver = str(message_obj.self_id)
        payer = actor.actor_id
        if not receiver or not payer or raw.get("sender") != payer or raw.get("direction") != "incoming":
            raise ValueError("无法核实充值发起人，未执行收款。")
        platform = event.platform
        wait_started = time.perf_counter()
        # Serialize one payer's intent and payment; desktop mutations retain their shared lock.
        async with self._payer_locks.setdefault((receiver, payer), asyncio.Lock()):
            if site is not None:
                if actor.role != "group_chat" or (raw.get("mentions") or {}).get("at_self") is not True:
                    return "请在已启用的群聊中真正 @机器人，并明确一个充值站点。"
                pending = self.store.pending(receiver, payer)
                if pending:
                    return f"上笔充值待核对，单号 {pending['order_id']}，请联系管理员；不会重复领取或加额。"
                if (self.sub2_getter() if site == "fuhuayun" else self.newapi_getter()) is None:
                    return "该站充值接口未配置，暂时不能接收充值转账。"
                if site not in self.rates:
                    return "该站充值兑换比例未配置，暂时不能接收充值转账。"
                timestamp = int(time.time())
                await platform.watch_recharge(payer, actor.group_id, timestamp + INTENT_TTL)
                self.store.set_intent(receiver, payer, actor.group_id, site, timestamp)
                return (f"可以，充值到{site_label(site)}，兑换比例 1 元人民币 = {self.rates[site].normalize():f}＄。"
                        "请在15分钟内向本微信转账，转账备注只填写该站的准确用户名或登录邮箱。"
                        "核对并领取到账后才会增加余额；每次请求对应一笔转账。")
            return await self._transfer(event, actor, raw, receiver, payer,
                                        lock_wait_ms=round((time.perf_counter() - wait_started) * 1000, 2))

    async def _transfer(self, event, actor, raw, receiver, payer, *, lock_wait_ms=0):
        started = time.perf_counter()
        timings = {"lock_wait": lock_wait_ms}
        transfer = raw["app_message"].get("transfer")
        if not isinstance(transfer, dict):
            return "转账字段尚不能核验，未领取，未增加余额。"
        transfer_id = transfer.get("transferid", "")
        if not isinstance(transfer_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", transfer_id):
            return "缺少可核验的微信转账流水号，未领取。"
        previous = self.store.order(receiver, transfer_id)
        if previous:
            if previous["payer"] != payer:
                return "转账身份不匹配，已停止。"
            if previous["phase"] == "credited":
                return self._success(previous)
            return f"该笔转账正在处理或待核对，单号 {previous['order_id']}；不会重复领取或加额。"
        intent = self.store.intent(receiver, payer)
        if intent is None or intent["expires_at"] <= time.time():
            return "没有有效充值请求，未领取；请先在群里 @机器人，指定站点A或站点B。"
        if actor.group_id and actor.group_id != intent["group_id"]:
            return "这笔转账与发起充值的群聊不一致，未领取。"
        if transfer.get("paysubtype") != "1" or transfer.get("receiver_username") != receiver:
            return "该消息不是发给本微信的待领取转账，未增加余额。"
        if transfer.get("payer_username") not in (None, "", payer):
            return "转账付款人与发起人不一致，未领取。"
        created_at = raw.get("created_at")
        if not isinstance(created_at, int) or created_at < intent["created_at"] or created_at > time.time() + 60:
            return "转账时间不在本次充值请求内，未领取。"
        amount = parse_cny(transfer.get("feedesc", ""))
        username = str(transfer.get("pay_memo", "")).strip()
        if not username or len(username) > 128 or any(c.isspace() or ord(c) < 32 for c in username):
            return "转账备注必须只填写该站准确用户名或登录邮箱，未领取。"
        site = intent["site"]
        rate = self.rates.get(site)
        if rate is None:
            return f"{site_label(site)}充值兑换比例未配置，未领取转账。"
        client = self.sub2_getter() if site == "fuhuayun" else self.newapi_getter()
        if client is None:
            return "充值接口不可用，未领取转账。"
        if site == "fuhuayun":
            client._write_headers(idempotency_key="wechat-recharge-preflight")
        if site == "haina":
            user, quota_per_unit = await asyncio.gather(
                client.find_recharge_user(username), client.get_recharge_quota_per_unit(),
            )
        else:
            user = await client.find_recharge_user(username)
        if user is None or not user.get("id"):
            return f"{site_label(site)}未找到唯一且完全匹配的用户名或登录邮箱，未领取转账。"
        quota = None
        if site == "haina":
            quota_decimal = amount * rate * quota_per_unit
            if quota_decimal != quota_decimal.to_integral_value():
                return "站点额度单位不能精确表示本次充值金额，未领取。"
            quota = int(quota_decimal)
        timings["preflight"] = round((time.perf_counter() - started) * 1000, 2)
        order = self.store.reserve(
            receiver=receiver, payer=payer, group=intent["group_id"], session=event.message_obj.session_id,
            site=site, username=username, user_id=str(user["id"]), amount=amount,
            amount_usd=amount * rate, quota=quota,
            message_id=str(raw.get("id", "")), transfer_id=transfer_id,
        )
        # Persist before either external mutation. Cancellation/crash leaves a visible pending order.
        receipt_started = time.perf_counter()
        try:
            receipt = await event.platform.receive_recharge_transfer(
                raw, session_id=event.message_obj.session_id, self_id=receiver,
            )
            if (receipt.get("evidence") != "native-transfer-received"
                    or receipt.get("transfer_id") != transfer_id or receipt.get("receiver") != receiver
                    or not receipt.get("receipt_message_id")
                    or parse_cny(receipt.get("amount_cny", "")) != amount
                    or receipt.get("memo") != username):
                raise ValueError("缺少与本单一致的原生收款凭证")
        except Exception as exc:  # noqa: BLE001 - external payment result may be uncertain
            timings["receipt"] = round((time.perf_counter() - receipt_started) * 1000, 2)
            self.store.phase(order["order_id"], "receiving", "receipt_uncertain",
                             receipt={"error_type": type(exc).__name__, "stage": "receipt", "timings_ms": timings})
            return f"收款尚未核实，未增加余额，已停单等待管理员核对。单号 {order['order_id']}。"
        timings["receipt"] = round((time.perf_counter() - receipt_started) * 1000, 2)
        receipt["timings_ms"] = timings
        self.store.phase(order["order_id"], "receiving", "received", receipt=receipt)
        self.store.phase(order["order_id"], "received", "crediting")
        credit_started = time.perf_counter()
        try:
            if site == "fuhuayun":
                await client.credit_user_balance(
                    order["user_id"], float(Decimal(order["amount_usd"])),
                    notes=f"微信充值:{order['order_id']}", idempotency_key=f"wechat-recharge:{order['order_id']}",
                )
            else:
                await client.credit_user_quota(order["user_id"], quota)
        except Exception as exc:  # noqa: BLE001 - never retry an uncertain upstream money write
            timings["credit"] = round((time.perf_counter() - credit_started) * 1000, 2)
            receipt.update(error_type=type(exc).__name__, stage="credit")
            self.store.phase(order["order_id"], "crediting", "credit_uncertain", receipt=receipt)
            return f"已核实收款，站点加额结果待核对；不会重复加额。请联系管理员，单号 {order['order_id']}。"
        timings["credit"] = round((time.perf_counter() - credit_started) * 1000, 2)
        timings["total"] = round((time.perf_counter() - started) * 1000, 2)
        self.store.phase(order["order_id"], "crediting", "credited", receipt=receipt)
        self.store.conn.execute("DELETE FROM recharge_intents WHERE receiver=? AND payer=?", (receiver, payer))
        return self._success(order)

    @staticmethod
    def _success(order) -> str:
        return (f"充值成功：{site_label(order['site'])}，实收 ¥{Decimal(order['amount_cny']):.2f}，"
                f"账号 {order['username']} 已增加 {Decimal(order['amount_usd']):.2f}＄。"
                f"单号 {order['order_id']}。")
