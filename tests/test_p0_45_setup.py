"""P0-4/P0-5 回归测试：初始化入口的部署者凭据与跨进程互斥。

P0-4：初始化入口无部署者凭据，未初始化时可被任意访问者抢占管理员。
修复：凭据双轨——配了 SETUP_BOOTSTRAP_TOKEN 以它为准；没配时服务
自生成一次性初始化码（日志 + /data/setup_code.txt），请求必须携带
一致的 bootstrap_token（token 或初始化码）。两种口径都不保留
「无凭据放行」，抢注窗口不存在。

P0-5：threading.Lock 只在进程内有效，多 worker 下两个进程可同时通过检查
并创建不同用户名的管理员。修复：PG 用 advisory lock，SQLite 沿用进程内锁。

全部离线：内存 SQLite + 进程内路由，不发起真实网络请求。
"""
from __future__ import annotations

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models
from backend.emby_server import models as em


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def setup_client(db):
    from backend.api import setup as setup_api
    from backend.database import get_db

    app = FastAPI()
    app.include_router(setup_api.router)

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clear_setup_rate_limit():
    """setup 端点限流是进程级共享状态（8 次/分钟/IP）：不清干净，
    文件内多个用例的 POST 累计会把后面的用例顶成 429（与
    test_account_security.py 同款复位口径）。"""
    from backend import ratelimit

    ratelimit._limiter._hits.clear()
    yield
    ratelimit._limiter._hits.clear()


def _status(client):
    return client.get("/api/admin/setup/status").json()["setup_completed"]


# ===========================================================================
# P0-4：bootstrap token
# ===========================================================================

def test_bootstrap_token_required_when_set(db, setup_client, monkeypatch):
    """设置了 SETUP_BOOTSTRAP_TOKEN 时，不带 token 必须 403。"""
    monkeypatch.setenv("SETUP_BOOTSTRAP_TOKEN", "deploy-secret-123")
    assert not _status(setup_client)

    r = setup_client.post("/api/admin/setup", json={
        "username": "attacker", "password": "Attacker123!@#",
    })
    assert r.status_code == 403, r.text
    assert "bootstrap" in r.text.lower()
    # 攻击者没有得逞：没有管理员被创建
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 0
    assert not _status(setup_client)


def test_bootstrap_token_wrong_rejected(db, setup_client, monkeypatch):
    """token 错误必须 403。"""
    monkeypatch.setenv("SETUP_BOOTSTRAP_TOKEN", "deploy-secret-123")
    r = setup_client.post("/api/admin/setup", json={
        "username": "attacker", "password": "Attacker123!@#",
        "bootstrap_token": "wrong-token",
    })
    assert r.status_code == 403, r.text
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 0


def test_bootstrap_token_correct_allows_setup(db, setup_client, monkeypatch):
    """token 正确时可以完成初始化，之后入口永久关闭。"""
    monkeypatch.setenv("SETUP_BOOTSTRAP_TOKEN", "deploy-secret-123")
    r = setup_client.post("/api/admin/setup", json={
        "username": "realadmin", "password": "RealAdmin123!@#",
        "bootstrap_token": "deploy-secret-123",
    })
    assert r.status_code == 200, r.text
    assert r.json()["setup_completed"] is True
    assert _status(setup_client)

    # 之后再调用一律 403（即使带对的 token）
    r = setup_client.post("/api/admin/setup", json={
        "username": "attacker2", "password": "Attacker123!@#",
        "bootstrap_token": "deploy-secret-123",
    })
    assert r.status_code == 403, r.text
    # 只有一个管理员
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 1


def test_no_bootstrap_token_env_uses_generated_setup_code(
        db, setup_client, monkeypatch, tmp_path):
    """未设置 SETUP_BOOTSTRAP_TOKEN 时走初始化码双轨（取代旧 fail-closed）。

    服务自生成一次性初始化码（日志 + AETRIX_SETUP_CODE_FILE 落盘）：
    不带码 403、带错码 403、带对码可建第一个管理员；建完码文件
    即删、入口永久关闭。无凭据放行仍然不存在，抢注窗口不成立。
    """
    from backend.api import setup as setup_api

    monkeypatch.delenv("SETUP_BOOTSTRAP_TOKEN", raising=False)
    code_file = tmp_path / "setup_code.txt"
    monkeypatch.setenv("AETRIX_SETUP_CODE_FILE", str(code_file))
    assert not _status(setup_client)
    # status 在码模式下已把码生成落盘，部署者从盘/日志取码
    status_body = setup_client.get("/api/admin/setup/status").json()
    assert status_body["bootstrap_mode"] == "code"
    code = code_file.read_text(encoding="utf-8").strip()
    assert code

    r = setup_client.post("/api/admin/setup", json={
        "username": "attacker", "password": "Attacker123!@#",
    })
    assert r.status_code == 403, r.text

    r = setup_client.post("/api/admin/setup", json={
        "username": "attacker", "password": "Attacker123!@#",
        "bootstrap_token": "any-guess",
    })
    assert r.status_code == 403, r.text
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 0

    r = setup_client.post("/api/admin/setup", json={
        "username": "firstadmin", "password": "FirstAdmin123!@#",
        "bootstrap_token": code,
    })
    assert r.status_code == 200, r.text
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 1
    assert _status(setup_client)
    # 码一次性：建完即删文件
    assert not code_file.exists()
    assert setup_api._setup_code_path() == str(code_file)


# ===========================================================================
# P0-5：跨进程互斥（SQLite 下验证锁的基本语义）
# ===========================================================================

def test_setup_lock_is_reentrant_safe(db, setup_client, monkeypatch):
    """锁的基本语义：串行执行两次 setup，第二次 403，只有一个管理员。"""
    monkeypatch.setenv("SETUP_BOOTSTRAP_TOKEN", "deploy-secret-123")
    r1 = setup_client.post("/api/admin/setup", json={
        "username": "first", "password": "FirstAdmin123!@#",
        "bootstrap_token": "deploy-secret-123",
    })
    assert r1.status_code == 200, r1.text
    r2 = setup_client.post("/api/admin/setup", json={
        "username": "second", "password": "SecondAdmin123!@#",
        "bootstrap_token": "deploy-secret-123",
    })
    assert r2.status_code == 403, r2.text
    assert db.query(models.WebUser).filter_by(is_staff=True).count() == 1


def test_setup_lock_class_exists_and_works(db):
    """_SetupLock 上下文管理器在 SQLite 下能正常加锁/解锁（不抛异常）。"""
    from backend.api.setup import _SetupLock
    with _SetupLock(db):
        pass
    # 二次进入也正常（锁已释放）
    with _SetupLock(db):
        pass


def test_pg_lock_key_is_stable():
    """advisory lock key 稳定（重启后一致），且为有符号 64 位。"""
    from backend.api.setup import _SETUP_PG_LOCK_KEY
    assert -(2 ** 63) <= _SETUP_PG_LOCK_KEY < 2 ** 63
    # 同一进程内多次导入一致
    import importlib
    import backend.api.setup as setup_mod
    importlib.reload(setup_mod)
    assert setup_mod._SETUP_PG_LOCK_KEY == _SETUP_PG_LOCK_KEY
