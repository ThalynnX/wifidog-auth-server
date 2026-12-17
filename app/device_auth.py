"""设备(MAC)绑定：记住已认证设备；换设备需重新认证；会员可自助更换。"""

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta

from app.config import SECRET_KEY
from app.security import make_signed_token, parse_signed_token

CHANGE_TOKEN_TTL = 900        # 换绑令牌有效期 15 分钟
CHANGE_WINDOW_DAYS = 30       # 换绑额度周期
DEFAULT_DEVICE_CHANGE_LIMIT = 3
MAX_DEVICE_CHANGE_LIMIT = 100
# 兼容旧常量名；实际额度以用户 device_change_limit 为准
MAX_CHANGES_PER_30D = DEFAULT_DEVICE_CHANGE_LIMIT

DEVICE_COOKIE = "wd_device"
DEVICE_COOKIE_TTL = 180 * 86400  # 半年内同一浏览器可自动识别


_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def normalize_mac(mac: str) -> str:
    """统一为冒号分隔的小写 MAC；非法输入一律视为未提供，不能进入绑定/放行。"""
    value = (mac or "").strip().lower().replace("-", ":")
    return value if _MAC_RE.fullmatch(value) else ""


def mask_mac(mac: str) -> str:
    m = normalize_mac(mac)
    if len(m) < 8:
        return m
    return f"{m[:5]}**:**{m[-5:]}"


def get_bound_mac(user) -> str:
    return normalize_mac(getattr(user, "mac", "") or "")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _sign(payload_b64: str) -> str:
    key = (SECRET_KEY or "").encode()
    return hmac.new(key, payload_b64.encode(), hashlib.sha256).hexdigest()


def issue_change_token(user_id: int, phone: str, mac: str) -> str:
    payload = {
        "u": int(user_id),
        "p": phone or "",
        "m": normalize_mac(mac),
        "t": int(time.time()),
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_sign(body)}"


def verify_change_token(token: str):
    """校验换绑令牌，返回 (user_id, phone, mac)；失败返回 None。"""
    try:
        body, sig = (token or "").split(".", 1)
        if not hmac.compare_digest(sig, _sign(body)):
            return None
        data = json.loads(_unb64(body))
        if int(time.time()) - int(data.get("t", 0)) > CHANGE_TOKEN_TTL:
            return None
        return int(data["u"]), data.get("p", ""), normalize_mac(data.get("m", ""))
    except Exception:
        return None


def _change_limit(user) -> int:
    raw = getattr(user, "device_change_limit", DEFAULT_DEVICE_CHANGE_LIMIT)
    if raw is None:
        raw = DEFAULT_DEVICE_CHANGE_LIMIT
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        limit = DEFAULT_DEVICE_CHANGE_LIMIT
    return max(0, min(MAX_DEVICE_CHANGE_LIMIT, limit))


def _window_start(user, used: int):
    """返回当前额度周期起点；旧数据用最后一次换绑时间兜底。"""
    start = getattr(user, "device_change_window_start", None)
    if start is None and used > 0:
        start = getattr(user, "mac_updated_at", None)
    return start


def quota_state(user, now: datetime | None = None) -> dict:
    """返回用户当前换绑额度状态；不写数据库，供展示和校验共用。"""
    now = now or datetime.now()
    limit = _change_limit(user)
    try:
        used = max(0, int(getattr(user, "mac_change_count", 0) or 0))
    except (TypeError, ValueError):
        used = 0
    start = _window_start(user, used)
    expired = bool(start and (now - start) >= timedelta(days=CHANGE_WINDOW_DAYS))
    effective_used = 0 if expired else used
    effective_start = now if expired else start
    remaining = max(0, limit - effective_used)
    return {
        "limit": limit,
        "used": effective_used,
        "remaining": remaining,
        "window_start": effective_start,
        "window_end": (
            effective_start + timedelta(days=CHANGE_WINDOW_DAYS)
            if effective_start else None
        ),
        "expired": expired,
    }


def _reset_window_if_needed(user, now: datetime) -> None:
    """在真正换绑前推进周期，避免跨 30 天仍按旧计数拦截。"""
    used = max(0, int(getattr(user, "mac_change_count", 0) or 0))
    start = _window_start(user, used)
    if start is None:
        user.device_change_window_start = now
        return
    if (now - start) >= timedelta(days=CHANGE_WINDOW_DAYS):
        user.device_change_window_start = now
        user.mac_change_count = 0


def bind(db, user, mac: str) -> None:
    now = datetime.now()
    user.mac = normalize_mac(mac)
    user.mac_updated_at = now
    if getattr(user, "device_change_window_start", None) is None:
        user.device_change_window_start = now
    db.commit()


def issue_device_cookie(user_id: int, mac: str) -> str:
    """签发绑定到 用户+MAC 的长期设备票据（HttpOnly Cookie 使用）。"""
    return make_signed_token(
        "dev", f"{int(user_id)}:{normalize_mac(mac)}", DEVICE_COOKIE_TTL
    )


def verify_device_cookie(token: str):
    """校验设备票据，返回 (user_id, mac)；失败返回 None。"""
    subject = parse_signed_token(token or "", "dev")
    if not subject or ":" not in subject:
        return None
    uid, mac = subject.split(":", 1)
    try:
        uid_i = int(uid)
    except (TypeError, ValueError):
        return None
    m = normalize_mac(mac)
    if not m:
        return None
    return uid_i, m


def check_device(db, user, mac: str):
    """登录时的设备校验，按订阅的“同时在线设备数”放行多台设备。

    结果码：
      no_mac          本次请求没带 MAC（无法绑定）
      first_bind      首次认证，已记住主设备
      ok              与已绑定主设备一致
      multi_device    套餐允许，新增一台在线设备
      reauth_rebind   单设备套餐在旧设备离线后换机，更新主设备
      device_limit    超过套餐允许的同时在线设备数
    """
    from app.services_auth import get_active_subscription, online_device_count

    m = normalize_mac(mac)
    if not m:
        return True, "no_mac", ""
    bound = get_bound_mac(user)
    if not bound:
        bind(db, user, m)
        return True, "first_bind", ""
    if bound == m:
        return True, "ok", ""

    sub = get_active_subscription(db, user.id)
    if not sub:
        bind(db, user, m)
        return True, "reauth_rebind", ""

    limit = max(0, int(getattr(sub, "device_limit", 0) or 0))
    if limit <= 0:
        # 0 表示不限设备；主设备保持不变，新增设备按会话记录。
        return True, "multi_device", ""

    used = online_device_count(db, user.id, exclude_mac=m)
    if used >= limit:
        return (
            False,
            "device_limit",
            f"该套餐最多同时在线 {limit} 台设备，当前已有 {used} 台在线。"
            "请先断开其他设备，或购买更高设备数的套餐。",
        )

    if limit == 1 and used == 0:
        # 单设备套餐：旧设备已离线，允许把主设备更新为当前设备。
        bind(db, user, m)
        return True, "reauth_rebind", ""
    return True, "multi_device", ""


def rebind(db, user, mac: str):
    """会员自助更换绑定设备，返回 (是否成功, 提示语)。"""
    from app.services_auth import get_active_subscription

    sub = get_active_subscription(db, user.id)
    if not sub:
        return False, "没有可用套餐，请先购买后再更换设备"

    m = normalize_mac(mac)
    if not m:
        return False, "未获取到当前设备的 MAC，请断开后重新连接 WiFi 再试"

    if get_bound_mac(user) == m:
        return True, "当前设备已经是您的绑定设备"

    now = datetime.now()
    _reset_window_if_needed(user, now)
    state = quota_state(user, now)
    if state["remaining"] <= 0:
        return (
            False,
            f"本周期已更换 {state['used']} 次，上限 {state['limit']} 次，"
            "次数已用完，请联系客服处理",
        )

    user.mac_change_count = state["used"] + 1
    bind(db, user, m)
    return True, "已更换绑定设备，现在可以直接上网了"
