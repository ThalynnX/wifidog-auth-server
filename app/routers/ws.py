"""apfree-wifidog 持久连接(WebSocket)接口：/ws/wifidogx。

apfree-wifidog 在 Persistent Connection Mode(WebSocket)下，会与认证服务器
保持一条长连接，周期性上报 connect/heartbeat/counters，服务器回执。

这个端点同时承担三件事：
1. 接收网关心跳/上报，维护设备在线状态；
2. 把连接注册到统一 WS 总线，使门户登录后的 allow/deny 指令能真正下发到网关；
3. 处理网关 counters 上报，写入真实流量/速率，并在响应里下发
   auth_code 与 qos（限速），让到期/流量耗尽/拉黑真正断网。

仅维护在线状态而不注册，是此前“登录成功但无法上网”的根因；
只改数据库不处理 counters，是“到期还能一直用、限速不生效”的根因。
"""
import asyncio
import json
import logging
import secrets
from datetime import datetime

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from ..database import SessionLocal
from ..models import Session as PortalSession
from .. import device_auth
from .. import services_auth as svc
from .. import redis_bus as ws_bus
from ..settings_store import get_run_mode
from .wifidog import (_ws_authorize, _ws_conn_ids, _ws_gw, _ws_pending,
                      _ws_register, _ws_unregister, session_binding_error)

logger = logging.getLogger("wifidog.ws")
router = APIRouter()

HEARTBEAT_INTERVAL = 30  # 秒：超过该时间未收到设备消息则主动探测


async def _safe_send(websocket: WebSocket, obj) -> bool:
    try:
        if isinstance(obj, str):
            await websocket.send_text(obj)
        else:
            await websocket.send_json(obj)
        return True
    except Exception:  # noqa: BLE001
        return False


def _payload(data: dict) -> dict:
    inner = data.get("data", data)
    return inner if isinstance(inner, dict) else data


def _gateways(data: dict) -> list[dict]:
    payload = _payload(data)
    gws = payload.get("gateway")
    if not isinstance(gws, list):
        gws = data.get("gateway")
    if not isinstance(gws, list):
        return []
    return [g for g in gws if isinstance(g, dict)]


def _msg_op(data: dict) -> str:
    payload = _payload(data)
    return str(payload.get("op") or payload.get("type")
               or data.get("op") or data.get("type") or "").lower()


def _client_gw_id(data: dict) -> str:
    gws = _gateways(data)
    for gw in gws:
        gid = str(gw.get("gw_id") or "").strip()
        if gid:
            return gid
    payload = _payload(data)
    return str(
        payload.get("gw_id") or payload.get("device_id")
        or data.get("gw_id") or data.get("device_id") or ""
    ).strip()


def _report_device_ids(db: Session, data: dict, gid: str) -> None:
    """记住网关自报的 device_id；kickoff 指令需要它，且与 gw_id 不是一回事。"""
    device_id = str(data.get("device_id") or _payload(data).get("device_id") or "").strip()
    if not (gid and device_id):
        return
    try:
        ws_bus._sync().set(f"wifidog:gw:device_id:{gid}", device_id, ex=86400)
    except Exception:  # noqa: BLE001
        pass


def _touch(db: Session, data: dict) -> str:
    payload = _payload(data)
    gid = _client_gw_id(data)
    if not gid:
        return ""
    gws = _gateways(data)
    if not gws:
        gws = [{"gw_id": gid}]
    for gw in gws:
        gw_id = str(gw.get("gw_id") or gid).strip()
        ip = str(gw.get("gw_address_v4") or gw.get("ip") or payload.get("ip")
                 or payload.get("gw_address") or payload.get("gw_ip") or "").strip()
        try:
            svc.touch_device(
                db, gw_id, ip,
                int(payload.get("sys_uptime", 0) or 0),
                int(payload.get("sys_memfree", 0) or 0),
                float(payload.get("sys_load", 0) or 0),
                int(payload.get("wifidog_uptime", 0) or 0),
                auto_register=(get_run_mode(db) == "test"),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("WS touch_device failed gid=%s: %s", gw_id, e)
            db.rollback()
    db.commit()
    _report_device_ids(db, data, gid)
    return gid


def _counter_action(cid, auth_code: int, sub=None) -> dict:
    op = {"id": int(cid), "auth_code": int(auth_code)}
    if sub is not None and auth_code == 1:
        down_bps = max(0, int(getattr(sub, "speed_limit_down", 0) or 0)) * 1000
        up_bps = max(0, int(getattr(sub, "speed_limit_up", 0) or 0)) * 1000
        if down_bps or up_bps:
            op.update({
                "qos_present": True,
                "downrate_bps": down_bps,
                "uprate_bps": up_bps,
            })
    return op


def _process_counter_client(db: Session, gid: str, c: dict, now: datetime):
    """处理一个终端；返回 (客户端 id, 是否放行, 有效套餐)。

    白名单与 HTTP counters_v2 一样可从 MAC/IP 恢复固定会话；账号票据则必须与
    签发时的 MAC/网关一致，不能借合法 token 给另一台终端放行。
    """
    cid = c.get("id")
    mac = device_auth.normalize_mac(str(c.get("mac") or ""))
    ip = str(c.get("ip") or "").strip()
    token = str(c.get("token") or "").strip()
    blacklisted = bool(mac and svc.is_mac_blacklisted(db, mac))

    if not token and not blacklisted:
        if ip and svc.is_ip_whitelisted(db, ip):
            token = svc.ip_whitelist_token(ip)
        elif mac and svc.is_mac_whitelisted(db, mac):
            token = f"wl-{mac.replace(':', '')}"

    sess = None
    if token:
        sess = db.query(PortalSession).filter(
            PortalSession.token == token).order_by(PortalSession.id.desc()).first()

    allowed = False
    sub = None
    reason = ""
    if blacklisted:
        reason = "mac_blacklisted"
    elif not svc.gateway_active(db, gid):
        reason = "gateway_disabled"
    elif sess is None and token.startswith("wlip-") and ip:
        if secrets.compare_digest(token, svc.ip_whitelist_token(ip)) and svc.is_ip_whitelisted(db, ip):
            sess = svc.create_session_by_token(db, token, user_id=0, gw_id=gid, mac=mac, ip=ip)
        else:
            reason = "ip_whitelist_token_mismatch"
    elif sess is None and token.startswith("wl-") and mac and svc.is_mac_whitelisted(db, mac):
        sess = svc.create_whitelist_session(db, gid, mac, ip)
    elif sess is None:
        reason = "no_session"

    if sess is not None and not reason:
        if getattr(sess, "revoked", False):
            reason = "revoked"
        elif svc.token_expired(sess):
            reason = "token_expired"
        else:
            binding_error = session_binding_error(sess, mac, gid)
            if binding_error:
                reason = binding_error
            elif sess.user_id:
                user = db.query(svc.User).filter(svc.User.id == sess.user_id).first()
                if user is None:
                    reason = "user_not_found"
                else:
                    ok, why, sub = svc.check_access(
                        db, user, exclude_session_id=sess.id,
                        exclude_mac=sess.mac or mac)
                    if not ok:
                        reason = why or "no_active_subscription"
            elif not svc.whitelist_session_valid(db, sess, mac or sess.mac or "",
                                                 ip or sess.ip or ""):
                reason = "whitelist_removed"
            if not reason:
                allowed = True

    if allowed:
        try:
            incoming = int(c.get("incoming_bytes") or 0)
            outgoing = int(c.get("outgoing_bytes") or 0)
        except (TypeError, ValueError):
            incoming = outgoing = 0
        svc.update_traffic(db, sess, incoming, outgoing, sub)
        if sub is not None and sub.status == 3:
            allowed = False
            reason = "traffic_exhausted"
        else:
            sess.status = 1
            sess.stop_at = None
            sess.last_update_at = now
            sess.gw_id = gid or sess.gw_id
            sess.ip = ip or sess.ip
            user = db.query(svc.User).filter(svc.User.id == sess.user_id).first() if sess.user_id else None
            svc.mark_authenticated(
                db, sess, "login", user_id=sess.user_id,
                phone=(user.phone if user else ""), gw_id=gid,
                mac=mac or sess.mac or "", ip=ip or sess.ip or "", reason="counters",
            )
            db.commit()

    if not allowed and sess is not None:
        was_online = sess.status == 1
        sess.status = 0
        sess.stop_at = sess.stop_at or now
        db.commit()
        if was_online:
            svc.write_log(db, "auth", "fail", user_id=sess.user_id,
                          phone="", gw_id=gid, mac=mac or sess.mac or "",
                          ip=ip or sess.ip or "", reason=reason or "denied")
    return cid, allowed, sub


def _process_counters(db: Session, data: dict) -> tuple[dict, dict]:
    """处理网关 counters；单条异常只拒绝该终端，不能拖垮整批响应。"""
    now = datetime.now()
    gws = _gateways(data)
    device_id = str(data.get("device_id") or _payload(data).get("device_id") or "")
    stats = {"clients": 0, "allowed": 0, "denied": 0, "qos": 0, "gateways": len(gws)}
    result = []
    for gw in gws:
        gid = str(gw.get("gw_id") or device_id or "").strip()
        clients = gw.get("clients")
        if not isinstance(clients, list):
            clients = []
        ops = []
        for c in clients:
            if not isinstance(c, dict):
                continue
            stats["clients"] += 1
            cid = c.get("id")
            try:
                cid, allowed, sub = _process_counter_client(db, gid, c, now)
            except Exception as e:  # noqa: BLE001
                db.rollback()
                logger.warning("WS counters 单客户端处理失败 gw=%s id=%r: %s", gid, cid, e)
                allowed, sub = False, None
            stats["allowed" if allowed else "denied"] += 1
            if cid is not None:
                try:
                    ops.append(_counter_action(cid, 1 if allowed else 0, sub if allowed else None))
                except (TypeError, ValueError):
                    # 保留网关原始 id 便于定位非法报文，但绝不授予 auth_code=1。
                    ops.append({"id": cid, "auth_code": 0})
            if allowed and sub is not None and (
                    int(sub.speed_limit_down or 0) or int(sub.speed_limit_up or 0)):
                stats["qos"] += 1
        result.append({"gw_id": gid, "auth_op": ops})
        db.commit()

    response = {
        "req_id": str(data.get("req_id") or ("srv-" + str(int(now.timestamp() * 1000)))),
        "response": "counters_response",
        "data": {"type": "counters_response", "result": result},
    }
    return response, stats


@router.websocket("/ws/wifidogx")
async def wifidogx_ws(websocket: WebSocket):
    """apfree 的 ws_server->path 通常只写 /ws/wifidogx，不带 gw_id 查询参数。

    为兼容这种真实部署，握手后先读首帧取 gw_id，再做网关鉴权；鉴权通过前
    不注册连接、不接收广播、不下发任何指令。
    """
    gw_id = (websocket.query_params.get("gw_id")
             or websocket.query_params.get("device_id") or "").strip()
    db: Session | None = None
    first_raw: str | None = None
    if gw_id:
        ok, why = await _ws_authorize(websocket, gw_id)
        if not ok:
            await websocket.close(code=1008, reason=why)
            return
        await websocket.accept()
    else:
        await websocket.accept()
        try:
            first_raw = await asyncio.wait_for(websocket.receive_text(), timeout=8)
        except asyncio.TimeoutError:
            await websocket.close(code=1008, reason="未上报网关身份")
            return
        if not first_raw.strip():
            await websocket.close(code=1008, reason="未上报网关身份")
            return
        try:
            first_data = json.loads(first_raw)
        except (json.JSONDecodeError, ValueError):
            await websocket.close(code=1008, reason="首帧不是 JSON")
            return
        if not isinstance(first_data, dict):
            await websocket.close(code=1008, reason="首帧格式错误")
            return
        gw_id = _client_gw_id(first_data)
        dev_id = str(first_data.get("device_id")
                     or _payload(first_data).get("device_id") or "").strip()
        ok, why = await _ws_authorize(websocket, gw_id, dev_id, enforce_device_id=True)
        if not ok:
            await websocket.close(code=1008, reason=why)
            return
        logger.info("WS 首帧鉴权通过 gw_id=%s", gw_id)
    db = SessionLocal()
    await _ws_register(websocket, gw_id)
    cid = _ws_conn_ids.get(websocket, "")
    logger.info("WS 连接建立 gw_id=%s conn=%s", gw_id or "-", cid)
    try:
        while True:
            if first_raw is not None:
                raw, first_raw = first_raw, None
            else:
                try:
                    raw = await asyncio.wait_for(
                        websocket.receive_text(), timeout=HEARTBEAT_INTERVAL
                    )
                except asyncio.TimeoutError:
                    if not await _safe_send(websocket, "Pong"):
                        break
                    await ws_bus.heartbeat_conn(cid)
                    continue

            await ws_bus.heartbeat_conn(cid)

            data = None
            if raw.strip():
                try:
                    data = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    data = None

            if not isinstance(data, dict):
                await _safe_send(websocket, "Pong")
                continue

            op = _msg_op(data)

            # 网关 resources/counters 上报：顶层 op=counters，带 gateway[].clients[]。
            # 必须回 counters_response（data.result[].auth_op[]），不能只回普通 ack；
            # 网关收到 auth_code=0 才会删除客户端，收到 qos 才会应用 eBPF 限速。
            if op in ("counters", "counters_request"):
                try:
                    resp, stats = _process_counters(db, data)
                except Exception as e:  # noqa: BLE001
                    db.rollback()
                    logger.warning("WS counters 处理失败: %s", e)
                    resp, stats = {"req_id": str(data.get("req_id") or "srv-err"),
                                   "response": "counters_response",
                                   "data": {"type": "counters_response", "result": []}}, {}
                await _safe_send(websocket, resp)
                logger.info("WS counters device=%s gateways=%s clients=%s allowed=%s denied=%s qos=%s",
                            data.get("device_id") or "-", stats.get("gateways", 0),
                            stats.get("clients", 0), stats.get("allowed", 0),
                            stats.get("denied", 0), stats.get("qos", 0))
                continue

            gid = _touch(db, data)
            if gid:
                if gid != gw_id:
                    gw_id = gid
                    _ws_gw[websocket] = gw_id
                    await ws_bus.register_conn(cid, gw_id)

            rid = data.get("req_id")
            if rid is not None:
                fut = _ws_pending.get(rid)
                if fut is not None and not fut.done():
                    fut.set_result(data)
                if "response" not in data:
                    # 网关请求/心跳：带 req_id 回执，命令总线按 req_id 关联。
                    await _safe_send(websocket, {
                        "req_id": rid, "response": "200", "msg": "ok",
                    })
                else:
                    # 网关对服务端指令的回执：广播给其他 worker。
                    await ws_bus.publish_ack(data)
                continue

            # 无 req_id 的旧协议心跳：保持原有 Pong/OK 兼容。
            if op in ("auth", "heartbeat", "ping", "pong"):
                await _safe_send(websocket, {"type": op, "code": 0, "text": "Pong"})
            else:
                await _safe_send(websocket, {"type": op or "ack", "code": 0, "text": "OK"})
    except WebSocketDisconnect:
        logger.info("WS 断开 gw_id=%s", gw_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("WS 异常 gw_id=%s: %s", gw_id, e)
    finally:
        await _ws_unregister(websocket)
        try:
            if db is not None:
                db.close()
        except Exception:  # noqa: BLE001
            pass
