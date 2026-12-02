from __future__ import annotations

from contextlib import contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

if __package__:
    from .branding import SITE_FUHUAYUN, SITE_HAINA, beijing_now, beijing_today_str
else:
    from branding import SITE_FUHUAYUN, SITE_HAINA, beijing_now, beijing_today_str


class BudgetExceededError(RuntimeError):
    """Raised when a reward batch would exceed the Beijing-day hard USD budget."""


class DuplicateRewardError(RuntimeError):
    """Raised when an idempotent reward_key has already been reserved or issued."""


DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "daily_hard_budget_usd": 2.0,
    "binding_mode": "owner_approve",  # "owner_approve" | "instant"
    "checkin_enabled": True,
    "checkin_min_usd": 0.05,
    "checkin_max_usd": 0.20,
    "streak_days": 7,
    "streak_bonus_usd": 0.50,
    "lottery_enabled": True,
    "lottery_daily_free_draws": 1,
    "lottery_recharge_unit_usd": 10.0,
    "lottery_pity_threshold": 10,
    "lottery_prizes": [
        {"id": "p_thanks", "name": "谢谢参与（积攒保底）", "kind": "thanks", "amount_usd": 0.0, "weight": 45, "is_grand_prize": False},
        {"id": "p_small", "name": "幸运小红包", "kind": "balance", "amount_usd": 0.05, "weight": 35, "is_grand_prize": False},
        {"id": "p_mid", "name": "进阶算力金", "kind": "balance", "amount_usd": 0.15, "weight": 15, "is_grand_prize": False},
        {"id": "p_grand", "name": "超级锦鲤大奖", "kind": "balance", "amount_usd": 0.50, "weight": 5, "is_grand_prize": True},
    ],
    "growth_tasks": [
        {"id": "first_bind", "name": "完成账号绑定", "mode": "once", "metric": "bound", "target": 1, "reward_usd": 0.05, "enabled": True},
        {"id": "streak_3", "name": "连续签到 3 天", "mode": "once", "metric": "streak_days", "target": 3, "reward_usd": 0.15, "enabled": True},
        {"id": "total_checkin_7", "name": "累计签到 7 天", "mode": "once", "metric": "total_checkin_days", "target": 7, "reward_usd": 0.30, "enabled": True},
        {"id": "today_spend_1", "name": "今日消费满 1 USD", "mode": "daily", "metric": "today_spend_usd", "target": 1.0, "reward_usd": 0.10, "enabled": True},
        {"id": "periodic_checkin_5", "name": "每累计签到 5 天", "mode": "periodic", "metric": "total_checkin_days", "target": 5, "reward_usd": 0.20, "enabled": True},
    ],
    "ranking_rewards_enabled": False,
    "ranking_top_rewards": [0.10, 0.05, 0.02],
    "transfer_enabled": False,
    "transfer_min_usd": 0.10,
    "transfer_max_usd": 50.0,
    "transfer_daily_limit_usd": 100.0,
    "transfer_fee_rate": 0.0,
    "command_cooldown_seconds": 3.0,
    "last_daily_digest_date": "",
    "group_policies": {},
}


class CommunityStore:
    """SQLite WAL persistence with atomic Beijing-day hard USD budget enforcement."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._conn_obj: sqlite3.Connection | None = None
        self._schema_ready = False
        self._cooldowns: dict[str, float] = {}

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn_obj is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn_obj = conn
            if not self._schema_ready:
                self._init_schema(conn)
                self._schema_ready = True
        return self._conn_obj

    @property
    def _conn(self) -> sqlite3.Connection:
        return self.conn

    def close(self) -> None:
        if self._conn_obj is not None:
            try:
                self._conn_obj.close()
            except Exception:
                pass
            self._conn_obj = None

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wechat_bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    site_user_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    verify_code TEXT NOT NULL DEFAULT '',
                    verify_expires_at INTEGER NOT NULL DEFAULT 0,
                    bound_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(wxid, site),
                    UNIQUE(site, site_user_id)
                );

                CREATE TABLE IF NOT EXISTS activity_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS checkin_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    bj_date TEXT NOT NULL,
                    streak_count INTEGER NOT NULL DEFAULT 1,
                    reward_usd REAL NOT NULL DEFAULT 0.0,
                    ledger_id INTEGER,
                    created_at INTEGER NOT NULL,
                    UNIQUE(wxid, site, bj_date)
                );

                CREATE TABLE IF NOT EXISTS lottery_state (
                    wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    bj_date_free_used TEXT NOT NULL DEFAULT '',
                    extra_draws INTEGER NOT NULL DEFAULT 0,
                    pity_counter INTEGER NOT NULL DEFAULT 0,
                    last_recharge_usd REAL NOT NULL DEFAULT 0.0,
                    total_draws INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(wxid, site)
                );

                CREATE TABLE IF NOT EXISTS growth_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    round_index INTEGER NOT NULL DEFAULT 1,
                    ledger_id INTEGER,
                    created_at INTEGER NOT NULL,
                    UNIQUE(wxid, site, task_id, round_index)
                );

                CREATE TABLE IF NOT EXISTS reward_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reward_key TEXT NOT NULL UNIQUE,
                    wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    site_user_id TEXT NOT NULL,
                    bj_date TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    amount_usd REAL NOT NULL DEFAULT 0.0,
                    delivery_mode TEXT NOT NULL DEFAULT 'balance',
                    redemption_code TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'reserved',
                    error_detail TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reward_ledger_bj_status
                    ON reward_ledger(bj_date, status);
                CREATE INDEX IF NOT EXISTS idx_reward_ledger_wxid_created
                    ON reward_ledger(wxid, created_at DESC);

                CREATE TABLE IF NOT EXISTS transfer_requests (
                    code TEXT PRIMARY KEY,
                    sender_wxid TEXT NOT NULL,
                    site TEXT NOT NULL,
                    from_user_id TEXT NOT NULL,
                    from_email TEXT NOT NULL,
                    to_user_id TEXT NOT NULL,
                    to_email TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    fee_usd REAL NOT NULL,
                    net_usd REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
        )

    # --- Settings & Templates ---

    def get_settings(self) -> dict[str, Any]:
        settings = copy.deepcopy(DEFAULT_SETTINGS)
        rows = self._conn.execute("SELECT key, value_json FROM activity_settings").fetchall()
        for k, raw in rows:
            try:
                settings[str(k)] = json.loads(str(raw))
            except (TypeError, ValueError):
                continue
        return settings

    def update_setting(self, key: str, value: Any) -> dict[str, Any]:
        if key not in DEFAULT_SETTINGS:
            raise ValueError(f"不支持的配置项: {key}")
        now = int(time.time())
        encoded = json.dumps(value, ensure_ascii=False)
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO activity_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, encoded, now),
            )
        return self.get_settings()

    def apply_template(self, template_name: str, *, daily_hard_budget_usd: float | None = None) -> dict[str, Any]:
        name = str(template_name or "").strip()
        updates: dict[str, Any]
        if name in {"轻量", "lite"}:
            updates = {
                "enabled": True,
                "checkin_enabled": True,
                "checkin_min_usd": 0.01,
                "checkin_max_usd": 0.05,
                "streak_bonus_usd": 0.0,
                "lottery_enabled": False,
                "ranking_rewards_enabled": False,
                "daily_hard_budget_usd": 0.50 if daily_hard_budget_usd is None else float(daily_hard_budget_usd),
            }
        elif name in {"活跃", "active"}:
            updates = {
                "enabled": True,
                "checkin_enabled": True,
                "checkin_min_usd": 0.05,
                "checkin_max_usd": 0.20,
                "streak_days": 7,
                "streak_bonus_usd": 0.50,
                "lottery_enabled": True,
                "lottery_recharge_unit_usd": 10.0,
                "lottery_pity_threshold": 10,
                "ranking_rewards_enabled": True,
                "ranking_top_rewards": [0.10, 0.05, 0.02],
                "daily_hard_budget_usd": 5.00 if daily_hard_budget_usd is None else float(daily_hard_budget_usd),
            }
        else:
            raise ValueError("模板仅支持：轻量、活跃")

        if updates["daily_hard_budget_usd"] < 0:
            raise ValueError("每日硬预算不能为负数")
        now = int(time.time())
        with self._tx() as conn:
            for key, val in updates.items():
                conn.execute(
                    """
                    INSERT INTO activity_settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(val, ensure_ascii=False), now),
                )
        return self.get_settings()

    # --- Group Policies & Cooldown ---

    def is_group_activities_enabled(self, group_id: str | None) -> bool:
        gid = str(group_id or "").strip()
        if not gid:
            return True
        policies = self.get_settings().get("group_policies") or {}
        entry = policies.get(gid)
        if not isinstance(entry, dict):
            return True
        return bool(entry.get("activities_enabled", True))

    def set_group_activity_enabled(self, group_id: str, enabled: bool) -> dict[str, Any]:
        gid = str(group_id or "").strip()
        if not gid:
            raise ValueError("群 ID 不能为空")
        policies = dict(self.get_settings().get("group_policies") or {})
        cur = dict(policies.get(gid) or {})
        cur["activities_enabled"] = bool(enabled)
        policies[gid] = cur
        return self.update_setting("group_policies", policies)

    def check_cooldown(self, actor_key: str, *, now: float | None = None) -> float:
        """Return 0.0 if allowed (and records timestamp), else remaining seconds."""
        cd = float(self.get_settings().get("command_cooldown_seconds") or 0.0)
        if cd <= 0 or not actor_key:
            return 0.0
        cur = time.monotonic() if now is None else float(now)
        last = self._cooldowns.get(actor_key)
        if last is not None and (cur - last) < cd:
            return round(cd - (cur - last), 1)
        self._cooldowns[actor_key] = cur
        return 0.0

    # --- Account Bindings ---

    @staticmethod
    def _row_to_binding(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "id": int(row[0]),
            "wxid": str(row[1]),
            "site": str(row[2]),
            "site_user_id": str(row[3]),
            "email": str(row[4]),
            "username": str(row[5]),
            "status": str(row[6]),
            "verify_code": str(row[7]),
            "verify_expires_at": int(row[8]),
            "bound_at": int(row[9]),
            "updated_at": int(row[10]),
        }

    def get_bindings(self, wxid: str, *, include_pending: bool = False) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, wxid, site, site_user_id, email, username, status, "
            "verify_code, verify_expires_at, bound_at, updated_at "
            "FROM wechat_bindings WHERE wxid = ?"
        )
        if not include_pending:
            sql += " AND status = 'active'"
        sql += " ORDER BY site ASC"
        rows = self._conn.execute(sql, (str(wxid),)).fetchall()
        return [self._row_to_binding(r) for r in rows]

    def get_binding(self, wxid: str, site: str, *, include_pending: bool = False) -> dict[str, Any] | None:
        for item in self.get_bindings(wxid, include_pending=include_pending):
            if item["site"] == site:
                return item
        return None

    def list_all_bindings(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, wxid, site, site_user_id, email, username, status, "
            "verify_code, verify_expires_at, bound_at, updated_at FROM wechat_bindings"
        )
        params: list[Any] = []
        if status:
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_binding(r) for r in rows]

    def upsert_binding(
        self,
        *,
        wxid: str,
        site: str,
        site_user_id: str,
        email: str,
        username: str = "",
        active: bool = True,
        verify_code: str = "",
        verify_ttl_seconds: int = 600,
    ) -> dict[str, Any]:
        if site not in {SITE_FUHUAYUN, SITE_HAINA}:
            raise ValueError("不支持的站点标识")
        now = int(time.time())
        status = "active" if active else "pending"
        expires = 0 if active else now + int(verify_ttl_seconds)
        bound_at = now if active else 0
        with self._tx() as conn:
            owner_row = conn.execute(
                "SELECT wxid, status FROM wechat_bindings WHERE site = ? AND site_user_id = ?",
                (site, str(site_user_id)),
            ).fetchone()
            if owner_row is not None and str(owner_row[0]) != str(wxid):
                if str(owner_row[1]) == "active":
                    raise ValueError("该站点账号已被其他微信绑定，请先联系管理员解绑。")
                conn.execute(
                    "DELETE FROM wechat_bindings WHERE site = ? AND site_user_id = ? AND status = 'pending'",
                    (site, str(site_user_id)),
                )
            conn.execute(
                """
                INSERT INTO wechat_bindings (
                    wxid, site, site_user_id, email, username, status,
                    verify_code, verify_expires_at, bound_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(wxid, site) DO UPDATE SET
                    site_user_id = excluded.site_user_id,
                    email = excluded.email,
                    username = excluded.username,
                    status = excluded.status,
                    verify_code = excluded.verify_code,
                    verify_expires_at = excluded.verify_expires_at,
                    bound_at = CASE WHEN excluded.status = 'active' THEN excluded.bound_at ELSE wechat_bindings.bound_at END,
                    updated_at = excluded.updated_at
                """,
                (
                    str(wxid),
                    site,
                    str(site_user_id),
                    str(email).strip(),
                    str(username or "").strip(),
                    status,
                    str(verify_code or ""),
                    expires,
                    bound_at,
                    now,
                ),
            )
        binding = self.get_binding(wxid, site, include_pending=True)
        assert binding is not None
        return binding

    def approve_binding_code(self, code: str) -> dict[str, Any]:
        clean = str(code or "").strip()
        if not clean:
            raise ValueError("请提供 6 位绑定确认码")
        now = int(time.time())
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT id, wxid, site, site_user_id, email, username, status,
                       verify_code, verify_expires_at, bound_at, updated_at
                FROM wechat_bindings
                WHERE verify_code = ? AND status = 'pending'
                """,
                (clean,),
            ).fetchone()
            if row is None:
                raise ValueError("未找到对应的待审核绑定码。")
            if int(row[8]) > 0 and now > int(row[8]):
                raise ValueError("该绑定确认码已过期，请让用户重新发起绑定。")
            conn.execute(
                """
                UPDATE wechat_bindings
                SET status = 'active', verify_code = '', verify_expires_at = 0, bound_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, int(row[0])),
            )
        approved = self.get_binding(str(row[1]), str(row[2]), include_pending=False)
        assert approved is not None
        return approved

    def remove_binding(self, wxid: str, site: str | None = None) -> int:
        with self._tx() as conn:
            if site:
                cur = conn.execute(
                    "DELETE FROM wechat_bindings WHERE wxid = ? AND site = ?",
                    (str(wxid), site),
                )
            else:
                cur = conn.execute("DELETE FROM wechat_bindings WHERE wxid = ?", (str(wxid),))
            return int(cur.rowcount or 0)

    # --- Budget, Checkin, Lottery, Growth ---

    def get_today_spent_usd(self, bj_date: str | None = None) -> float:
        day = bj_date or beijing_today_str()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM reward_ledger WHERE bj_date = ? AND status IN ('reserved', 'issued')",
            (day,),
        ).fetchone()
        return round(float(row[0] if row else 0.0), 6)

    def get_checkin_stats(self, wxid: str, site: str, *, bj_date: str | None = None) -> dict[str, Any]:
        today = bj_date or beijing_today_str()
        rows = self._conn.execute(
            "SELECT bj_date, streak_count, reward_usd FROM checkin_records WHERE wxid = ? AND site = ? ORDER BY bj_date DESC",
            (str(wxid), site),
        ).fetchall()
        total_days = len(rows)
        checked_today = bool(rows and str(rows[0][0]) == today)
        current_streak = 0
        if rows:
            latest_day = str(rows[0][0])
            yesterday = (beijing_now().date().fromisoformat(today)).toordinal() - 1
            latest_ord = beijing_now().date().fromisoformat(latest_day).toordinal()
            today_ord = beijing_now().date().fromisoformat(today).toordinal()
            if latest_ord in {today_ord, yesterday}:
                current_streak = int(rows[0][1])
        return {
            "checked_today": checked_today,
            "current_streak": current_streak,
            "total_days": total_days,
            "last_date": str(rows[0][0]) if rows else "",
        }

    def get_or_sync_lottery_state(
        self,
        wxid: str,
        site: str,
        *,
        total_recharged_usd: float | None = None,
        bj_date: str | None = None,
    ) -> dict[str, Any]:
        today = bj_date or beijing_today_str()
        settings = self.get_settings()
        daily_free = max(0, int(settings.get("lottery_daily_free_draws") or 0))
        unit = float(settings.get("lottery_recharge_unit_usd") or 10.0)
        now = int(time.time())

        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT bj_date_free_used, extra_draws, pity_counter, last_recharge_usd, total_draws
                FROM lottery_state WHERE wxid = ? AND site = ?
                """,
                (str(wxid), site),
            ).fetchone()
            if row is None:
                init_extra = 0
                init_recharged = 0.0
                if total_recharged_usd is not None and unit > 0 and total_recharged_usd > 0:
                    init_extra = int(total_recharged_usd // unit)
                    init_recharged = float(total_recharged_usd)
                conn.execute(
                    """
                    INSERT INTO lottery_state (
                        wxid, site, bj_date_free_used, extra_draws, pity_counter,
                        last_recharge_usd, total_draws, updated_at
                    )
                    VALUES (?, ?, '', ?, 0, ?, 0, ?)
                    """,
                    (str(wxid), site, init_extra, init_recharged, now),
                )
                free_used_date, extra_draws, pity, last_rech, total_draws = (
                    "",
                    init_extra,
                    0,
                    init_recharged,
                    0,
                )
            else:
                free_used_date = str(row[0])
                extra_draws = int(row[1])
                pity = int(row[2])
                last_rech = float(row[3])
                total_draws = int(row[4])
                if total_recharged_usd is not None and unit > 0 and total_recharged_usd > last_rech:
                    prev_milestones = int(last_rech // unit)
                    new_milestones = int(total_recharged_usd // unit)
                    delta = max(0, new_milestones - prev_milestones)
                    extra_draws += delta
                    last_rech = float(total_recharged_usd)
                    conn.execute(
                        """
                        UPDATE lottery_state
                        SET extra_draws = ?, last_recharge_usd = ?, updated_at = ?
                        WHERE wxid = ? AND site = ?
                        """,
                        (extra_draws, last_rech, now, str(wxid), site),
                    )

        free_remaining = 0 if free_used_date == today else daily_free
        return {
            "free_remaining": free_remaining,
            "extra_draws": extra_draws,
            "total_available": free_remaining + extra_draws,
            "pity_counter": pity,
            "total_draws": total_draws,
            "last_recharge_usd": last_rech,
        }

    def add_extra_draws(self, wxid: str, site: str, count: int) -> int:
        if count <= 0:
            return 0
        now = int(time.time())
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO lottery_state (wxid, site, bj_date_free_used, extra_draws, pity_counter, last_recharge_usd, total_draws, updated_at)
                VALUES (?, ?, '', ?, 0, 0.0, 0, ?)
                ON CONFLICT(wxid, site) DO UPDATE SET
                    extra_draws = lottery_state.extra_draws + excluded.extra_draws,
                    updated_at = excluded.updated_at
                """,
                (str(wxid), site, int(count), now),
            )
            row = conn.execute(
                "SELECT extra_draws FROM lottery_state WHERE wxid = ? AND site = ?",
                (str(wxid), site),
            ).fetchone()
            return int(row[0]) if row else 0

    def reserve_reward_batch(
        self,
        *,
        rewards: list[dict[str, Any]],
        bj_date: str | None = None,
        checkin_spec: dict[str, Any] | None = None,
        lottery_consume: dict[str, Any] | None = None,
        growth_claims: list[dict[str, Any]] | None = None,
    ) -> list[int]:
        """Atomically enforce Beijing-day hard USD budget + idempotency + state mutations."""
        day = bj_date or beijing_today_str()
        settings = self.get_settings()
        budget = float(settings.get("daily_hard_budget_usd") or 0.0)
        now = int(time.time())
        total_positive_usd = sum(max(0.0, float(item.get("amount_usd") or 0.0)) for item in rewards)

        with self._tx() as conn:
            for item in rewards:
                key = str(item["reward_key"]).strip()
                if conn.execute("SELECT 1 FROM reward_ledger WHERE reward_key = ?", (key,)).fetchone():
                    raise DuplicateRewardError(f"奖励已记录或正在处理中（{key}）")

            if total_positive_usd > 0:
                if budget <= 0:
                    raise BudgetExceededError("今日余额奖励硬预算为 0 USD，暂不发放余额奖励。")
                row = conn.execute(
                    "SELECT COALESCE(SUM(amount_usd), 0.0) FROM reward_ledger WHERE bj_date = ? AND status IN ('reserved', 'issued')",
                    (day,),
                ).fetchone()
                spent = float(row[0] if row else 0.0)
                if (spent + total_positive_usd) > (budget + 1e-9):
                    raise BudgetExceededError(
                        f"今日全站活动余额奖励预算已达上限（已用 {spent:.2f} / 上限 {budget:.2f} USD），整批操作已安全取消。"
                    )

            if checkin_spec is not None:
                c_wxid = str(checkin_spec["wxid"])
                c_site = str(checkin_spec["site"])
                if conn.execute(
                    "SELECT 1 FROM checkin_records WHERE wxid = ? AND site = ? AND bj_date = ?",
                    (c_wxid, c_site, day),
                ).fetchone():
                    raise DuplicateRewardError("今日已完成签到，请勿重复签到。")

            if lottery_consume is not None:
                l_wxid = str(lottery_consume["wxid"])
                l_site = str(lottery_consume["site"])
                count = int(lottery_consume["count"])
                use_free = int(lottery_consume["use_free"])
                use_extra = int(lottery_consume["use_extra"])
                new_pity = int(lottery_consume["new_pity"])
                row_l = conn.execute(
                    "SELECT bj_date_free_used, extra_draws FROM lottery_state WHERE wxid = ? AND site = ?",
                    (l_wxid, l_site),
                ).fetchone()
                if row_l is None:
                    raise ValueError("抽奖状态尚未初始化，请重试。")
                if use_free > 0 and str(row_l[0]) == day:
                    raise ValueError("今日免费抽奖次数已用完。")
                if int(row_l[1]) < use_extra:
                    raise ValueError("剩余额外抽奖次数不足，整批抽奖已取消，未扣除次数。")
                new_free_date = day if use_free > 0 else str(row_l[0])
                conn.execute(
                    """
                    UPDATE lottery_state
                    SET bj_date_free_used = ?,
                        extra_draws = extra_draws - ?,
                        pity_counter = ?,
                        total_draws = total_draws + ?,
                        updated_at = ?
                    WHERE wxid = ? AND site = ?
                    """,
                    (new_free_date, use_extra, new_pity, count, now, l_wxid, l_site),
                )

            ledger_ids: list[int] = []
            for item in rewards:
                amt = round(float(item.get("amount_usd") or 0.0), 6)
                init_status = "issued" if amt <= 0 else "reserved"
                cur = conn.execute(
                    """
                    INSERT INTO reward_ledger (
                        reward_key, wxid, site, site_user_id, bj_date, category,
                        title, amount_usd, delivery_mode, redemption_code, status, error_detail, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, '', ?)
                    """,
                    (
                        str(item["reward_key"]).strip(),
                        str(item["wxid"]),
                        str(item["site"]),
                        str(item["site_user_id"]),
                        day,
                        str(item["category"]),
                        str(item["title"]),
                        amt,
                        str(item.get("delivery_mode") or "balance"),
                        init_status,
                        now,
                    ),
                )
                ledger_ids.append(int(cur.lastrowid))

            if checkin_spec is not None:
                first_lid = ledger_ids[0] if ledger_ids else None
                conn.execute(
                    """
                    INSERT INTO checkin_records (wxid, site, bj_date, streak_count, reward_usd, ledger_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(checkin_spec["wxid"]),
                        str(checkin_spec["site"]),
                        day,
                        int(checkin_spec["streak_count"]),
                        float(checkin_spec["reward_usd"]),
                        first_lid,
                        now,
                    ),
                )

            if growth_claims:
                for idx, g_spec in enumerate(growth_claims):
                    lid = ledger_ids[idx] if idx < len(ledger_ids) else None
                    conn.execute(
                        """
                        INSERT INTO growth_claims (wxid, site, task_id, round_index, ledger_id, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(g_spec["wxid"]),
                            str(g_spec["site"]),
                            str(g_spec["task_id"]),
                            int(g_spec["round_index"]),
                            lid,
                            now,
                        ),
                    )
        return ledger_ids

    def mark_reward_issued(self, ledger_id: int, *, redemption_code: str = "") -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE reward_ledger SET status = 'issued', redemption_code = ?, error_detail = '' WHERE id = ?",
                (str(redemption_code or ""), int(ledger_id)),
            )

    def mark_reward_failed(self, ledger_id: int, *, error_detail: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE reward_ledger SET status = 'failed', error_detail = ? WHERE id = ?",
                (str(error_detail or "")[:300], int(ledger_id)),
            )

    def has_growth_claim(self, wxid: str, site: str, task_id: str, round_index: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM growth_claims WHERE wxid = ? AND site = ? AND task_id = ? AND round_index = ?",
            (str(wxid), site, str(task_id), int(round_index)),
        ).fetchone()
        return row is not None

    def get_user_rewards(self, wxid: str, *, page: int = 1, page_size: int = 5) -> dict[str, Any]:
        summary_rows = self._conn.execute(
            """
            SELECT category, COUNT(*), COALESCE(SUM(amount_usd), 0.0)
            FROM reward_ledger
            WHERE wxid = ? AND status = 'issued'
            GROUP BY category
            """,
            (str(wxid),),
        ).fetchall()
        by_category = {
            str(r[0]): {"count": int(r[1]), "usd": round(float(r[2]), 6)}
            for r in summary_rows
        }
        total_usd = sum(v["usd"] for v in by_category.values())
        total_row = self._conn.execute(
            "SELECT COUNT(*) FROM reward_ledger WHERE wxid = ? AND status IN ('issued', 'reserved')",
            (str(wxid),),
        ).fetchone()
        total = int(total_row[0]) if total_row else 0
        offset = max(0, (max(1, int(page)) - 1) * max(1, int(page_size)))
        items = self._conn.execute(
            """
            SELECT id, site, bj_date, category, title, amount_usd, delivery_mode, redemption_code, status, created_at
            FROM reward_ledger
            WHERE wxid = ? AND status IN ('issued', 'reserved')
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (str(wxid), max(1, int(page_size)), offset),
        ).fetchall()
        return {
            "total": total,
            "total_usd": round(total_usd, 6),
            "by_category": by_category,
            "items": [
                {
                    "id": int(r[0]),
                    "site": str(r[1]),
                    "bj_date": str(r[2]),
                    "category": str(r[3]),
                    "title": str(r[4]),
                    "amount_usd": float(r[5]),
                    "delivery_mode": str(r[6]),
                    "redemption_code": str(r[7]),
                    "status": str(r[8]),
                    "created_at": int(r[9]),
                }
                for r in items
            ],
        }

    def query_reward_report(self, *, start_date: str, end_date: str) -> dict[str, Any]:
        totals = self._conn.execute(
            """
            SELECT COUNT(*), COUNT(DISTINCT wxid), COALESCE(SUM(amount_usd), 0.0),
                   SUM(CASE WHEN delivery_mode = 'redemption' THEN 1 ELSE 0 END)
            FROM reward_ledger
            WHERE status = 'issued' AND bj_date >= ? AND bj_date <= ?
            """,
            (start_date, end_date),
        ).fetchone()
        by_cat = self._conn.execute(
            """
            SELECT category, COUNT(*), COALESCE(SUM(amount_usd), 0.0)
            FROM reward_ledger
            WHERE status = 'issued' AND bj_date >= ? AND bj_date <= ?
            GROUP BY category
            ORDER BY SUM(amount_usd) DESC
            """,
            (start_date, end_date),
        ).fetchall()
        top_users = self._conn.execute(
            """
            SELECT wxid, COUNT(*), COALESCE(SUM(amount_usd), 0.0)
            FROM reward_ledger
            WHERE status = 'issued' AND bj_date >= ? AND bj_date <= ?
            GROUP BY wxid
            ORDER BY SUM(amount_usd) DESC
            LIMIT 10
            """,
            (start_date, end_date),
        ).fetchall()
        return {
            "start_date": start_date,
            "end_date": end_date,
            "entry_count": int(totals[0] or 0) if totals else 0,
            "unique_users": int(totals[1] or 0) if totals else 0,
            "total_usd": round(float(totals[2] or 0.0), 6) if totals else 0.0,
            "redemption_count": int(totals[3] or 0) if totals else 0,
            "by_category": [
                {"category": str(r[0]), "count": int(r[1]), "usd": round(float(r[2]), 6)}
                for r in by_cat
            ],
            "top_users": [
                {"wxid": str(r[0]), "count": int(r[1]), "usd": round(float(r[2]), 6)}
                for r in top_users
            ],
        }

    # --- Confirmed Member Transfers ---

    def create_transfer_request(
        self,
        *,
        code: str,
        sender_wxid: str,
        site: str,
        from_user_id: str,
        from_email: str,
        to_user_id: str,
        to_email: str,
        amount_usd: float,
        fee_usd: float,
        net_usd: float,
        ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        now = int(time.time())
        expires = now + int(ttl_seconds)
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO transfer_requests (
                    code, sender_wxid, site, from_user_id, from_email,
                    to_user_id, to_email, amount_usd, fee_usd, net_usd,
                    status, expires_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    code,
                    sender_wxid,
                    site,
                    str(from_user_id),
                    from_email,
                    str(to_user_id),
                    to_email,
                    float(amount_usd),
                    float(fee_usd),
                    float(net_usd),
                    expires,
                    now,
                ),
            )
        return {
            "code": code,
            "sender_wxid": sender_wxid,
            "site": site,
            "from_user_id": str(from_user_id),
            "from_email": from_email,
            "to_user_id": str(to_user_id),
            "to_email": to_email,
            "amount_usd": float(amount_usd),
            "fee_usd": float(fee_usd),
            "net_usd": float(net_usd),
            "status": "pending",
            "expires_at": expires,
        }

    def get_sender_daily_transferred_usd(self, sender_wxid: str) -> float:
        now_bj = beijing_now()
        day_start = int(now_bj.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0.0) FROM transfer_requests WHERE sender_wxid = ? AND status = 'completed' AND created_at >= ?",
            (str(sender_wxid), day_start),
        ).fetchone()
        return float(row[0] if row else 0.0)

    def consume_transfer_request(self, code: str, *, sender_wxid: str) -> dict[str, Any]:
        now = int(time.time())
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT code, sender_wxid, site, from_user_id, from_email,
                       to_user_id, to_email, amount_usd, fee_usd, net_usd, status, expires_at
                FROM transfer_requests WHERE code = ?
                """,
                (str(code).strip(),),
            ).fetchone()
            if row is None:
                raise ValueError("转账确认码无效或不存在。")
            if str(row[1]) != str(sender_wxid):
                raise ValueError("无权确认他人的转账请求。")
            if str(row[10]) != "pending":
                raise ValueError(f"该转账请求当前状态为 {row[10]}，不可重复执行。")
            if now > int(row[11]):
                conn.execute("UPDATE transfer_requests SET status = 'expired' WHERE code = ?", (str(row[0]),))
                raise ValueError("转账确认码已过期（超过 120 秒），请重新发起。")
            conn.execute("UPDATE transfer_requests SET status = 'processing' WHERE code = ?", (str(row[0]),))
        return {
            "code": str(row[0]),
            "sender_wxid": str(row[1]),
            "site": str(row[2]),
            "from_user_id": str(row[3]),
            "from_email": str(row[4]),
            "to_user_id": str(row[5]),
            "to_email": str(row[6]),
            "amount_usd": float(row[7]),
            "fee_usd": float(row[8]),
            "net_usd": float(row[9]),
        }

    def finalize_transfer_request(self, code: str, *, status: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE transfer_requests SET status = ? WHERE code = ?", (status, str(code).strip()))

    def cancel_transfer_request(self, code: str, *, sender_wxid: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE transfer_requests SET status = 'cancelled' WHERE code = ? AND sender_wxid = ? AND status = 'pending'",
                (str(code).strip(), str(sender_wxid)),
            )
            return cur.rowcount > 0
