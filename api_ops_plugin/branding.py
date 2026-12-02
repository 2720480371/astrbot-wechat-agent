from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo


SITE_FUHUAYUN = "fuhuayun"
SITE_HAINA = "haina"

SITE_DISPLAY: dict[str, str] = {
    SITE_FUHUAYUN: "站点A",
    SITE_HAINA: "站点B",
    "sub2api": "站点A",
    "sub2": "站点A",
    "newapi": "站点B",
    "new-api": "站点B",
}

try:
    BEIJING_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - fallback when tzdata is absent
    BEIJING_TZ = timezone(timedelta(hours=8))

_SITE_ALIASES: dict[str, str] = {
    "站点A": SITE_FUHUAYUN,
    "站点a": SITE_FUHUAYUN,
    "sub2": SITE_FUHUAYUN,
    "sub2api": SITE_FUHUAYUN,
    "fuhuayun": SITE_FUHUAYUN,
    "fh": SITE_FUHUAYUN,
    "站点B": SITE_HAINA,
    "站点b": SITE_HAINA,
    "newapi": SITE_HAINA,
    "new-api": SITE_HAINA,
    "haina": SITE_HAINA,
    "hn": SITE_HAINA,
    "全部": "all",
    "双站": "all",
    "all": "all",
}


def site_label(site: str) -> str:
    cleaned = str(site or "").strip().lower()
    return SITE_DISPLAY.get(cleaned, str(site or "").strip() or "未知站点")


def resolve_site_alias(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip().lower()
    return _SITE_ALIASES.get(cleaned)


def beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ)


def beijing_today_str(now: datetime | None = None) -> str:
    dt = (now or beijing_now()).astimezone(BEIJING_TZ)
    return dt.strftime("%Y-%m-%d")


def beijing_timestamp_str(now: datetime | None = None) -> str:
    dt = (now or beijing_now()).astimezone(BEIJING_TZ)
    return dt.strftime("%Y-%m-%d %H:%M:%S（北京时间）")


def beijing_day_bounds_ts(now: datetime | None = None) -> tuple[int, int]:
    dt = (now or beijing_now()).astimezone(BEIJING_TZ)
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def format_usd(amount: float | int | None, *, min_decimals: int = 2, max_decimals: int = 4) -> str:
    try:
        val = float(amount or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    if abs(val) < 1e-12:
        val = 0.0
    text = f"{val:.{max_decimals}f}"
    if "." in text:
        whole, frac = text.split(".", 1)
        frac = frac.rstrip("0")
        if len(frac) < min_decimals:
            frac = frac.ljust(min_decimals, "0")
        text = f"{whole}.{frac}" if frac else whole
    return f"{text} USD"


def format_usd_precise(amount: float | int | None) -> str:
    """Format USD cleanly without rounding tiny discounted per-1M rates (e.g. 0.0002) to 0.00."""
    try:
        val = float(amount or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    if val <= 0:
        return "0.00 USD"
    if val >= 0.01:
        return format_usd(val, min_decimals=2, max_decimals=4)
    if val >= 0.0001:
        return format_usd(val, min_decimals=4, max_decimals=5)
    return format_usd(val, min_decimals=6, max_decimals=6)


def format_duration_ms(ms: float | int | None) -> str:
    try:
        val = float(ms or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    if val <= 0:
        return "-"
    if val < 1000.0:
        return f"{int(round(val))} ms"
    return f"{val / 1000.0:.2f}s"


def format_tokens(count: int | float | None) -> str:
    try:
        val = float(count or 0)
    except (TypeError, ValueError):
        val = 0.0
    if val >= 1_000_000_000:
        return f"{val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}K"
    return str(int(round(val)))


def mask_email(identity: str | None) -> str:
    raw = str(identity or "").strip()
    if not raw:
        return "未知用户"
    if "@" not in raw:
        if len(raw) <= 2:
            return raw[0] + "***"
        if len(raw) <= 5:
            return raw[0] + "***" + raw[-1]
        return raw[:2] + "***" + raw[-2:]
    local, domain = raw.split("@", 1)
    if len(local) <= 2:
        masked_local = (local[0] if local else "*") + "***"
    elif len(local) <= 5:
        masked_local = local[:1] + "***" + local[-1:]
    else:
        masked_local = local[:3] + "****" + local[-2:]
    return f"{masked_local}@{domain}"


def mask_code(code: str | None) -> str:
    raw = str(code or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return raw[:2] + "****"
    return raw[:4] + "****" + raw[-4:]


def sanitize_wechat_text(text: str | None) -> str:
    """Strip common Markdown syntax so WeChat renders clean plain text."""
    raw = str(text or "")
    if not raw:
        return ""
    lines: list[str] = []
    for line in raw.splitlines():
        cleaned = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        cleaned = re.sub(r"^\s*[-*]\s+", "", cleaned)
        cleaned = cleaned.replace("**", "").replace("__", "").replace("```", "").replace("`", "")
        lines.append(cleaned)
    return "\n".join(lines).strip()


def normalize_email(raw: str | None) -> str:
    return str(raw or "").strip().lower()


def is_valid_email(raw: str | None) -> bool:
    val = normalize_email(raw)
    if not val or len(val) > 254 or "@" not in val:
        return False
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", val))


def is_peak_window_now(
    *,
    peak_enabled: bool,
    peak_start: str | None,
    peak_end: str | None,
    now: datetime | None = None,
) -> bool:
    if not peak_enabled or not peak_start or not peak_end:
        return False
    m_start = re.fullmatch(r"(\d{1,2}):(\d{2})", str(peak_start).strip())
    m_end = re.fullmatch(r"(\d{1,2}):(\d{2})", str(peak_end).strip())
    if not m_start or not m_end:
        return False
    dt = (now or beijing_now()).astimezone(BEIJING_TZ)
    cur_min = dt.hour * 60 + dt.minute
    start_min = int(m_start.group(1)) * 60 + int(m_start.group(2))
    end_min = int(m_end.group(1)) * 60 + int(m_end.group(2))
    if start_min <= end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
