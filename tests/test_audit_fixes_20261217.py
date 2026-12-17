"""2026-12-17 颗粒级审计修复回归测试（隔离临时数据库，不连生产）。

运行：
  python -m unittest tests.test_audit_fixes_20261217 -v
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="wifidog-audit-fixes-")
os.environ.update({
    "WIFIDOG_DB_URL": f"sqlite:///{TMP}/app.db",
    "WIFIDOG_DB_ECHO": "0",
    "WIFIDOG_SECRET": "test-secret-" + TMP,
    "WIFIDOG_LICENSE_FILE": f"{TMP}/license.json",
    "WIFIDOG_LICENSE_PUBLIC_KEY_FILE": f"{TMP}/public.pem",
    "WIFIDOG_DEPLOYMENT_FILE": f"{TMP}/.deployment_id",
    "WIFIDOG_LICENSE_DOMAIN": "test.example.com",
    "WIFIDOG_MACHINE_CODE": "mc_test",
    "WIFIDOG_MACHINE_SEED_FILE": f"{TMP}/.machine_seed",
    "WIFIDOG_REDIS_URL": "redis://127.0.0.1:6399/0",
})

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    Device, IpWhitelist, KickTask, MacBlacklist, MacWhitelist, Order, Plan,
    Session as Sess, SmsCode, Subscription, User,
)
from app import device_auth, security, services_auth as svc, sms  # noqa: E402
from app.routers import ws as ws_router  # noqa: E402

GW = "gw-audit"


class AuditFixesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app)
        cls.client.__enter__()
        r = cls.client.post("/admin/api/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200 and r.json().get("ok"), r.text

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)

    def setUp(self) -> None:
        db = SessionLocal()
        try:
            for model in (KickTask, MacBlacklist, MacWhitelist, IpWhitelist, Sess,
                          Subscription, Order, SmsCode, User, Device):
                db.query(model).delete()
            db.query(Plan).delete()
            db.commit()
            db.add(Device(gw_id=GW, name="审计网关", status=1))
            self.plan = Plan(name="审计月卡", type="period", price=100, valid_days=30,
                             traffic_mb=0, device_limit=3, status=1)
            db.add(self.plan)
            db.commit()
            self.plan_id = self.plan.id
        finally:
            db.close()

    def _make_user(self, db, phone="13900002222", **kw):
        fields = {"phone": phone, "nickname": "审计用户", "status": 1}
        fields.update(kw)
        u = User(**fields)
        db.add(u)
        db.commit()
        db.refresh(u)
        return u

    def _grant_sub(self, db, uid, **kw):
        sub = Subscription(user_id=uid, plan_id=self.plan_id, plan_name="审计月卡",
                           start_at=datetime.now(), expire_at=datetime.now() + timedelta(days=30),
                           traffic_total_mb=0, traffic_used_mb=0, device_limit=3, status=1, **kw)
        db.add(sub)
        db.commit()
        return sub

    def _sess(self, db, token, uid, mac="aa:bb:cc:dd:ee:01", gw_id=GW, **kw):
        fields = {"token": token, "user_id": uid, "gw_id": gw_id, "mac": mac,
                  "ip": "192.168.6.55", "status": 1, "start_at": datetime.now(),
                  "last_update_at": datetime.now()}
        fields.update(kw)
        s = Sess(**fields)
        db.add(s)
        db.commit()
        return s

    def _auth(self, **params):
        q = {"gw_id": GW}
        q.update(params)
        return self.client.get("/wifidog/auth", params=q).text.strip()

    # 1. wlip 固定 token 不再被 24h 有效期踢掉；伪造 token / 非白名单 IP 被拒
    def test_wlip_token_ttl_and_forged_ip_rejected(self):
        db = SessionLocal()
        try:
            db.add(IpWhitelist(cidr="192.168.6.0/24", note="有线", status=1))
            db.commit()
            fake = Sess(token="wlip-192-168-6-55", user_id=0, gw_id=GW, mac="aa:bb:cc:dd:ee:02",
                        ip="192.168.6.55", status=1,
                        start_at=datetime.now() - timedelta(days=3),
                        last_update_at=datetime.now())
            self.assertFalse(svc.token_expired(fake), "wlip 固定 token 不应按 24h 过期")
        finally:
            db.close()

        mac = "aa:bb:cc:dd:ee:02"
        # 伪造 wlip token（请求 ip 不在白名单）
        self.assertEqual(self._auth(stage="login", token="wlip-192-168-6-100",
                                    mac=mac, ip="203.0.113.9"), "Auth: 0")
        # 请求 ip 命中白名单，但 token 与之不匹配
        self.assertEqual(self._auth(stage="login", token="wlip-192-168-6-100",
                                    mac=mac, ip="192.168.6.55"), "Auth: 0")
        # 两者一致才放行
        self.assertEqual(self._auth(stage="login", token="wlip-192-168-6-55",
                                    mac=mac, ip="192.168.6.55"), "Auth: 1")
        # 已有白名单会话后，从非白名单 IP 带同一 token 上报 counters 也必须拒绝
        self.assertEqual(self._auth(stage="counters", token="wlip-192-168-6-55",
                                    mac=mac, ip="203.0.113.9"), "Auth: 0")
        self.assertEqual(self._auth(stage="counters", token="wlip-192-168-6-55",
                                    mac=mac, ip="192.168.6.55"), "Auth: 1")

    # 2. 用户被删除后，残留会话在 HTTP counters / WS counters / 到期巡检都被拒绝
    def test_deleted_user_session_denied_everywhere(self):
        db = SessionLocal()
        try:
            u = self._make_user(db)
            uid = u.id
            self._grant_sub(db, uid)
            self._sess(db, "tok-orphan", uid, mac="aa:bb:cc:dd:ee:03")
            db.query(User).filter(User.id == uid).delete()
            db.commit()
        finally:
            db.close()

        self.assertEqual(self._auth(stage="counters", token="tok-orphan",
                                    mac="aa:bb:cc:dd:ee:03", ip="192.168.6.55",
                                    incoming=100, outgoing=200), "Auth: 0")
        db = SessionLocal()
        try:
            s = db.query(Sess).filter(Sess.token == "tok-orphan").first()
            self.assertEqual(s.status, 0)
            # WS counters 路径
            s.status = 1
            db.commit()
            payload = {"op": "counters", "device_id": GW, "gateway": [{
                "gw_id": GW, "clients": [{"id": 7, "mac": "aa:bb:cc:dd:ee:03",
                                          "ip": "192.168.6.55", "token": "tok-orphan",
                                          "incoming_bytes": 10, "outgoing_bytes": 20}],
            }]}
            resp, stats = ws_router._process_counters(db, payload)
            self.assertEqual(resp["data"]["result"][0]["auth_op"][0]["auth_code"], 0)
            # 到期巡检兜底
            s = db.query(Sess).filter(Sess.token == "tok-orphan").first()
            s.status = 1
            db.commit()
            r = svc.expire_subscriptions(db)
            self.assertTrue(any(t["mac"] == "aa:bb:cc:dd:ee:03" for t in r["targets"]), r)
            db.refresh(s)
            self.assertEqual(s.status, 0)
        finally:
            db.close()

    # 3. 白名单被删除后，固定 token 会话（HTTP / WS）立即失效
    def test_whitelist_removed_denies_fixed_session(self):
        mac = "aa:bb:cc:dd:ee:04"
        db = SessionLocal()
        try:
            w = MacWhitelist(mac=mac, note="", status=1)
            db.add(w)
            db.commit()
            svc.create_whitelist_session(db, GW, mac, "192.168.6.60")
            db.delete(w)
            db.commit()
        finally:
            db.close()
        token = "wl-" + mac.replace(":", "")
        self.assertEqual(self._auth(stage="counters", token=token, mac=mac,
                                    ip="192.168.6.60"), "Auth: 0")
        db = SessionLocal()
        try:
            s = db.query(Sess).filter(Sess.token == token).first()
            s.status = 1
            s.revoked = False
            db.commit()
            payload = {"op": "counters", "device_id": GW, "gateway": [{
                "gw_id": GW, "clients": [{"id": 8, "mac": mac, "ip": "192.168.6.60",
                                          "token": token, "incoming_bytes": 1, "outgoing_bytes": 1}],
            }]}
            resp, _ = ws_router._process_counters(db, payload)
            self.assertEqual(resp["data"]["result"][0]["auth_op"][0]["auth_code"], 0)
        finally:
            db.close()

    # 4. 白名单设备被踢后不能靠 counters 自动复活，但重新 login 可恢复
    def test_whitelist_kick_requires_relogin(self):
        mac = "aa:bb:cc:dd:ee:05"
        db = SessionLocal()
        try:
            db.add(MacWhitelist(mac=mac, note="", status=1))
            db.commit()
            s = svc.create_whitelist_session(db, GW, mac, "192.168.6.61")
            s.status = 0
            s.revoked = True
            db.commit()
            token = s.token
        finally:
            db.close()
        # counters_v2 不会自动撤销踢线
        payload = {"device_id": GW, "gateway": [{"gw_id": GW, "clients": [{
            "id": 9, "mac": mac, "ip": "192.168.6.61", "token": token,
            "incoming_bytes": 1, "outgoing_bytes": 1}]}]}
        r = self.client.post("/wifidog/auth", params={"stage": "counters_v2", "gw_id": GW},
                             content=__import__("json").dumps(payload),
                             headers={"content-type": "application/json"})
        self.assertEqual(r.json()["result"][0]["auth_op"][0]["auth_code"], 0, r.text)
        db = SessionLocal()
        try:
            s = db.query(Sess).filter(Sess.token == token).first()
            self.assertTrue(s.revoked, "踢线标记不能被 counters 自动清除")
        finally:
            db.close()
        # 重新走网关 login 认证后恢复
        self.assertEqual(self._auth(stage="login", token=token, mac=mac, ip="192.168.6.61"), "Auth: 1")
        db = SessionLocal()
        try:
            s = db.query(Sess).filter(Sess.token == token).first()
            self.assertEqual(s.status, 1)
            self.assertFalse(s.revoked)
        finally:
            db.close()

    # 5. revoked 会话在 HTTP counters 必须被拒绝（与 WS/gwstats 一致）
    def test_revoked_session_denied_http_counters(self):
        db = SessionLocal()
        try:
            u = self._make_user(db)
            self._grant_sub(db, u.id)
            self._sess(db, "tok-revoked", u.id, status=0, revoked=True)
        finally:
            db.close()
        self.assertEqual(self._auth(stage="counters", token="tok-revoked",
                                    mac="aa:bb:cc:dd:ee:01"), "Auth: 0")

    # 6. 自助换绑：禁用账号 / 黑名单 MAC 必须被拒绝
    def test_device_rebind_rejects_disabled_and_blacklisted(self):
        db = SessionLocal()
        try:
            u = self._make_user(db, status=0, mac="aa:bb:cc:dd:ee:10")
            uid = u.id
            self._grant_sub(db, uid)
        finally:
            db.close()
        ct = device_auth.issue_change_token(uid, "13900002222", "aa:bb:cc:dd:ee:11")
        r = self.client.post("/portal/api/device/rebind",
                             json={"change_token": ct, "mac": "aa:bb:cc:dd:ee:11", "gw_id": GW})
        self.assertFalse(r.json()["ok"], r.text)
        self.assertIn("禁用", r.json()["msg"])

        db = SessionLocal()
        try:
            db.query(User).filter(User.id == uid).update({"status": 1})
            db.add(MacBlacklist(mac="aa:bb:cc:dd:ee:11", note="黑名单"))
            db.commit()
        finally:
            db.close()
        r = self.client.post("/portal/api/device/rebind",
                             json={"change_token": ct, "mac": "aa:bb:cc:dd:ee:11", "gw_id": GW})
        self.assertFalse(r.json()["ok"], r.text)
        self.assertIn("禁止", r.json()["msg"])

    # 7. 密码登录缺少 MAC 时不得继续下发 allow
    def test_password_login_requires_mac(self):
        db = SessionLocal()
        try:
            u = User(phone="13900003333", username="pwduser", password_hash=security.hash_password("Passw0rd!x"),
                     status=1)
            db.add(u)
            db.commit()
            uid = u.id
            self._grant_sub(db, uid)
        finally:
            db.close()
        r = self.client.post("/portal/api/password_login",
                             json={"username": "pwduser", "password": "Passw0rd!x", "gw_id": GW})
        self.assertFalse(r.json()["ok"], r.text)
        self.assertIn("MAC", r.json()["msg"])

    # 8. 后台保存网关时 secret 传空白不能清空原密钥
    def test_admin_device_secret_whitespace_keeps_old(self):
        r = self.client.post("/admin/api/devices",
                             json={"gw_id": "gw-secret", "name": "密钥网关", "secret": "s3cret-key"})
        self.assertTrue(r.json().get("ok"), r.text)
        r = self.client.post("/admin/api/devices",
                             json={"gw_id": "gw-secret", "name": "密钥网关", "secret": "   "})
        self.assertTrue(r.json().get("ok"), r.text)
        db = SessionLocal()
        try:
            d = db.query(Device).filter(Device.gw_id == "gw-secret").first()
            self.assertEqual(d.secret, "s3cret-key")
        finally:
            db.close()

    # 9. 后台解绑/改绑设备：旧设备即使已离线也要落入持久化踢线队列
    def test_admin_unbind_queues_kick_for_offline_old_device(self):
        db = SessionLocal()
        try:
            u = self._make_user(db, mac="aa:bb:cc:dd:ee:20")
            uid = u.id
            self._grant_sub(db, uid)
            self._sess(db, "tok-old-offline", uid, mac="aa:bb:cc:dd:ee:20",
                       status=0, ip="192.168.6.70")
        finally:
            db.close()
        r = self.client.post(f"/admin/api/users/{uid}/device", json={"mac": "", "kick": True})
        self.assertTrue(r.json().get("ok"), r.text)
        db = SessionLocal()
        try:
            task = db.query(KickTask).filter(KickTask.mac == "aa:bb:cc:dd:ee:20",
                                             KickTask.gw_id == GW).first()
            self.assertIsNotNone(task, "离线旧设备未进入踢线队列")
        finally:
            db.close()

    # 10. 踢线并拉黑：同 MAC 其他 token 会话一并下线
    def test_kick_block_closes_sibling_sessions(self):
        db = SessionLocal()
        try:
            u = self._make_user(db, mac="aa:bb:cc:dd:ee:30")
            uid = u.id
            self._grant_sub(db, uid)
            s1 = self._sess(db, "tok-sib-1", uid, mac="aa:bb:cc:dd:ee:30", gw_id=GW)
            s2 = self._sess(db, "tok-sib-2", uid, mac="aa:bb:cc:dd:ee:30", gw_id="gw-audit2")
            sid = s1.id
        finally:
            db.close()
        r = self.client.post(f"/admin/api/sessions/{sid}/kick", json={"block": True})
        self.assertTrue(r.json().get("ok"), r.text)
        db = SessionLocal()
        try:
            for tok in ("tok-sib-1", "tok-sib-2"):
                s = db.query(Sess).filter(Sess.token == tok).first()
                self.assertEqual(s.status, 0, tok)
                self.assertTrue(s.revoked, tok)
        finally:
            db.close()

    # 11. 验证码使用安全随机数且为 4 位数字
    def test_sms_code_is_4_digits(self):
        for _ in range(50):
            code = sms.generate_code()
            self.assertEqual(len(code), 4)
            self.assertTrue(code.isdigit())

    # 12. 离线但 stop_at 为 NULL 的僵尸会话可被清理
    def test_cleanup_removes_null_stop_at_offline_sessions(self):
        db = SessionLocal()
        try:
            old = datetime.now() - timedelta(days=30)
            db.add(Sess(token="tok-null-stop", user_id=0, gw_id=GW, mac="aa:bb:cc:dd:ee:40",
                        ip="", status=0, stop_at=None, start_at=old, last_update_at=old))
            db.commit()
            svc.cleanup_expired_records(db)
            s = db.query(Sess).filter(Sess.token == "tok-null-stop").first()
            self.assertIsNone(s)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
