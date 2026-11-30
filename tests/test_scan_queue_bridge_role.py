"""扫描入队分流：桥接角色只入队、永不本地执行（D-S4-1）。

真实背景：分流原先只认 AETRIX_ROLE == "api" 走 Redis 桥，其余角色
全部落 scan_queue 的进程内队列、就地起线程真扫。但 EA 进程
（emby_api）挂着与 API 相同的扫描触发路由——compat 的
/Library/Refresh（trigger=client）、nodes 节点 scan（trigger=node）
等都调 scan_queue.enqueue——而 EA 的实际角色根本不是 "api"：
主容器里 run_all 只给 api 子进程覆盖角色，EA 沿用容器 env 是
"all"；流节点容器里是 "stream"。于是 EA 触发的扫描全在 EA 进程内
执行。Go 接管队列消费后，EA 会成为第二个扫描执行体与 Go 双跑。

这里钉住：
1. 桥接角色判定：已声明且非 worker 的角色（api / all / stream /
   ea）都是桥接角色；worker 与未声明（单体）是执行者；
2. EA 的实际角色（all / stream）下 enqueue 走 Redis push、
   enqueue_local 绝不被调用；cancel 走 Redis 取消；is_busy 查
   Redis 去重集合；
3. api 角色行为与改前一致（同路同断言）；
4. worker / 单体角色仍走进程内队列，Redis 一个字节都不写；
5. 桥接角色但 Redis 不可用时，回退进程内队列（与 api 现行口径
   一致：宁可本进程扫，也不能把触发吞掉）。
"""
import json
import os
import types

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest

from backend.emby_server import scan_queue
from backend.emby_server import scan_queue_redis as rq


# ==================== 替身 ====================

class FakeRedis:
    """push / cancel / is_busy 用得到的最小 Redis 替身"""

    def __init__(self):
        self.lists = {}
        self.sets = {}

    def _l(self, k):
        return self.lists.setdefault(k, [])

    def _s(self, k):
        return self.sets.setdefault(k, set())

    def sadd(self, k, *members):
        s = self._s(k)
        added = 0
        for m in members:
            if m not in s:
                s.add(m)
                added += 1
        return added

    def srem(self, k, *members):
        s = self._s(k)
        n = 0
        for m in members:
            if m in s:
                s.discard(m)
                n += 1
        return n

    def sismember(self, k, m):
        return m in self._s(k)

    def rpush(self, k, *values):
        self._l(k).extend(values)
        return len(self._l(k))

    def lrange(self, k, start, end):
        items = self._l(k)
        return items[start:] if end == -1 else items[start:end + 1]

    def llen(self, k):
        return len(self._l(k))

    def lrem(self, k, count, value):
        lst = self._l(k)
        removed = 0
        for i, x in enumerate(list(lst)):
            if x == value:
                lst.pop(i)
                removed += 1
                if count > 0 and removed >= count:
                    break
        return removed

    def expire(self, k, seconds):
        return True


@pytest.fixture()
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(rq, "_redis", lambda: fake)
    return fake


@pytest.fixture()
def local_spy(monkeypatch):
    """enqueue_local 哨兵：被调用就记录，并返回可辨识的标记结果"""
    calls = []

    def _spy(library, *, trigger="manual", force_full=False):
        calls.append({"library_id": int(library.id), "trigger": trigger,
                      "force_full": force_full})
        return {"created": True, "task": {"via": "local-spy"}}

    monkeypatch.setattr(scan_queue, "enqueue_local", _spy)
    return calls


def _as_role(monkeypatch, role):
    """scan_queue 的角色是 import 时定格的模块常量、scan_queue_redis
    每次读 env——生产里同源，测试里两边都要设。"""
    monkeypatch.setattr(scan_queue, "AETRIX_ROLE", role)
    if role:
        monkeypatch.setenv("AETRIX_ROLE", role)
    else:
        monkeypatch.delenv("AETRIX_ROLE", raising=False)


def _lib(library_id=7):
    return types.SimpleNamespace(id=library_id, name="桥接测试库")


# ==================== 1. 角色判定 ====================

@pytest.mark.parametrize("role", ["api", "all", "stream", "ea", "API", " All "])
def test_bridge_roles(role):
    assert rq.is_bridge_role(role) is True


@pytest.mark.parametrize("role", ["worker", "WORKER", "", "  ", None])
def test_executor_roles(role):
    assert rq.is_bridge_role(role) is False


def test_is_redis_mode_follows_bridge_role(monkeypatch, fake_redis):
    _as_role(monkeypatch, "all")
    assert rq.is_redis_mode() is True
    _as_role(monkeypatch, "stream")
    assert rq.is_redis_mode() is True
    _as_role(monkeypatch, "worker")
    assert rq.is_redis_mode() is False
    _as_role(monkeypatch, "")
    assert rq.is_redis_mode() is False


def test_is_redis_mode_needs_redis(monkeypatch):
    monkeypatch.setattr(rq, "_redis", lambda: None)
    _as_role(monkeypatch, "all")
    assert rq.is_redis_mode() is False


# ==================== 2. EA 实际角色：只入队不本地执行 ====================

@pytest.mark.parametrize("role", ["all", "stream"])
def test_enqueue_ea_roles_push_redis_never_local(monkeypatch, fake_redis, local_spy, role):
    _as_role(monkeypatch, role)
    result = scan_queue.enqueue(_lib(), trigger="client")
    assert result["created"] is True
    assert result["task"]["via"] == "redis"
    assert local_spy == [], "桥接角色绝不能落进程内执行"
    raw = fake_redis.lrange(rq.REDIS_SCAN_QUEUE_KEY, 0, -1)
    assert len(raw) == 1
    payload = json.loads(raw[0])
    assert payload["library_id"] == 7
    assert payload["trigger"] == "client"


@pytest.mark.parametrize("role", ["all", "stream"])
def test_cancel_ea_roles_go_redis(monkeypatch, fake_redis, role):
    _as_role(monkeypatch, role)
    scan_queue.enqueue(_lib(), trigger="node")
    assert scan_queue.cancel(7) == "canceled"
    assert fake_redis.lrange(rq.REDIS_SCAN_QUEUE_KEY, 0, -1) == []
    assert not fake_redis.sismember(rq.REDIS_SCAN_DEDUP_KEY, 7)


@pytest.mark.parametrize("role", ["all", "stream"])
def test_is_busy_ea_roles_read_redis_dedup(monkeypatch, fake_redis, role):
    _as_role(monkeypatch, role)
    assert scan_queue.is_busy(7) is False
    scan_queue.enqueue(_lib(), trigger="client")
    assert scan_queue.is_busy(7) is True


# ==================== 3. api 角色行为不变 ====================

def test_enqueue_api_role_unchanged(monkeypatch, fake_redis, local_spy):
    _as_role(monkeypatch, "api")
    result = scan_queue.enqueue(_lib(), trigger="manual")
    assert result["created"] is True
    assert result["task"]["via"] == "redis"
    assert local_spy == []


# ==================== 4. 执行者角色仍走进程内 ====================

@pytest.mark.parametrize("role", ["worker", ""])
def test_enqueue_executor_roles_stay_local(monkeypatch, fake_redis, local_spy, role):
    _as_role(monkeypatch, role)
    result = scan_queue.enqueue(_lib(), trigger="manual")
    assert result["task"]["via"] == "local-spy"
    assert len(local_spy) == 1
    assert fake_redis.lrange(rq.REDIS_SCAN_QUEUE_KEY, 0, -1) == []


# ==================== 5. Redis 不可用时回退（与 api 现行口径一致） ====================

def test_enqueue_bridge_role_falls_back_when_redis_down(monkeypatch, local_spy):
    monkeypatch.setattr(rq, "_redis", lambda: None)
    _as_role(monkeypatch, "all")
    result = scan_queue.enqueue(_lib(), trigger="client")
    assert result["task"]["via"] == "local-spy"
    assert len(local_spy) == 1
