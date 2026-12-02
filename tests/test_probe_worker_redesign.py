# -*- coding: utf-8 -*-
"""探测 worker 重构（v2.53）：抢单租约 / 回收 / 退避 / 超时整组杀 / 熔断 / 单体启动 / 排空。

生产事故：「探测 worker 启动了定时器，但实际探测没在跑，28.5 万条卡住，时不时卡死」。
复现与根因见 CHANGELOG 2.53.0 / 2.55.0；这里钉住修复后的每一条行为。
"""
import os
import shutil

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func

from backend.database import SessionLocal, init_db
from backend.emby_server import media_probe, probe_worker, proc_util, worker_registry
from backend.emby_server import models as em

init_db()

_ROOT = Path(__file__).resolve().parent.parent


def _guid():
    return uuid.uuid4().hex


@pytest.fixture(autouse=True, scope="module")
def _tables():
    """全量跑时前面的测试可能换了 SessionLocal 绑定的库（基线里 "no such table" 一族），
    这里对**当前**绑定建表，让本文件不受执行顺序影响。"""
    from backend.database import Base
    from backend import models as _base_models  # noqa: F401 — 注册全部模型
    db = SessionLocal()
    try:
        Base.metadata.create_all(bind=db.get_bind())
    finally:
        db.close()
    yield


@pytest.fixture()
def lib():
    db = SessionLocal()
    lib = em.Library(guid=_guid(), name=f"pw_{_guid()[:8]}", collection_type="mixed",
                     paths="/tmp/pw")
    db.add(lib)
    db.commit()
    db.refresh(lib)
    lib_id = lib.id
    db.close()
    yield lib_id
    db = SessionLocal()
    db.query(em.MediaItem).filter(em.MediaItem.library_id == lib_id).delete(
        synchronize_session=False)
    db.query(em.Library).filter(em.Library.id == lib_id).delete()
    db.commit()
    db.close()


def _add(db, lib_id, n=1, **kw):
    rows = []
    for _ in range(n):
        g = _guid()
        r = dict(guid=g, library_id=lib_id, name=f"i{g[:6]}", item_type="movie",
                 file_path=f"mount://8/m/{g}.mkv", probe_status="pending",
                 probe_priority=0, probe_attempts=0, date_added=datetime.now(),
                 size=10 ** 9)
        r.update(kw)
        if "{g}" in (r.get("file_path") or ""):
            r["file_path"] = r["file_path"].replace("{g}", g)
        rows.append(r)
    db.bulk_insert_mappings(em.MediaItem, rows)
    db.commit()
    return [i for (i,) in db.query(em.MediaItem.id).filter(
        em.MediaItem.guid.in_([r["guid"] for r in rows])).order_by(em.MediaItem.id).all()]


def _status(db, ids):
    db.expire_all()
    return {i: s for i, s in db.query(em.MediaItem.id, em.MediaItem.probe_status)
            .filter(em.MediaItem.id.in_(ids)).all()}


# ------------------------------------------------------------ 有上限的子进程
class TestBoundedRun:
    def test_timeout_kills_whole_process_group(self, tmp_path):
        """超时整组 SIGKILL：sh 包装下的孙进程也要死（旧 subprocess.run 只杀直接子进程）"""
        pidfile = tmp_path / "gc.pid"
        cmd = ["sh", "-c", f"sleep 30 & echo $! > {pidfile}; wait"]
        t0 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            proc_util.bounded_run(cmd, timeout=0.5)
        assert time.monotonic() - t0 < 0.5 + proc_util.KILL_GRACE_SEC + 1
        gc = int(pidfile.read_text().strip())
        time.sleep(0.2)
        alive = True
        try:
            os.kill(gc, 0)
            # 可能是僵尸（父进程已死、等 init 收）：读状态
            with open(f"/proc/{gc}/stat") as f:
                alive = f.read().split()[2] != "Z"
        except (ProcessLookupError, FileNotFoundError):
            alive = False
        assert not alive, "孙进程没有被整组杀掉"

    def test_deadline_caps_timeout(self):
        t0 = time.monotonic()
        with proc_util.deadline(0.5):
            with pytest.raises(subprocess.TimeoutExpired):
                proc_util.bounded_run(["sleep", "10"], timeout=30)
        assert time.monotonic() - t0 < 3

    def test_success_returns_output(self):
        out = proc_util.bounded_run([sys.executable, "-c", "print('hi')"], timeout=10)
        assert out.returncode == 0 and out.stdout.strip() == "hi"

    def test_timeout_counter(self):
        before = proc_util.timeout_count()
        with pytest.raises(subprocess.TimeoutExpired):
            proc_util.bounded_run(["sleep", "5"], timeout=0.2)
        assert proc_util.timeout_count() == before + 1

    def test_call_with_timeout_abandons_hung_call(self):
        ev = threading.Event()
        t0 = time.monotonic()
        with pytest.raises(proc_util.CallTimeout):
            proc_util.call_with_timeout(ev.wait, 0.3)
        assert time.monotonic() - t0 < 1.5
        ev.set()

    def test_call_with_timeout_propagates_errors(self):
        def boom():
            raise ValueError("x")
        with pytest.raises(ValueError):
            proc_util.call_with_timeout(boom, 2)


# ------------------------------------------------------------ 抢单 / 回收 / 退避
class TestClaimReclaim:
    def test_claim_sets_lease_and_orders(self, lib):
        db = SessionLocal()
        try:
            a, b = _add(db, lib, 2, item_type="episode")
            hi = _add(db, lib, 1, probe_priority=1000)[0]
            skip_series = _add(db, lib, 1, item_type="series")[0]
            future = _add(db, lib, 1, probe_next_retry_at=datetime.now() + timedelta(hours=1))[0]
            rows = probe_worker._claim_rows(db, 10, library_id=lib)
            ids = [r[0] for r in rows]
            assert ids == [hi, b, a], "优先级高先，同优先级新入库（id 大）先"
            st = _status(db, ids + [skip_series, future])
            assert all(st[i] == "probing" for i in ids)
            assert st[skip_series] == "pending" and st[future] == "pending"
            claimed_at = db.query(em.MediaItem.probe_claimed_at).filter(
                em.MediaItem.id == hi).scalar()
            assert claimed_at is not None
        finally:
            db.close()

    def test_claim_excludes_open_breaker_prefix(self, lib):
        db = SessionLocal()
        try:
            dead = _add(db, lib, 2, file_path="mount://7/x/{g}.mkv")
            ok = _add(db, lib, 2)
            rows = probe_worker._claim_rows(db, 10, library_id=lib,
                                            exclude_prefixes=("mount://7/",))
            assert sorted(r[0] for r in rows) == sorted(ok)
            assert set(_status(db, dead).values()) == {"pending"}
        finally:
            db.close()

    def test_reclaim_stale_only(self, lib):
        db = SessionLocal()
        try:
            old = _add(db, lib, 1, probe_status="probing",
                       probe_claimed_at=datetime.now() - timedelta(hours=1))[0]
            legacy = _add(db, lib, 1, probe_status="probing", probe_claimed_at=None)[0]
            fresh = _add(db, lib, 1, probe_status="probing", probe_claimed_at=datetime.now())[0]
            n = probe_worker.reclaim_stale(db, ttl_sec=600)
            assert n >= 2
            st = _status(db, [old, legacy, fresh])
            assert st[old] == "pending" and st[legacy] == "pending"
            assert st[fresh] == "probing", "租约未过期的不能被抢走"
            probe_worker.reclaim_stale(db, ttl_sec=None)
            assert _status(db, [fresh])[fresh] == "pending"
        finally:
            db.close()

    def test_release_does_not_count_attempt(self, lib):
        db = SessionLocal()
        try:
            i = _add(db, lib, 1, probe_status="probing", probe_attempts=1)[0]
            until = datetime.now() + timedelta(minutes=5)
            assert probe_worker._release([i], retry_at=until) == 1
            it = db.query(em.MediaItem).get(i)
            assert it.probe_status == "pending" and it.probe_attempts == 1
            assert it.probe_next_retry_at is not None
        finally:
            db.close()

    def test_backoff_then_permanent_fail_with_error(self, lib, monkeypatch):
        monkeypatch.setattr(media_probe, "PROBE_MAX_ATTEMPTS", 3)
        monkeypatch.setattr(media_probe, "PROBE_RETRY_BASE_SEC", 60)
        monkeypatch.setattr(media_probe, "PROBE_RETRY_MAX_SEC", 100)
        db = SessionLocal()
        try:
            i = _add(db, lib, 1, probe_status="probing", probe_claimed_at=datetime.now())[0]
            it = db.query(em.MediaItem).get(i)
            t0 = datetime.now()
            media_probe.mark_retry(db, it, "超时 A")
            assert it.probe_status == "pending" and it.probe_attempts == 1
            # 基数 60s ±20% 抖动 → [48, 72]，留执行耗时余量
            assert 45 <= (it.probe_next_retry_at - t0).total_seconds() <= 75
            assert it.probe_last_error == "超时 A" and it.probe_claimed_at is None
            media_probe.mark_retry(db, it, "超时 B")
            # 120s 被封顶到 100s，再 ×[0.8, 1.2] 抖动 → [80, 120]
            assert (it.probe_next_retry_at - t0).total_seconds() <= 125
            media_probe.mark_retry(db, it, "超时 C")
            assert it.probe_status == "failed"
            assert "超时 C" in (it.probe_last_error or "")
        finally:
            db.close()


# ------------------------------------------------------------ 整理
class TestTriage:
    def test_triage_normalizes_statuses(self, lib):
        db = SessionLocal()
        try:
            series = _add(db, lib, 1, item_type="series", file_path=None)[0]
            season = _add(db, lib, 1, item_type="season", file_path=None)[0]
            has_info = _add(db, lib, 1, video_codec="h264", duration_ticks=10 ** 10)[0]
            fn_codec_no_dur = _add(db, lib, 1, video_codec="h264", duration_ticks=0)[0]
            ep = _add(db, lib, 1, item_type="episode")[0]
            from backend.emby_server.soft_delete import include_deleted
            with include_deleted():
                deleted = _add(db, lib, 1, deleted_at=datetime.now())[0]
            null_missing = _add(db, lib, 1, probe_status=None)[0]
            failed = _add(db, lib, 1, probe_status="failed")[0]
            with include_deleted():
                probe_worker.triage(db, chunk=7)
                st = _status(db, [series, season, has_info, fn_codec_no_dur, ep, deleted,
                                  null_missing, failed])
            assert st[series] == "skipped" and st[season] == "skipped"
            assert st[deleted] == "skipped"
            assert st[has_info] == "done"
            assert st[fn_codec_no_dur] == "pending", "文件名解析出的 codec 没有时长，仍需探测"
            assert st[ep] == "pending"
            assert st[null_missing] == "pending"
            assert st[failed] == "failed", "终态不复活"
        finally:
            db.close()

    def test_triage_boosts_recently_played(self, lib):
        db = SessionLocal()
        try:
            i = _add(db, lib, 1, item_type="episode")[0]
            from backend import models as base_models
            u = base_models.WebUser(username=f"pw{_guid()[:8]}", password_hash="x",
                                    email=f"{_guid()[:8]}@x.io")
            db.add(u)
            db.commit()
            db.add(em.UserMediaData(user_id=u.id, item_id=i, last_played_at=datetime.now()))
            db.commit()
            probe_worker.triage(db)
            prio = db.query(em.MediaItem.probe_priority).filter(em.MediaItem.id == i).scalar()
            assert prio == probe_worker.RECENT_PLAY_PRIORITY
            db.query(em.UserMediaData).filter(em.UserMediaData.item_id == i).delete()
            db.query(base_models.WebUser).filter(base_models.WebUser.id == u.id).delete()
            db.commit()
        finally:
            db.close()


# ------------------------------------------------------------ 熔断
class TestBreaker:
    def test_trips_after_threshold_and_resets(self):
        b = probe_worker.MountBreaker(threshold=3, cooldown=0.3)
        assert b.allow("mount://7/")
        assert not b.record_timeout("mount://7/")
        assert not b.record_timeout("mount://7/")
        assert b.record_timeout("mount://7/")
        assert not b.allow("mount://7/")
        assert b.open_keys() == ["mount://7/"]
        assert b.allow("mount://8/"), "熔断只影响出问题的挂载"
        time.sleep(0.35)
        assert b.allow("mount://7/"), "冷却到期半开"
        # 半开后再超时：立刻再熔断，冷却翻倍
        assert b.record_timeout("mount://7/")
        assert 0.3 < b.open_until("mount://7/") - time.time() <= 0.61
        b.record_ok("mount://7/")
        assert b.snapshot()["mount://7/"]["consecutive_timeouts"] == 0

    def test_mount_key(self):
        assert probe_worker.mount_key("mount://12/a/b.mkv") == "mount://12/"
        assert probe_worker.mount_key("/mnt/mp/tv/x.mkv") == "/mnt/mp/"
        assert probe_worker.mount_key("https://h.example/x/y.mp4") == "https://h.example/"


# ------------------------------------------------------------ 单条目：超时不吃线程
def _ok_probe(*a, **k):
    return {"video_codec": "h264", "audio_codec": "aac", "width": 1920, "height": 1080,
            "duration_ticks": 72_000_000_000, "bitrate": 8_000_000}


class TestProcessItem:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(probe_worker, "PROBE_RESOLVE_TIMEOUT_SEC", 0.5)
        monkeypatch.setattr(probe_worker, "PROBE_ITEM_TIMEOUT_SEC", 0.5)
        monkeypatch.setattr(probe_worker, "breaker", probe_worker.MountBreaker(3, 60))
        monkeypatch.setattr(media_probe.persist_lib, "deserialize", lambda db, item: False)
        monkeypatch.setattr(media_probe.persist_lib, "serialize", lambda db, item: False)

    def _claim(self, db, lib):
        i = _add(db, lib, 1, probe_status="probing", probe_claimed_at=datetime.now())[0]
        return i

    def test_hung_resolve_times_out(self, lib, monkeypatch):
        ev = threading.Event()
        def _hung_resolve(db, it):
            ev.wait()
            return (None, None)
        monkeypatch.setattr(media_probe, "resolve_probe_input", _hung_resolve)
        db = SessionLocal()
        try:
            i = self._claim(db, lib)
            t0 = time.monotonic()
            assert probe_worker.process_item(i) == "timeout"
            assert time.monotonic() - t0 < 3
            it = db.query(em.MediaItem).get(i)
            assert it.probe_status == "pending" and it.probe_attempts == 1
            assert "超时" in it.probe_last_error
        finally:
            ev.set()
            db.close()

    def test_hung_ffprobe_times_out(self, lib, monkeypatch):
        ev = threading.Event()
        monkeypatch.setattr(media_probe, "resolve_probe_input",
                            lambda db, it: (("http://x/a.mkv", {}, 1, "mkv"), None))
        monkeypatch.setattr(media_probe, "probe_metadata", lambda *a, **k: ev.wait())
        db = SessionLocal()
        try:
            i = self._claim(db, lib)
            t0 = time.monotonic()
            assert probe_worker.process_item(i) == "timeout"
            assert time.monotonic() - t0 < 0.5 + proc_util.KILL_GRACE_SEC + 4
            assert probe_worker.breaker.snapshot()["mount://8/"]["consecutive_timeouts"] == 1
        finally:
            ev.set()
            db.close()

    @pytest.mark.skipif(shutil.which("ffprobe") is None,
                        reason="needs real ffprobe (L-045)")
    def test_headtail_sparse_hole_does_not_trip_breaker(self, lib, monkeypatch, tmp_path):
        """L-045 端到端：10GB REMUX 稀疏源走 process_item，修后应 ok 且熔断不动；
        修前头尾 ffprobe 在空洞里超时、撞上条目预算 -> timeout 且熔断 +1。"""
        from backend.emby_server import scanner
        monkeypatch.setattr(probe_worker, "PROBE_ITEM_TIMEOUT_SEC", 5.0)
        monkeypatch.setattr(scanner, "PROBE_FILE_TIMEOUT", 8.0)
        fixture = _ROOT / "tests" / "fixtures" / "l045_remux_head.mkv"
        data = fixture.read_bytes()
        total = 10 * 1024 * 1024 * 1024
        src = tmp_path / "remux.mkv"
        fd = os.open(src, os.O_CREAT | os.O_RDWR | os.O_TRUNC)
        try:
            os.ftruncate(fd, total)
            os.pwrite(fd, data, 0)
            os.pwrite(fd, data[-1024:], total - 1024)
        finally:
            os.close(fd)
        monkeypatch.setattr(media_probe, "resolve_probe_input",
                            lambda db, it: ((str(src), {}, total, "mkv"), None))
        db = SessionLocal()
        try:
            i = self._claim(db, lib)
            assert probe_worker.process_item(i) == "ok"
            assert probe_worker.breaker.snapshot() == {}
            it = db.query(em.MediaItem).get(i)
            assert it.probe_status == "done" and it.duration_ticks > 0
        finally:
            db.close()

    def test_success_writes_back(self, lib, monkeypatch):
        monkeypatch.setattr(media_probe, "resolve_probe_input",
                            lambda db, it: (("http://x/a.mkv", {}, 1, "mkv"), None))
        monkeypatch.setattr(media_probe, "probe_metadata", _ok_probe)
        db = SessionLocal()
        try:
            i = self._claim(db, lib)
            assert probe_worker.process_item(i) == "ok"
            it = db.query(em.MediaItem).get(i)
            assert it.probe_status == "done" and it.video_codec == "h264"
            assert it.duration_ticks > 0 and it.probe_claimed_at is None
        finally:
            db.close()

    def test_http_404_fails_permanently(self, lib, monkeypatch):
        monkeypatch.setattr(media_probe, "resolve_probe_input",
                            lambda db, it: (("http://x/a.mkv", {}, 1, "mkv"), None))
        monkeypatch.setattr(media_probe, "probe_metadata",
                            lambda *a, **k: {"_http_code": 404})
        db = SessionLocal()
        try:
            i = self._claim(db, lib)
            assert probe_worker.process_item(i) == "failed"
            assert db.query(em.MediaItem).get(i).probe_status == "failed"
        finally:
            db.close()


# ------------------------------------------------------------ 端到端：卡住的场景现在能排空
class TestDrain:
    def test_backlog_drains_despite_hanging_mount(self, lib, monkeypatch):
        """复现生产形态：单集 + 文件名 codec 电影 + 剧集骨架 + 一个挂死的挂载。

        旧实现：只抢 movie/series 缺 codec；挂死挂载吃光线程后每轮泄漏一批 probing。
        新实现：整理掉不可探的，按挂载熔断，健康挂载照常排空，无 probing 残留。
        """
        for k, v in {"PROBE_RESOLVE_TIMEOUT_SEC": 0.5, "PROBE_ITEM_TIMEOUT_SEC": 0.5,
                     "PROBE_MIN_INTERVAL_SEC": 0.0, "PROBE_IDLE_SLEEP_SEC": 0.2,
                     "PROBE_WORKERS": 4, "PROBE_REMOTE_CONCURRENCY": 4}.items():
            monkeypatch.setattr(probe_worker, k, v)
        monkeypatch.setattr(probe_worker, "breaker", probe_worker.MountBreaker(3, 600))
        monkeypatch.setattr(media_probe.persist_lib, "deserialize", lambda db, item: False)
        monkeypatch.setattr(media_probe.persist_lib, "serialize", lambda db, item: False)
        monkeypatch.setattr(probe_worker, "is_paused", lambda *a, **k: False)
        hang = threading.Event()
        calls = {"n": 0}

        def fake_resolve(db, item):
            return ((item.file_path.replace("mount://", "http://fake/"), {}, 1, "mkv"),
                    None)

        def fake_probe(path, headers=None, size=0, container=""):
            calls["n"] += 1
            if "/7/" in path:
                hang.wait()
            return _ok_probe()

        monkeypatch.setattr(media_probe, "resolve_probe_input", fake_resolve)
        monkeypatch.setattr(media_probe, "probe_metadata", fake_probe)
        db = SessionLocal()
        try:
            eps = _add(db, lib, 300, item_type="episode", file_path="mount://8/tv/{g}.mkv")
            fn_movies = _add(db, lib, 100, video_codec="h264", duration_ticks=0)
            series = _add(db, lib, 30, item_type="series", file_path=None)
            dead = _add(db, lib, 20, file_path="mount://7/d/{g}.mkv", probe_priority=100)
            healthy = eps + fn_movies
            probe_worker.start()
            # triage 必须有调度入口：PR #416 删除 preprobe 时把它删成了死代码（只剩定义、
            # 没有任何调用点），这里钉住 start() 真的注册了整理线程。
            assert "probe_triage" in worker_registry.snapshot(), "triage 调度未注册"
            # xdist 并行时 4 个 worker 共抢跑道 CPU，排空变慢：串行 60 秒
            # 够，并行放宽到 180 秒（只放宽等待预算，不断言、不减量——
            # #62 三轮 CI 实证：并行下 60 秒整整耗尽、只剩 1 条未排空）。
            drain_budget = 180 if os.environ.get("PYTEST_XDIST_WORKER") else 60
            deadline = time.monotonic() + drain_budget
            while time.monotonic() < deadline:
                left = db.query(func.count(em.MediaItem.id)).filter(
                    em.MediaItem.id.in_(healthy),
                    em.MediaItem.probe_status != "done").scalar()
                db.rollback()
                if left == 0:
                    break
                time.sleep(0.5)
            probe_worker.stop()
            st = _status(db, healthy + series + dead)
            assert all(st[i] == "done" for i in healthy), \
                f"健康挂载未排空: {sum(1 for i in healthy if st[i] != 'done')} 条"
            assert all(st[i] == "skipped" for i in series)
            assert all(st[i] in ("pending", "failed") for i in dead), "挂死挂载不能留 probing"
            assert "mount://7/" in probe_worker.breaker.snapshot()
            # 熔断后挂死挂载最多被尝试 阈值 + 并发 次左右，不会被反复撞
            dead_calls = db.query(func.sum(em.MediaItem.probe_attempts)).filter(
                em.MediaItem.id.in_(dead)).scalar() or 0
            assert dead_calls <= 3 + 4
            assert not any(s == "probing" for s in st.values())
        finally:
            hang.set()
            probe_worker.stop()
            db.close()


# ------------------------------------------------------------ 启动：单体 + worker 同一入口，死了能重启
class TestStartup:
    def test_monolith_lifespan_starts_probe_worker(self):
        """M11：main.py 的单体分支必须启动探测 worker（以前只有 worker.py 起它）

        插件一期收编后口径：启动清单合一到 background_tasks 注册表，
        单体与 worker 共用同一份——钉住注册表里有 probe_worker.start()，
        main.py 在非 api 角色门内委托注册表，worker.py 同样委托注册表。"""
        src = (_ROOT / "backend" / "main.py").read_text(encoding="utf-8")
        seg = src[src.index("async def lifespan"):src.index("yield")]
        assert 'start_background_tasks("monolith"' in seg
        assert "if not _is_api_role:" in seg[:seg.index(
            'start_background_tasks("monolith"')]
        reg = (_ROOT / "backend" / "background_tasks.py").read_text(
            encoding="utf-8")
        assert "probe_worker.start()" in reg
        wsrc = (_ROOT / "backend" / "worker.py").read_text(encoding="utf-8")
        assert "start_background_tasks(" in wsrc and '"worker"' in wsrc

    def test_start_registers_and_supervisor_restarts(self, monkeypatch):
        monkeypatch.setattr(probe_worker, "is_paused", lambda *a, **k: True)
        try:
            assert probe_worker.start() is True
            assert probe_worker.start() is True  # 幂等
            snap = worker_registry.snapshot()
            assert snap["probe_dispatcher"]["alive"]
            assert snap["probe_triage"]["alive"]
            # 先停掉后台监督循环：它每 30 秒也会调 supervise_once()，且是
            # 模块全局常驻线程（全量套件里前面用例起过后一直活着）。若它
            # 的 tick 恰好落在下面手动制造的死亡窗口内，同一线程会被重启
            # 两次、restarts 变成 2——全量冒烟 #1310 与 #601 的 CI 正是
            # 这么红的（restarts==2）。停掉后，本用例内 supervise_once()
            # 是唯一重启者，restarts==1 是确定性的；start() 会按需重建
            # 监督线程（ensure_supervisor 幂等），别的用例不受影响。
            worker_registry.stop_supervisor()
            # 模拟线程静默死亡：_stop_event 是 dispatcher 与 triage 共用的
            # 停止信号（两循环都以它为退出条件），所以两线程都会死；
            # 必须把两线程都 join 到已退出再跑监督，否则监督结果取决于
            # triage 线程是否刚好被调度到退出——原用例只 join dispatcher，
            # triage 活着时监督只回 dispatcher、退出了就回两项，全量
            # 冒烟（#1310）正是以后一种时序红的，不是监督本身坏了。
            # start() 本就把两线程都登记且都带 restart 回调（见
            # probe_worker._spawn_dispatcher/_spawn_triage），监督理应
            # 把两项都重启回来，这里钉住两项、不是只钉 dispatcher。
            probe_worker._stop_event.set()
            probe_worker._wake.set()
            probe_worker._dispatcher_thread.join(5)
            probe_worker._triage_thread.join(5)
            assert worker_registry.snapshot()["probe_dispatcher"]["status"] == "crashed"
            assert worker_registry.snapshot()["probe_triage"]["status"] == "crashed"
            probe_worker._stop_event.clear()
            assert worker_registry.supervise_once() == ["probe_dispatcher", "probe_triage"]
            assert probe_worker._dispatcher_thread.is_alive()
            assert probe_worker._triage_thread.is_alive()
            assert worker_registry.snapshot()["probe_dispatcher"]["restarts"] == 1
            assert worker_registry.snapshot()["probe_triage"]["restarts"] == 1
        finally:
            probe_worker.stop()

    def test_stop_releases_buffer_and_status_snapshot(self, lib):
        db = SessionLocal()
        try:
            _add(db, lib, 3, probe_status="probing", probe_claimed_at=None)
            snap = probe_worker.status_snapshot(db)
            assert snap["stale_probing"] >= 3
            assert "counts" in snap and "pending_ready" in snap
            out = probe_worker.reset(db, "stuck")
            assert out["stuck"] >= 3
            with pytest.raises(ValueError):
                probe_worker.reset(db, "nope")
        finally:
            db.close()

    def test_pause_resume_roundtrip(self):
        db = SessionLocal()
        try:
            assert probe_worker.set_paused(db, True) is True
            assert probe_worker.is_paused(db) is True
            assert probe_worker.set_paused(db, False) is False
            assert probe_worker.is_paused(db) is False
        finally:
            db.close()


# ------------------------------------------------------------ 提速：并发默认值与同挂载并发上限（2026-11-11）
class TestProbeThroughput:
    def test_concurrency_defaults(self):
        """生产实测（2026-11-11）：pending 8.9 万条里 99.8% 在同一个远程挂载
        （mount://4 paul）上，绑定约束是「每挂载远程并发 2」而不是总线程数：
        速率 175 条/分钟 ≈ 2 并发 × 单条 ~0.69s。默认值钉为总并发 6 / 远程每
        挂载 4（仍可 env 覆盖、硬顶 16 不变）；子进程里清掉 PROBE_* env 读真默认。
        """
        env = {k: v for k, v in os.environ.items() if not k.startswith("PROBE_")}
        code = ("from backend.emby_server import probe_worker as pw;"
                "print(pw.PROBE_WORKERS, pw.PROBE_REMOTE_CONCURRENCY)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, cwd=str(_ROOT), env=env, timeout=180)
        assert out.returncode == 0, out.stderr[-2000:]
        workers, remote = (int(x) for x in out.stdout.split())
        assert (workers, remote) == (6, 4)

    def test_same_mount_concurrency_reaches_default_cap(self, lib, monkeypatch):
        """6 条同挂载待探条目：在默认配置下应有 4 条同时在探（旧默认 2），
        且绝不超过每挂载上限（第 5、6 条留在缓冲里等槽位）。

         hermetic 说明（2026-11-12 #59 第三轮冒烟复现）：第二轮的修法（计数按
        path 过滤、6 条给最高优先级 1000、启动前停 worker 清缓存）没打中 CI
        失败形态——本地定向复现实证：12 条同优先级残留待探条目也抢不走本用例
        的槽位（peak 仍为 4），所以「残留条目占池」不是根因。实测能把 peak
        压到 2 的是调度器本身的状态：有播放时 eff=1（peak=1）、PROBE_WORKERS
        =2（peak=2）、PROBE_REMOTE_CONCURRENCY=2（peak=2），以及跑在本用例
        start() 之前的旧调度器（线程池大小与 in_flight 都是创建时快照的旧值，
        start() 在旧线程还活着时会直接返回 True、不建新调度器）。本用例只测
        「无播放时的默认上限 4」，所以必须把测量钉在全新调度器上：关掉播放
        影响、确认旧调度线程真的死了、确认 start() 真建了新调度线程；否则
        失败信息里必须带齐当时的 eff/播放/常量/线程身份，不然下一轮还是猜。
        播放时降并发由 test_probe_chain4.py 另行钉住。
        """
        for k, v in {"PROBE_MIN_INTERVAL_SEC": 0.0,
                     "PROBE_IDLE_SLEEP_SEC": 0.2}.items():
            monkeypatch.setattr(probe_worker, k, v)
        monkeypatch.setattr(probe_worker, "breaker", probe_worker.MountBreaker(3, 600))
        monkeypatch.setattr(media_probe.persist_lib, "deserialize", lambda db, item: False)
        monkeypatch.setattr(media_probe.persist_lib, "serialize", lambda db, item: False)
        monkeypatch.setattr(probe_worker, "is_paused", lambda *a, **k: False)
        # 只测无播放默认上限：共享库里别的测试可能残留未结束的播放会话，
        # has_active_playback() 为真会把 eff 压到 1（peak=1），与本用例无关。
        monkeypatch.setattr(probe_worker, "has_active_playback", lambda *a, **k: False)

        release = threading.Event()
        lock = threading.Lock()
        state = {"started": 0, "cur": 0, "peak": 0}

        def fake_resolve(db, item):
            return ((item.file_path, {}, 1, "mkv"), None)

        def fake_probe(path, headers=None, size=0, container=""):
            # 只计数本用例自己的 6 条：残留条目也走这个 fake_probe，但不占
            # 本用例的计数、也不在 release 上挂 30 秒（立刻返回放行池线程）。
            if path not in paths:
                return _ok_probe()
            with lock:
                state["started"] += 1
                state["cur"] += 1
                state["peak"] = max(state["peak"], state["cur"])
            release.wait(timeout=30)
            with lock:
                state["cur"] -= 1
            return _ok_probe()

        monkeypatch.setattr(media_probe, "resolve_probe_input", fake_resolve)
        monkeypatch.setattr(media_probe, "probe_metadata", fake_probe)
        db = SessionLocal()
        try:
            # 最高优先级先被抢；启动前停掉前面用例残留的 worker 并清掉影响
            # 准入判定的进程内缓存（挂载远近 / 播放状态），避免跑在旧调度器上。
            # start() 在旧调度线程还活着时会直接返回 True、不建新调度器，
            # 而旧调度器的线程池大小/in_flight 是创建时快照的旧值——必须先
            # 确认旧线程真的死了、再确认 start() 真建了新线程，否则测量值
            # 反映的是旧调度器的状态，不是默认上限。
            old_dispatcher = probe_worker._dispatcher_thread
            probe_worker.stop()
            _stop_deadline = time.monotonic() + 10
            while (old_dispatcher is not None and old_dispatcher.is_alive()
                   and time.monotonic() < _stop_deadline):
                time.sleep(0.1)
            assert old_dispatcher is None or not old_dispatcher.is_alive(), (
                "旧调度线程 10 秒还没停，start() 会早退、测到的是旧调度器")
            probe_worker._remote_cache.clear()
            probe_worker._playback_cache.update({"value": False, "at": 0.0})
            ids = _add(db, lib, 6, file_path="mount://9/t/{g}.mkv",
                       probe_priority=1000)
            paths = {fp for (fp,) in db.query(em.MediaItem.file_path).filter(
                em.MediaItem.id.in_(ids)).all()}
            assert probe_worker.start() is True
            new_dispatcher = probe_worker._dispatcher_thread
            assert new_dispatcher is not None and new_dispatcher.is_alive(), (
                "start() 后没有活着的调度线程")
            assert new_dispatcher is not old_dispatcher, (
                "start() 早退：仍在跑旧调度线程，新调度器没建起来")
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and state["started"] < 4:
                time.sleep(0.2)
            # 再等一拍：第 5 条若要越限会在这期间启动
            time.sleep(1.0)
            assert state["started"] == 4, (
                f"同挂载同时在探应为 4，实际 {state['started']}（peak={state['peak']}）; "
                f"workers={probe_worker.PROBE_WORKERS} "
                f"remote={probe_worker.PROBE_REMOTE_CONCURRENCY} "
                f"dispatcher_alive={new_dispatcher.is_alive()} "
                f"status={_status(db, ids)}")
            assert state["peak"] == 4, (
                f"同挂载峰值在探应为 4，实际 {state['peak']}（started={state['started']}）; "
                f"status={_status(db, ids)}")
            release.set()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                st = _status(db, ids)
                if all(s == "done" for s in st.values()):
                    break
                time.sleep(0.3)
            probe_worker.stop()
            st = _status(db, ids)
            assert all(s == "done" for s in st.values()), st
            assert state["peak"] == 4, "全程峰值并发不得超过每挂载上限 4"
        finally:
            release.set()
            probe_worker.stop()
            db.close()
