"""插件化批 2·求片解耦专项（design-4 S8/S12/S13/S14/S15）。

钉住点：
1. S8 凭据单点：mp_episode_fill 源码不许再出现两件凭据键字面；
   配置解析/客户端实现归 backend.mp_manual；工人经
   missing_credential 判定（先 token 后地址、未配时工厂零调用
   由 test_mp_episode_fill 存量用例钉住）。
2. S8 门面等价：ctx.core.mp_manual 三方法与 MpClient 直调结果
   一致；凭据未配时 MpError 响亮失败。
3. 状态感知：registry.plugin_face_enabled——无行恒开（批 3 登记
   前的存量兼容）、有行看 status、异常放行。
4. S13/S15/S12 消费面接线：home_summary 求片格、想看商店面、
   TG 求片命令/求片榜、proactive 到货联动——插件禁用时各自
   归零/断流/回停用文案，无行时行为与解耦前一致。
5. S14 预备：自愈对求片键「键在位才注册」（不在位不补种、在位
   不动）；经济设置 GET 对不在位求片键不展示、在位逐字返回，
   PUT 仍可建行。
6. 额度口径不变：media_seek 本体未动由存量 test_media_seek 全套
   钉住；本文件只断言 home_summary 启用态额度来自 media_seek。
"""

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import config_service, models
from backend.emby_server import models as em
from backend.plugins import registry

SEEK_PID = registry.SEEK_CENTER_PLUGIN_ID


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        registry.invalidate_status_cache()


@pytest.fixture(autouse=True)
def _fresh_status_cache():
    registry.invalidate_status_cache()
    yield
    registry.invalidate_status_cache()


def _user(db, name="alice", telegram_id=None):
    user = models.WebUser(
        username=name, password_hash="x", is_active=True,
        telegram_id=telegram_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _plugin_row(db, status, pid=SEEK_PID):
    db.add(models.PluginRegistry(
        id=pid, name=pid, version="0", status=status,
        runtime="inprocess", signature_status="builtin",
        source="builtin", manifest_json="{}", config_json="{}",
    ))
    db.commit()
    registry.invalidate_status_cache()


def _save_mp_cfg(db, **values):
    config_service.save_config(db, values, schema="mp_episode_fill")
    db.commit()


# ---------------------------------------------------------------------------
# 1. S8 凭据读取单点（源码守卫）
# ---------------------------------------------------------------------------

def test_mp_episode_fill_source_has_no_credential_keys():
    import inspect

    from backend.emby_server import mp_episode_fill

    src = inspect.getsource(mp_episode_fill)
    assert "mp_download_base" not in src
    assert "mp_download_token" not in src


def test_mp_manual_owns_credential_keys_and_payload(db):
    from backend import mp_manual

    assert mp_manual.MP_FILL_CONFIG_DEFAULTS["mp_download_base"] == ""
    assert mp_manual.MP_FILL_CONFIG_DEFAULTS["mp_download_token"] == ""
    payload = mp_manual.mp_fill_config_payload(db)
    assert payload["mp_episode_fill_enabled"] is False
    assert payload["mp_episode_fill_daily_cap"] == 10


def test_missing_credential_order_token_then_base():
    from backend import mp_manual

    assert mp_manual.missing_credential({}) == "token"
    assert mp_manual.missing_credential(
        {"mp_download_token": "tok"}) == "base"
    assert mp_manual.missing_credential(
        {"mp_download_token": "tok", "mp_download_base": "http://x"}
    ) is None
    assert mp_manual.credentials_configured(
        {"mp_download_token": "tok", "mp_download_base": "http://x"})
    assert not mp_manual.credentials_configured({})


def test_client_from_config_uses_cfg_values():
    from backend import mp_manual

    client = mp_manual.client_from_config({
        "mp_download_base": "http://mp.test:4500/",
        "mp_download_token": "tok-abc",
    })
    assert client._base == "http://mp.test:4500"
    assert client._token == "tok-abc"


# ---------------------------------------------------------------------------
# 2. S8 门面调用等价（core.mp_manual 与 MpClient 直调一致）
# ---------------------------------------------------------------------------

def _mp_handler(request):
    if request.url.path.startswith("/api/v1/media/"):
        return httpx.Response(200, json={
            "success": True,
            "data": {"tmdb_id": 34000, "title": "逃亡者PLAN B",
                     "year": "2010"},
        })
    if request.url.path == "/api/v1/search/title":
        return httpx.Response(200, json={
            "success": True,
            "data": [{"torrent_info": {"title": "X S01E01"}}],
        })
    if request.url.path == "/api/v1/download/":
        return httpx.Response(200, json={
            "success": True, "data": {"download_id": "dl-42"}})
    return httpx.Response(404, json={"success": False})


def test_core_mp_manual_matches_direct_client(db, monkeypatch):
    from backend import mp_manual
    from backend.plugins.core_api import CoreFacade

    _save_mp_cfg(db, mp_download_base="http://mp.test:4500",
                 mp_download_token="tok-abc")
    http = httpx.Client(transport=httpx.MockTransport(_mp_handler))
    direct = mp_manual.MpClient(
        "http://mp.test:4500", "tok-abc", http=http)
    monkeypatch.setattr(
        mp_manual, "client_from_config", lambda cfg: direct)

    core = CoreFacade(SEEK_PID)
    assert core.mp_manual.media(db, 34000) == direct.get_media(34000)
    assert core.mp_manual.search_title(db, "逃亡者") == \
        direct.search_title("逃亡者")
    assert core.mp_manual.start_download(db, {"m": 1}, {"t": 2}) == \
        direct.start_download({"m": 1}, {"t": 2}) == "dl-42"


def test_core_mp_manual_unconfigured_raises_mp_error(db):
    from backend import mp_manual
    from backend.plugins.core_api import CoreFacade

    core = CoreFacade(SEEK_PID)
    with pytest.raises(mp_manual.MpError):
        core.mp_manual.media(db, 1)
    with pytest.raises(mp_manual.MpError):
        core.mp_manual.search_title(db, "片名")
    with pytest.raises(mp_manual.MpError):
        core.mp_manual.start_download(db, {}, {})


def test_mp_manual_service_raises_before_any_http(db):
    # 只配 token 不配地址：门面供函数必须先判凭据、响亮失败，
    # 不许把空地址客户端放出去碰网络。
    from backend import mp_manual

    _save_mp_cfg(db, mp_download_token="tok-abc")
    with pytest.raises(mp_manual.MpError):
        mp_manual.media(db, 1)


# ---------------------------------------------------------------------------
# 3. 状态感知判据 plugin_face_enabled
# ---------------------------------------------------------------------------

def test_face_enabled_no_row_is_on(db):
    assert registry.plugin_face_enabled(db, SEEK_PID) is True
    # 对照：is_enabled 对未登记 id 是关——消费面不许用错判据
    assert registry.is_enabled(db, SEEK_PID) is False


def test_face_enabled_follows_row_status(db):
    _plugin_row(db, registry.STATUS_ENABLED)
    assert registry.plugin_face_enabled(db, SEEK_PID) is True
    row = registry.get_row(db, SEEK_PID)
    for status in (registry.STATUS_DISABLED, registry.STATUS_UNINSTALLED,
                   registry.STATUS_ERROR):
        row.status = status
        db.commit()
        registry.invalidate_status_cache()
        assert registry.plugin_face_enabled(db, SEEK_PID) is False, status


def test_face_enabled_broken_db_fails_open():
    class _Boom:
        def query(self, *args, **kwargs):
            raise RuntimeError("db down")

    assert registry.plugin_face_enabled(_Boom(), SEEK_PID) is True


# ---------------------------------------------------------------------------
# 4a. S13 home_summary 求片格
# ---------------------------------------------------------------------------

def test_home_media_seek_zeroed_when_plugin_disabled(db):
    from backend.api import home_summary

    user = _user(db)
    db.add(models.MovieRequest(
        user_id=user.id, movie_name="某片", status="pending",
        vote_count=1))
    db.commit()

    on = home_summary._media_seek(db, user)
    assert len(on["requests"]) == 1
    # 额度来自 media_seek 核心口径（默认日限 5），不是消费面自算
    assert on["quota"]["daily_limit"] == 5
    assert on["quota"]["used_today"] == 1

    _plugin_row(db, registry.STATUS_DISABLED)
    off = home_summary._media_seek(db, user)
    assert off == {"requests": [], "quota": {
        "used_today": 0, "daily_limit": 0, "remaining": 0}}


# ---------------------------------------------------------------------------
# 4b. S15 想看商店面
# ---------------------------------------------------------------------------

def test_store_face_gate(db, monkeypatch):
    from backend.api import store_requests

    monkeypatch.setenv("STORE_ENABLED", "1")
    # 无行：与解耦前一致，总闸开即放行
    store_requests.require_store_face_enabled(db)
    # 插件禁用：总闸开着也 404 断流，文案与总闸关闭一致
    _plugin_row(db, registry.STATUS_DISABLED)
    with pytest.raises(HTTPException) as exc:
        store_requests.require_store_face_enabled(db)
    assert exc.value.status_code == 404
    assert exc.value.detail == store_requests.STORE_DISABLED_DETAIL


def test_store_face_gate_master_switch_still_rules(db, monkeypatch):
    from backend.api import store_requests

    monkeypatch.delenv("STORE_ENABLED", raising=False)
    with pytest.raises(HTTPException) as exc:
        store_requests.require_store_face_enabled(db)
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# 4c. S12 TG 求片命令 / 求片榜 / 到货联动
# ---------------------------------------------------------------------------

def test_tg_request_and_board_when_plugin_disabled(db, monkeypatch):
    from backend.tg_bot import features

    user = _user(db, telegram_id=555)
    monkeypatch.setattr(
        features, "_create_media_seek_sync",
        lambda db_, user_, name, request: 4242)
    monkeypatch.setattr(
        features, "_notify_staff_about_request",
        lambda *args, **kwargs: None)
    tg_user = {"id": 555}

    on = features.handle_request(db, tg_user, 1, "想看的片")
    assert "已停用" not in on
    assert "4242" in on

    _plugin_row(db, registry.STATUS_DISABLED)
    off = features.handle_request(db, tg_user, 1, "想看的片")
    assert off == "⛔ 求片功能已停用。"
    board = features.handle_request_board(db, tg_user, 1, "")
    assert "已停用" in board


def test_proactive_arrival_sync_gated_by_seek_face(db):
    from backend.tg_bot import proactive

    user = _user(db)
    library = em.Library(guid="lib-b2", name="库")
    db.add(library)
    db.commit()
    item = em.MediaItem(
        guid="item-b2", library_id=library.id, item_type="movie",
        name="到货片", tmdb_id="777001", file_path="/media/777001.mkv")
    db.add(item)
    row = models.MovieRequest(
        user_id=user.id, movie_name="到货片", tmdb_id="777001",
        status="approved", vote_count=1)
    db.add(row)
    db.commit()

    _plugin_row(db, registry.STATUS_DISABLED)
    assert proactive.sync_arrived_requests(db) == 0
    db.refresh(row)
    assert row.status == "approved"

    row2_status = registry.get_row(db, SEEK_PID)
    row2_status.status = registry.STATUS_ENABLED
    db.commit()
    registry.invalidate_status_cache()
    assert proactive.sync_arrived_requests(db) == 1
    db.refresh(row)
    assert row.status == "completed"


# ---------------------------------------------------------------------------
# 5. S14 预备：键在位才注册
# ---------------------------------------------------------------------------

def test_self_heal_does_not_seed_absent_seek_keys(db):
    from backend import config_self_heal

    healed = config_self_heal.heal_system_config(db)
    seek_keys = config_self_heal._seek_default_keys()
    assert seek_keys  # 清单非空，防过滤逻辑空转
    assert not (set(healed) & seek_keys)
    rows = {r.key for r in db.query(models.SystemConfig).all()}
    assert not (rows & seek_keys)
    # 其余键照旧补种（抽查一个非求片键在位）
    assert rows  # 自愈确实写了别的键


def test_self_heal_keeps_present_seek_key_untouched(db):
    from backend import config_self_heal

    db.add(models.SystemConfig(
        key="media_seek_daily_limit", value="9", description="管理员改的"))
    db.commit()
    healed = config_self_heal.heal_system_config(db)
    assert "media_seek_daily_limit" not in healed
    row = (db.query(models.SystemConfig)
           .filter(models.SystemConfig.key == "media_seek_daily_limit")
           .first())
    assert row.value == "9"


def test_economy_get_hides_absent_seek_keys_only(db):
    from backend.api import admin_economy

    out = admin_economy.economy_get_settings(
        current_admin=None, db=db)["settings"]
    for key in admin_economy.SEEK_SETTINGS_KEYS:
        assert key not in out, key
    # 非求片键照旧全量返回（含缺行回空串的既有口径）
    assert out["payment_gateway_url"] == ""

    db.add(models.SystemConfig(
        key="media_seek_daily_limit", value="7", description=""))
    db.commit()
    out = admin_economy.economy_get_settings(
        current_admin=None, db=db)["settings"]
    assert out["media_seek_daily_limit"] == "7"
    assert "media_seek_daily_vote_limit" not in out


def test_economy_put_still_creates_seek_row(db):
    from backend.api import admin_economy

    admin = _user(db, name="admin")
    admin.is_staff = True
    db.commit()
    admin_economy.economy_update_settings(
        admin_economy.EconomySettingsRequest(
            settings={"media_seek_daily_limit": "6"}),
        current_admin=admin, db=db)
    row = (db.query(models.SystemConfig)
           .filter(models.SystemConfig.key == "media_seek_daily_limit")
           .first())
    assert row is not None and row.value == "6"
    # 建行后即「在位」，GET 开始展示
    out = admin_economy.economy_get_settings(
        current_admin=admin, db=db)["settings"]
    assert out["media_seek_daily_limit"] == "6"
