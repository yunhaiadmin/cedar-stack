# -*- coding: utf-8 -*-
"""Go 账本写面影子捕获（G9a）判定与中间件测试。

钉死口径：
- 无行＝全关（shadow 关时零捕获、零开销透传）；
- 捕获清单 50 条逐条自匹配，近似路径（纯读面、配置写面、支付回跳）
  一律不进流；
- 归属判定序：JWT → 回调订单归属 → None（查不到订单仍捕获）；
- 只捕获已落账的：5xx 不进流，2xx/4xx 全捕；
- 捕获失败（写盘失败、开关读失败）永不反噬主流程。
"""
import importlib.util
import asyncio
import json
import os
import stat
import sys
import types
from pathlib import Path

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import config_service
from backend import go_biz as gb
from backend import models as base_models
from backend.integrations import store

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def db_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    base_models.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def db(db_factory):
    session = db_factory()
    store.invalidate()
    yield session
    session.close()
    store.invalidate()


def _set(db, **values):
    config_service.save_config(db, values, schema="go_ledger",
                               descriptions=gb.DESCRIPTIONS)
    db.commit()
    store.invalidate()


# ---------------------------------------------------------------------------
# 影子开关与切流判定
# ---------------------------------------------------------------------------

def test_shadow_disabled_by_default(db):
    assert gb.is_ledger_shadow_enabled(db) is False


def test_shadow_enabled_when_set(db):
    _set(db, go_ledger_shadow="true")
    assert gb.is_ledger_shadow_enabled(db) is True
    _set(db, go_ledger_shadow="0")
    assert gb.is_ledger_shadow_enabled(db) is False
    _set(db, go_ledger_shadow="off")
    assert gb.is_ledger_shadow_enabled(db) is False


def test_parse_allowlist_users():
    assert gb.parse_allowlist_users("1, 2, x, 3") == {1, 2, 3}
    assert gb.parse_allowlist_users("") == set()
    assert gb.parse_allowlist_users(None) == set()
    assert gb.parse_allowlist_users("  7  ") == {7}


def test_ledger_go_enabled_for_matrix(db):
    # 总闸关 → 全走 Python
    _set(db, go_ledger_enabled="false", go_ledger_allowlist_users="5")
    assert gb.ledger_go_enabled_for(db, 5) is False
    # 总闸开＋白名单命中 → 走 Go
    _set(db, go_ledger_enabled="true", go_ledger_allowlist_users="5, 9")
    assert gb.ledger_go_enabled_for(db, 5) is True
    assert gb.ledger_go_enabled_for(db, 9) is True
    # 总闸开＋未命中 → 走 Python
    assert gb.ledger_go_enabled_for(db, 6) is False
    # 白名单为空＝无人命中（fail-closed）
    _set(db, go_ledger_enabled="true", go_ledger_allowlist_users="")
    assert gb.ledger_go_enabled_for(db, 5) is False
    # 不可归属写恒走 Python
    assert gb.ledger_go_enabled_for(db, None) is False


# ---------------------------------------------------------------------------
# 捕获清单匹配
# ---------------------------------------------------------------------------

def test_capture_table_self_matches():
    assert len(gb.CAPTURE_TABLE) == 50
    for method, template in gb.CAPTURE_TABLE:
        # 模板本身（{} 段填一个实值）必须命中
        concrete = template.replace("{order_id}", "123") \
            .replace("{accrual_id}", "4") \
            .replace("{batch_id}", "b1") \
            .replace("{code_id}", "9") \
            .replace("{user_id}", "5") \
            .replace("{coupon_id}", "c1") \
            .replace("{level_id}", "2") \
            .replace("{agent_id}", "3") \
            .replace("{team_id}", "8") \
            .replace("{member_user_id}", "6") \
            .replace("{series_item_id}", "77") \
            .replace("{follow_id}", "11")
        assert "{" not in concrete, template
        assert gb.is_capture_path(method, concrete), (method, template)


def test_capture_table_near_misses():
    misses = [
        ("GET", "/api/user/wallet"),                      # 纯读
        ("GET", "/api/user/wallet/ledger"),               # 纯读
        ("GET", "/api/user/economy/payment/return"),      # 只展示，不履约
        ("PUT", "/api/admin/economy/settings"),           # 配置写
        ("POST", "/api/admin/economy/wallet/settings"),   # 配置写
        ("PUT", "/api/admin/economy/coupons/settings"),   # 配置写
        ("PUT", "/api/admin/invite/trial-policy"),        # 配置写
        ("POST", "/api/user/teams/preview"),              # 预览
        ("POST", "/api/user/membership/redeem/preview"),  # 预览
        ("GET", "/api/user/economy/payment/coupon/config"),  # 纯读
        ("POST", "/api/admin/economy/plans"),             # 计划面，不在 28 表
        ("DELETE", "/api/admin/economy/plans/1"),         # 同上
        ("POST", "/api/user/traffic/buy"),                # 不存在的路径
        ("GET", "/api/admin/economy/orders/1/close"),     # 方法不对
        ("POST", "/api/user/wallet/gift-codes/extra"),    # 多一段
    ]
    for method, path in misses:
        assert gb.is_capture_path(method, path) is False, (method, path)


def test_capture_table_get_writers_included():
    # 两条 GET 例外：确会写账，必须捕
    assert gb.is_capture_path("GET", "/api/user/wallet/gift-codes") is True
    assert gb.is_capture_path(
        "GET", "/api/user/economy/payment/notify") is True
    assert gb.is_capture_path(
        "GET", "/api/user/wallet/topup/notify") is True


# ---------------------------------------------------------------------------
# 归属判定序
# ---------------------------------------------------------------------------

def _seed_orders(db):
    db.add(base_models.SubscriptionOrder(
        order_id="SUB-1", user_id=7, plan_id=1, amount=120))
    db.add(base_models.WalletTopupOrder(
        order_no="TOP-1", user_id=8, amount_usd_fen=500,
        amount_cny_fen=3600, credit_usd_fen=500, rate_snapshot=7.2,
        fee_pct_snapshot=5))
    db.commit()


def test_resolve_callback_user_id_payment(db):
    _seed_orders(db)
    assert gb.resolve_callback_user_id(
        db, "payment", b"", b"out_trade_no=SUB-1") == 7
    # 正文表单里也行（POST 回调）
    assert gb.resolve_callback_user_id(
        db, "payment", b"out_trade_no=SUB-1&sign=x", b"") == 7
    # 查不到订单 → None（仍捕获，user_id 留空）
    assert gb.resolve_callback_user_id(
        db, "payment", b"", b"out_trade_no=NOPE") is None
    # 无 out_trade_no → None
    assert gb.resolve_callback_user_id(db, "payment", b"", b"") is None


def test_resolve_callback_user_id_topup(db):
    _seed_orders(db)
    assert gb.resolve_callback_user_id(
        db, "topup", b"", b"out_trade_no=TOP-1") == 8
    assert gb.resolve_callback_user_id(
        db, "topup", b"out_trade_no=TOP-1", b"") == 8
    assert gb.resolve_callback_user_id(
        db, "topup", b"", b"out_trade_no=NOPE") is None
    # 键列不对就查不到：订阅单用 order_id、充值单用 order_no，
    # 两表键名不可互换
    assert gb.resolve_callback_user_id(
        db, "payment", b"", b"out_trade_no=TOP-1") is None
    assert gb.resolve_callback_user_id(
        db, "topup", b"", b"out_trade_no=SUB-1") is None


def _scope(path="/api/user/wallet/redeem", method="POST", headers=None):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1"))
                    for k, v in (headers or {}).items()],
    }


def test_resolve_capture_user_id_jwt_first(db):
    from backend import security
    token = security.create_access_token(7)
    scope = _scope(headers={"authorization": f"Bearer {token}"})
    assert gb.resolve_capture_user_id(scope, db, b"{}", b"") == 7


def test_resolve_capture_user_id_callback_fallback(db):
    _seed_orders(db)
    scope = _scope(path="/api/user/economy/payment/notify")
    assert gb.resolve_capture_user_id(
        scope, db, b"", b"out_trade_no=SUB-1") == 7
    # 回调无凭据也无订单 → None，仍捕获
    assert gb.resolve_capture_user_id(
        scope, db, b"", b"out_trade_no=NOPE") is None


def test_resolve_capture_user_id_jwt_beats_callback(db):
    # JWT 命中时优先于回调归属（回调路径上若带了站内凭据，以 JWT 为准）
    from backend import security
    _seed_orders(db)
    token = security.create_access_token(9)
    scope = _scope(path="/api/user/economy/payment/notify",
                   headers={"authorization": f"Bearer {token}"})
    assert gb.resolve_capture_user_id(
        scope, db, b"", b"out_trade_no=SUB-1") == 9


# ---------------------------------------------------------------------------
# 写盘
# ---------------------------------------------------------------------------

def test_build_op_fields():
    op = gb.build_op("POST", "/api/user/wallet/redeem?x=1",
                     b'{"code": "REN-ABC"}', "application/json", 7)
    assert op["method"] == "POST"
    assert op["path"] == "/api/user/wallet/redeem?x=1"
    assert op["body"] == '{"code": "REN-ABC"}'
    assert op["content_type"] == "application/json"
    assert op["user_id"] == 7
    assert op["ts"].endswith("Z")


def test_capture_ledger_op_appends_and_mode_600(tmp_path, monkeypatch):
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    op1 = gb.build_op("POST", "/api/user/wallet/redeem",
                      b'{"code": "A"}', "application/json", 7)
    op2 = gb.build_op("POST", "/api/user/wallet/redeem",
                      b'{"code": "B"}', "application/json", 7)
    assert gb.capture_ledger_op(op1) is True
    assert gb.capture_ledger_op(op2) is True
    lines = (tmp_path / "ops.jsonl").read_text(
        encoding="utf-8").strip().split("\n")
    assert len(lines) == 2
    assert json.loads(lines[0])["body"] == '{"code": "A"}'
    assert json.loads(lines[1])["body"] == '{"code": "B"}'
    mode = stat.S_IMODE((tmp_path / "ops.jsonl").stat().st_mode)
    assert mode == 0o600


def test_capture_ledger_op_failure_never_raises(tmp_path, monkeypatch):
    # 写盘目标是个目录 → 失败只返回 False，不抛异常
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path))
    op = gb.build_op("POST", "/api/user/wallet/redeem",
                     b'{}', "application/json", 7)
    assert gb.capture_ledger_op(op) is False


# ---------------------------------------------------------------------------
# 中间件端到端（httpx ASGI 直驱，不起真实服务）
# ---------------------------------------------------------------------------

class _FakeApp:
    """按路径回固定状态码并原样回显请求体。"""

    def __init__(self):
        self.seen_bodies = []

    async def __call__(self, scope, receive, send):
        body = b""
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            body += message.get("body", b"") or b""
            if not message.get("more_body", False):
                break
        self.seen_bodies.append(body)
        path = scope.get("path", "")
        fail = dict(
            (k.decode("latin-1").lower(), v.decode("latin-1"))
            for k, v in scope.get("headers", [])).get("x-fail") == "1"
        status = 500 if fail else 200
        payload = b'{"ok": true, "echo": ' + body + b"}"
        await send({"type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": payload})


class _StubSessionLocal:
    """让中间件内部的 SessionLocal() 拿到测试 sqlite 会话。"""

    def __init__(self, session):
        self._session = session

    def __call__(self):
        session = self._session

        class _Ctx:
            def __enter__(self):
                return session

            def __exit__(self, *exc):
                return False

        return _Ctx()


def _ops_lines(tmp_path):
    ops_file = tmp_path / "ops.jsonl"
    if not ops_file.exists():
        return []
    return [json.loads(line) for line in
            ops_file.read_text(encoding="utf-8").strip().split("\n") if line]


async def _drive(app, method, path, headers=None, content=b""):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
            transport=transport, base_url="http://api") as client:
        return await client.request(method, path, headers=headers or {},
                                    content=content)


def _run(coro):
    # 仓库无 pytest-asyncio 基建：中间件端到端用 asyncio.run 同步驱动。
    return asyncio.run(coro)


def test_middleware_captures_ledger_2xx(db, tmp_path, monkeypatch):
    _set(db, go_ledger_shadow="true")
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    monkeypatch.setattr("backend.database.SessionLocal",
                        _StubSessionLocal(db))
    from backend import security
    token = security.create_access_token(7)
    fake = _FakeApp()
    app = gb.LedgerShadowCaptureMiddleware(fake)
    resp = _run(_drive(
        app, "POST", "/api/user/wallet/redeem",
        headers={"authorization": f"Bearer {token}",
                 "content-type": "application/json"},
        content=b'{"code": "REN-ABC"}'))
    assert resp.status_code == 200
    assert resp.json()["echo"] == {"code": "REN-ABC"}  # 响应体原样透传
    ops = _ops_lines(tmp_path)
    assert len(ops) == 1
    assert ops[0]["method"] == "POST"
    assert ops[0]["path"] == "/api/user/wallet/redeem"
    assert ops[0]["body"] == '{"code": "REN-ABC"}'
    assert ops[0]["content_type"] == "application/json"
    assert ops[0]["user_id"] == 7
    assert "authorization" not in ops[0]  # 不存原始凭据


def test_middleware_skips_5xx_and_non_ledger(db, tmp_path, monkeypatch):
    _set(db, go_ledger_shadow="true")
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    monkeypatch.setattr("backend.database.SessionLocal",
                        _StubSessionLocal(db))
    fake = _FakeApp()
    app = gb.LedgerShadowCaptureMiddleware(fake)
    # 5xx：未落账，不进流（响应本身仍是 500，不被改写）
    resp = _run(_drive(
        app, "POST", "/api/user/wallet/redeem",
        headers={"x-fail": "1"}, content=b'{"code": "X"}'))
    assert resp.status_code == 500
    # 非账本面：不进流
    resp = _run(_drive(app, "GET", "/api/user/wallet"))
    assert resp.status_code == 200
    assert _ops_lines(tmp_path) == []


def test_middleware_captures_ledger_get_and_notify(
        db, tmp_path, monkeypatch):
    _set(db, go_ledger_shadow="true")
    _seed_orders(db)
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    monkeypatch.setattr("backend.database.SessionLocal",
                        _StubSessionLocal(db))
    fake = _FakeApp()
    app = gb.LedgerShadowCaptureMiddleware(fake)
    # GET 惰性退款面：无 JWT → user_id 为 None，仍捕获
    resp = _run(_drive(app, "GET", "/api/user/wallet/gift-codes"))
    assert resp.status_code == 200
    # 易支付回调 GET：按 out_trade_no 归属
    resp = _run(_drive(
        app, "GET",
        "/api/user/economy/payment/notify?out_trade_no=SUB-1&sign=x"))
    assert resp.status_code == 200
    ops = _ops_lines(tmp_path)
    assert len(ops) == 2
    assert ops[0]["method"] == "GET"
    assert ops[0]["path"] == "/api/user/wallet/gift-codes"
    assert ops[0]["user_id"] is None
    assert ops[1]["method"] == "GET"
    assert ops[1]["path"] == (
        "/api/user/economy/payment/notify?out_trade_no=SUB-1&sign=x")
    assert ops[1]["user_id"] == 7


def test_middleware_shadow_off_zero_capture(
        db, tmp_path, monkeypatch):
    # 影子关：账本写请求直接透传，不建操作流文件
    monkeypatch.setattr(gb, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(gb, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    monkeypatch.setattr("backend.database.SessionLocal",
                        _StubSessionLocal(db))
    fake = _FakeApp()
    app = gb.LedgerShadowCaptureMiddleware(fake)
    resp = _run(_drive(app, "POST", "/api/user/wallet/redeem",
                       content=b'{"code": "REN-ABC"}'))
    assert resp.status_code == 200
    assert not (tmp_path / "ops.jsonl").exists()


# ---------------------------------------------------------------------------
# 轮转脚本
# ---------------------------------------------------------------------------

def _load_rotate_script():
    spec = importlib.util.spec_from_file_location(
        "rotate_ledger_shadow",
        REPO_ROOT / "scripts" / "rotate_ledger_shadow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_ops(tmp_path, first_ts, extra_lines=0):
    ops = tmp_path / "ops.jsonl"
    lines = [json.dumps({"method": "POST", "path": "/x",
                         "body": "{}", "content_type": "",
                         "user_id": 1, "ts": first_ts},
                        ensure_ascii=False)]
    lines += [json.dumps({"method": "POST", "path": "/x",
                          "body": "{}", "content_type": "",
                          "user_id": 1, "ts": first_ts},
                         ensure_ascii=False)] * extra_lines
    ops.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return ops


def test_rotate_weekly_by_first_line_week(tmp_path, monkeypatch):
    mod = _load_rotate_script()
    monkeypatch.setattr(mod, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    # 首行是上周的 ts → 轮转为上周文件
    _write_ops(tmp_path, "2026-11-23T10:00:00Z")  # 2026-W48
    assert mod.rotate() == 0
    assert not (tmp_path / "ops.jsonl").exists()
    assert (tmp_path / "ops-2026-W48.jsonl").exists()


def test_rotate_noop_current_week(tmp_path, monkeypatch):
    mod = _load_rotate_script()
    monkeypatch.setattr(mod, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_ops(tmp_path, now)
    assert mod.rotate() == 0
    assert (tmp_path / "ops.jsonl").exists()
    assert list(tmp_path.glob("ops-*.jsonl")) == []


def test_rotate_never_deletes(tmp_path, monkeypatch):
    mod = _load_rotate_script()
    monkeypatch.setattr(mod, "OPS_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "OPS_FILE", str(tmp_path / "ops.jsonl"))
    monkeypatch.setattr(mod, "MAX_BYTES", 10)
    _write_ops(tmp_path, "2026-12-02T10:00:00Z")
    assert mod.rotate() == 0
    rotated = list(tmp_path.glob("ops-*.jsonl"))
    assert len(rotated) == 1
    assert rotated[0].stat().st_size > 0  # 轮转文件保留内容，不删
