"""跨模块协调、状态同步与引用一致性回归（隔离临时数据库）。"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

TMP = tempfile.mkdtemp(prefix="wifidog-coordination-")
os.environ.update({
    "WIFIDOG_DB_URL": f"sqlite:///{TMP}/app.db",
    "WIFIDOG_DB_ECHO": "0",
    "WIFIDOG_SECRET": "coordination-secret-" + TMP,
    "WIFIDOG_REDIS_URL": "redis://127.0.0.1:6399/0",
})

from fastapi.testclient import TestClient  # noqa: E402

import app as app_package  # noqa: E402
from app import alipay, device_auth, services_auth as svc  # noqa: E402
from app.database import Base, SessionLocal  # noqa: E402
from app.main import app, healthz  # noqa: E402
from app.models import (  # noqa: E402
    AlipayOAuthState, Device, IpWhitelist, KickTask, MacBlacklist, MacWhitelist,
    Order, Plan, Session as Sess, SmsCode, Subscription, SubscriptionOrder, User,
)
from app.routers import alipay_admin, portal, wifidog, ws as ws_router  # noqa: E402

GW = "gw-coordination"
MAC1 = "02:00:00:00:00:01"
MAC2 = "02:00:00:00:00:02"


class CoordinationAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        r = cls.client.post("/admin/api/login", json={"username": "admin", "password": "admin123"})
        assert r.json().get("ok"), r.text

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        self.client.cookies.delete(portal.TOKEN_COOKIE)
        self.client.cookies.delete(portal.DEVICE_COOKIE)
        db = SessionLocal()
        try:
            for model in (KickTask, MacBlacklist, MacWhitelist, IpWhitelist, Sess,
                          SubscriptionOrder, Subscription, Order, SmsCode,
                          AlipayOAuthState, User, Device):
                db.query(model).delete()
            db.query(Plan).delete()
            db.commit()
            db.add(Device(gw_id=GW, name="协调测试网关", status=1))
            self.plan = Plan(name="协调月卡", type="flow", price=100, valid_days=30,
                             traffic_mb=100, device_limit=2, status=1)
            db.add(self.plan)
            db.commit()
            self.plan_id = self.plan.id
        finally:
            db.close()

    def user(self, db, phone="13900004444", **kw):
        u = User(phone=phone, nickname="协调测试", status=1, **kw)
        db.add(u)
        db.commit()
        db.refresh(u)
        return u

    def subscription(self, db, uid, **kw):
        fields = dict(user_id=uid, plan_id=self.plan_id, plan_name="协调月卡",
                      start_at=datetime.now(), expire_at=datetime.now() + timedelta(days=30),
                      traffic_total_mb=100, traffic_used_mb=0, device_limit=2, status=1)
        fields.update(kw)
        sub = Subscription(**fields)
        db.add(sub)
        db.commit()
        db.refresh(sub)
        return sub

    def session(self, db, uid, token="coord-token", mac=MAC1, **kw):
        fields = dict(token=token, user_id=uid, gw_id=GW, mac=mac,
                      ip="192.168.50.10", status=1, start_at=datetime.now(),
                      last_update_at=datetime.now())
        fields.update(kw)
        sess = Sess(**fields)
        db.add(sess)
        db.commit()
        return sess

    def test_application_changelog_and_static_versions_agree(self):
        changelog = (Path(__file__).parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
        latest = changelog.split("## v", 1)[1].split("（", 1)[0]
        self.assertEqual(app.version, latest)
        self.assertEqual(app_package.__version__, latest)
        for name in ("login.html", "plans.html", "success.html", "pay_mock.html"):
            text = (Path(__file__).parents[1] / "app/templates/portal" / name).read_text(encoding="utf-8")
            self.assertIn("/static/ui.css?v={{ app_version }}", text, name)
            self.assertIn("/static/ui.js?v={{ app_version }}", text, name)

    def test_schema_document_contains_every_model_column(self):
        path = Path(__file__).parents[1] / "docs/schema.sql"
        con = sqlite3.connect(":memory:")
        try:
            con.executescript(path.read_text(encoding="utf-8"))
            for table in Base.metadata.sorted_tables:
                actual = {r[1] for r in con.execute(f'PRAGMA table_info("{table.name}")')}
                self.assertEqual(set(table.columns.keys()), actual, table.name)
        finally:
            con.close()

    def test_sms_login_rejects_missing_mac_before_consuming_code(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            self.subscription(db, u.id)
            db.add(SmsCode(phone=u.phone, code="1234", expire_at=datetime.now() + timedelta(minutes=5)))
            db.commit()
        finally:
            db.close()
        r = self.client.post("/portal/api/login", json={"phone": "13900004444", "code": "1234", "gw_id": GW})
        self.assertFalse(r.json()["ok"])
        self.assertIn("MAC", r.json()["msg"])
        db = SessionLocal()
        try:
            self.assertFalse(db.query(SmsCode).filter(SmsCode.phone == "13900004444").first().used)
        finally:
            db.close()

    def test_sms_retry_response_keeps_verified_device_ticket(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            self.subscription(db, u.id)
            db.add(SmsCode(phone=u.phone, code="1234", expire_at=datetime.now() + timedelta(minutes=5)))
            db.commit()
        finally:
            db.close()
        with patch.object(portal, "push_client_allow", new=AsyncMock(return_value=0)):
            r = self.client.post("/portal/api/login", json={
                "phone": "13900004444", "code": "1234", "gw_id": GW, "mac": MAC1,
                "ip": "192.168.50.10",
            })
        self.assertTrue(r.json()["need_retry"], r.text)
        self.assertIn(portal.DEVICE_COOKIE, r.cookies)

    def test_rebind_retry_is_idempotent_and_sets_device_ticket(self):
        db = SessionLocal()
        try:
            u = self.user(db, mac=MAC1, mac_change_count=0, device_change_limit=3)
            uid = u.id
            self.subscription(db, uid)
        finally:
            db.close()
        ticket = device_auth.issue_change_token(uid, "13900004444", MAC2)
        with patch.object(portal, "push_client_allow", new=AsyncMock(return_value=0)):
            for _ in range(2):
                r = self.client.post("/portal/api/device/rebind", json={
                    "change_token": ticket, "mac": MAC2, "gw_id": GW, "ip": "192.168.50.11",
                })
                self.assertTrue(r.json()["need_retry"], r.text)
                self.assertIn(portal.DEVICE_COOKIE, r.cookies)
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.id == uid).first()
            self.assertEqual(u.mac, MAC2)
            self.assertEqual(u.mac_change_count, 1)
        finally:
            db.close()

    def test_ws_publish_does_not_use_unrelated_gateway_presence(self):
        async def run():
            with patch.object(wifidog, "_ws_deliver_local", new=AsyncMock(return_value=0)), \
                 patch.object(wifidog.ws_bus, "publish_command", new=AsyncMock(return_value=True)), \
                 patch.object(wifidog.ws_bus, "global_conn_count", return_value=1), \
                 patch.object(wifidog.ws_bus, "gateway_conn_count", return_value=0, create=True):
                return await wifidog.push_op({"op": "auth"}, "target-offline")
        import asyncio
        self.assertEqual(asyncio.run(run()), 0)

    def test_ws_bad_client_does_not_drop_whole_batch(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            self.subscription(db, u.id)
            self.session(db, u.id, token="ws-good")
            payload = {"op": "counters", "device_id": GW, "gateway": [{"gw_id": GW, "clients": [
                {"id": "bad", "mac": MAC2, "ip": "192.168.50.11", "token": "missing"},
                {"id": 2, "mac": MAC1, "ip": "192.168.50.10", "token": "ws-good"},
            ]}]}
            resp, stats = ws_router._process_counters(db, payload)
            ops = resp["data"]["result"][0]["auth_op"]
            self.assertEqual(len(ops), 2)
            self.assertEqual(ops[1]["auth_code"], 1)
            self.assertEqual(stats["clients"], 2)
        finally:
            db.close()

    def test_http_and_ws_reject_token_replayed_on_another_mac(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            self.subscription(db, u.id)
            self.session(db, u.id, token="bound-token")
        finally:
            db.close()
        r = self.client.get("/wifidog/auth", params={
            "stage": "counters", "gw_id": GW, "token": "bound-token", "mac": MAC2,
            "ip": "192.168.50.11", "incoming": 1, "outgoing": 1,
        })
        self.assertEqual(r.text.strip(), "Auth: 0")
        db = SessionLocal()
        try:
            sess = db.query(Sess).filter(Sess.token == "bound-token").first()
            sess.status = 1
            sess.mac = MAC1
            db.commit()
            payload = {"op": "counters", "device_id": GW, "gateway": [{"gw_id": GW, "clients": [
                {"id": 2, "mac": MAC2, "ip": "192.168.50.11", "token": "bound-token"},
            ]}]}
            resp, _ = ws_router._process_counters(db, payload)
            self.assertEqual(resp["data"]["result"][0]["auth_op"][0]["auth_code"], 0)
        finally:
            db.close()

    def test_ws_whitelist_recovers_without_token_like_http(self):
        db = SessionLocal()
        try:
            db.add(MacWhitelist(mac=MAC1, status=1))
            db.commit()
            payload = {"op": "counters", "device_id": GW, "gateway": [{"gw_id": GW, "clients": [
                {"id": 2, "mac": MAC1, "ip": "192.168.50.10", "token": ""},
            ]}]}
            resp, _ = ws_router._process_counters(db, payload)
            self.assertEqual(resp["data"]["result"][0]["auth_op"][0]["auth_code"], 1)
            self.assertIsNotNone(db.query(Sess).filter(Sess.token == "wl-" + MAC1.replace(":", "")).first())
        finally:
            db.close()

    def test_oauth_existing_phone_user_persists_alipay_binding(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            uid = u.id
            db.add(AlipayOAuthState(state="state-bind", used=False,
                                    expire_at=datetime.now() + timedelta(minutes=5),
                                    payload=json.dumps({"phone": u.phone, "gw_id": GW, "mac": MAC1})))
            db.commit()
        finally:
            db.close()
        with patch.object(alipay, "oauth_token", return_value={"user_id": "ali-user-1", "access_token": "at"}), \
             patch.object(alipay, "user_info", return_value={"nick_name": "支付宝测试"}):
            r = self.client.get("/portal/alipay/oauth/callback",
                                params={"state": "state-bind", "auth_code": "code"}, follow_redirects=False)
        self.assertIn(r.status_code, (302, 303), r.text)
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.id == uid).first()
            self.assertEqual(u.alipay_user_id, "ali-user-1")
            self.assertIsNotNone(u.alipay_bound_at)
        finally:
            db.close()

    def test_admin_query_does_not_report_success_when_activation_fails(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            order = Order(order_no="QUERY-FAIL", user_id=u.id, plan_id=999999,
                          plan_name="已删套餐", amount=100, status=0, pay_type="alipay")
            db.add(order)
            db.commit()
            oid = order.id
        finally:
            db.close()
        with patch.object(alipay, "pay_ready", return_value=True), \
             patch.object(alipay, "query_trade", return_value={
                 "trade_status": "TRADE_SUCCESS", "trade_no": "ALI1", "total_amount": "1.00"}):
            result = alipay_admin.query_order(oid, db=SessionLocal(), _adm=None)
        self.assertFalse(result["ok"])
        self.assertIn("开通失败", result["msg"])

    def test_admin_query_repairs_paid_order_missing_ledger(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            order = Order(order_no="QUERY-REPAIR", user_id=u.id, plan_id=self.plan_id,
                          plan_name=self.plan.name, amount=100, status=1, pay_type="alipay",
                          paid_at=datetime.now())
            db.add(order)
            db.commit()
            oid = order.id
        finally:
            db.close()
        db = SessionLocal()
        try:
            with patch.object(alipay, "pay_ready", return_value=True), \
                 patch.object(alipay, "query_trade", return_value={
                     "trade_status": "TRADE_SUCCESS", "trade_no": "ALI2", "total_amount": "1.00"}):
                result = alipay_admin.query_order(oid, db=db, _adm=None)
            self.assertTrue(result["ok"], result)
            self.assertIsNotNone(db.query(SubscriptionOrder).filter(SubscriptionOrder.order_id == oid).first())
        finally:
            db.close()

    def test_refund_earlier_renewal_recalculates_remaining_entitlement(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            orders = []
            for i in range(2):
                order = Order(order_no=f"RENEW-{i}", user_id=u.id, plan_id=self.plan_id,
                              plan_name=self.plan.name, amount=100, status=0, pay_type="mock")
                db.add(order)
                db.commit()
                self.assertTrue(svc.pay_order_success(db, order, pay_type="mock"))
                orders.append(order)
            now = datetime.now()
            orders[0].paid_at = now - timedelta(days=10)
            orders[1].paid_at = now
            db.commit()
            sub = db.query(Subscription).filter(Subscription.user_id == u.id).first()
            sub.traffic_used_mb = 5
            db.commit()
            ok, msg = svc.refund_order(db, orders[0], "退早期续费", channel_refunded=True)
            self.assertTrue(ok, msg)
            db.refresh(sub)
            self.assertEqual(sub.status, 1)
            self.assertEqual(sub.traffic_total_mb, 100)
            self.assertEqual(sub.traffic_used_mb, 5)
            expected = orders[1].paid_at + timedelta(days=30)
            self.assertLess(abs((sub.expire_at - expected).total_seconds()), 2,
                            (sub.expire_at, expected))
        finally:
            db.close()

    def test_plan_sync_preserves_used_traffic(self):
        db = SessionLocal()
        try:
            u = self.user(db)
            sub = self.subscription(db, u.id, traffic_total_mb=100, traffic_used_mb=20)
            plan = db.query(Plan).filter(Plan.id == self.plan_id).first()
            plan.traffic_mb = 200
            svc.sync_plan_subscriptions(db, plan)
            db.refresh(sub)
            self.assertEqual(sub.traffic_total_mb, 220)
            self.assertEqual(sub.traffic_used_mb, 20)
        finally:
            db.close()

    def test_healthz_returns_503_when_database_unavailable(self):
        class BadSession:
            def execute(self, *_):
                raise RuntimeError("db down")
            def close(self):
                pass
        with patch("app.main.SessionLocal", return_value=BadSession()):
            response = healthz()
        self.assertEqual(getattr(response, "status_code", None), 503)


if __name__ == "__main__":
    unittest.main()
