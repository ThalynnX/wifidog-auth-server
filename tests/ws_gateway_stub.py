"""隔离验收用 WebSocket 网关模拟器；仅由 WIFIDOG_TEST_MOCK_WS=1 显式启用。

模拟 apfree 的 get_client_info/auth/counters_response 回执，不修改应用数据库，
也不参与生产运行。用于无实体路由器环境验证门户与网关的完整指令链。
"""
from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from urllib.parse import urlparse

import websocket


class GatewayStub:
    def __init__(self, base_url: str, gw_id: str):
        self.base_url = base_url.rstrip("/")
        self.gw_id = gw_id
        self.ws = None
        self.thread = None
        self.stopping = threading.Event()
        self.clients = {}  # mac -> numeric id
        self.ids = {}      # numeric id -> mac

    def start(self):
        query = urllib.parse.urlencode({
            "gw_id": self.gw_id, "sys_uptime": 1, "sys_memfree": 1024,
            "sys_load": 0, "wifidog_uptime": 1,
        })
        with urllib.request.urlopen(self.base_url + "/wifidog/ping?" + query, timeout=5) as response:
            if b"Pong" not in response.read():
                raise RuntimeError("模拟网关注册失败")
        parsed = urlparse(self.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        url = f"{scheme}://{parsed.netloc}/ws/wifidogx?gw_id={self.gw_id}"
        self.ws = websocket.create_connection(url, timeout=1)
        self.thread = threading.Thread(target=self._run, name=f"gateway-stub-{self.gw_id}", daemon=True)
        self.thread.start()
        return self

    def _reply(self, req_id, operation, data=None):
        if not req_id:
            return
        self.ws.send(json.dumps({
            "req_id": req_id, "response": operation or "200",
            "data": data or {}, "msg": "ok",
        }))

    def _set_client(self, mac, present=True):
        mac = (mac or "").lower()
        if not mac:
            return
        if present:
            cid = self.clients.get(mac)
            if cid is None:
                cid = max(self.clients.values(), default=0) + 1
                self.clients[mac] = cid
                self.ids[cid] = mac
        else:
            cid = self.clients.pop(mac, None)
            self.ids.pop(cid, None)

    def _run(self):
        while not self.stopping.is_set():
            try:
                raw = self.ws.recv()
            except Exception:
                break
            try:
                msg = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(msg, dict):
                continue
            operation = msg.get("op") or ""
            req_id = msg.get("req_id")
            if operation == "get_client_info":
                mac = str(msg.get("mac") or "").lower()
                cid = self.clients.get(mac)
                self._reply(req_id, operation, {"id": cid} if cid is not None else {})
                continue
            if operation == "auth":
                self._set_client(str(msg.get("client_mac") or msg.get("mac") or ""), True)
                self._reply(req_id, operation, {"code": 0})
                continue
            result = (msg.get("data") or {}).get("result")
            if isinstance(result, list):
                for gateway in result:
                    for action in (gateway or {}).get("auth_op") or []:
                        cid = action.get("id")
                        mac = self.ids.get(cid)
                        if mac:
                            self._set_client(mac, bool(action.get("auth_code")))
                self._reply(req_id, "counters_response", {"code": 0})
                continue
            self._reply(req_id, operation, {"code": 0})

    def stop(self):
        self.stopping.set()
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        if self.thread is not None:
            self.thread.join(timeout=2)


def enabled(env) -> bool:
    return env.get("WIFIDOG_TEST_MOCK_WS", "").strip().lower() in {"1", "true", "yes"}
