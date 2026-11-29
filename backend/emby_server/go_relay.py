# -*- coding: utf-8 -*-
"""Go 中继灰度开关接线（后端迁移 Go 第 1 步后半段，2026-11-29）。

分工与边界（迁移定格纪律）：

- 鉴权/门禁只有一套：本模块不做任何鉴权。video_stream 的现行
  全链（get_play_user 验签/令牌 → 可见范围 → 订阅/转存门禁 →
  delivery_plan 选路）全部跑完、挂载腿上游 URL 与凭据头已经解析
  出来之后，才在本模块决定「这一次字节搬运交给谁」。
- 命中灰度 → 把上游 URL＋凭据头＋客户端 Range 按 aetrix-go
  cmd/relay 的内部契约（aetrix-go 仓 docs/go-migration/
  relay-spec.md 第 2 节）转交内网 Go 中继服务流式出字节；
  Go 侧传输失败（连不上/超时/池满，即响应头到达之前失败）→
  返回 None，调用方落回 Python 现行 serve_mount_relay_async，
  行为与开关关时逐字一致。响应头一旦到达，状态码与字节原样
  透传（错误形状已由对拍钉死与 Python 一致，不在此二次回落，
  避免双打上游）。
- 本步只接挂载腿：Drive 腿的 SA 池本体在 Go 侧第 6 步才落地
  （TokenSource 目前是静态占位），Drive 腿接线等第 6 步。

开关（SystemConfig 热读，store 60 秒 TTL；无行＝全关）：

- ``go_relay_enabled``：总开关，默认关。关＝一键全量回滚点。
- ``go_relay_percent``：按 (user_id, item_id) 稳定哈希分桶的
  百分比（0–100，默认 0）；同用户同条目恒落同一侧，便于对拍
  与排障。
- ``go_relay_allowlist_users`` / ``go_relay_allowlist_items``：
  逗号分隔的站内用户 id / 条目 id 白名单，命中即走 Go
  （优先于百分比）。
- ``go_relay_base_url``：Go 中继内网地址，默认
  ``http://aetrix-go-relay:18081``（同 compose 网络的服务名，
  端口不对外发布）。

热缓存口径（与 Go 侧规格补记一致）：灰度期 Go 中继用独立缓存
目录（RELAY_HOT_CACHE_DIR=/data/relay-hot-cache-go），不与
Python 的 /data/relay-hot-cache 共写——两边的代际/记账/淘汰
状态都是进程内的，共写会互相算错总账，且失效与写穿竞态可能
让已更换的文件读到旧分段；分段布局本身逐字节一致，第 7 步
单写者接管时可直接沿用任一目录。
"""
import hashlib
import logging
import urllib.parse

logger = logging.getLogger(__name__)

KEY_GO_RELAY_ENABLED = "go_relay_enabled"
KEY_GO_RELAY_PERCENT = "go_relay_percent"
KEY_GO_RELAY_ALLOWLIST_USERS = "go_relay_allowlist_users"
KEY_GO_RELAY_ALLOWLIST_ITEMS = "go_relay_allowlist_items"
KEY_GO_RELAY_BASE_URL = "go_relay_base_url"

GO_RELAY_PERCENT_DEFAULT = 0
GO_RELAY_BASE_URL_DEFAULT = "http://aetrix-go-relay:18081"

DESCRIPTIONS = {
    KEY_GO_RELAY_ENABLED: (
        "Go 中继灰度总开关（默认关；关=挂载腿字节搬运全部走 "
        "Python 现行中继，一键回滚点）"),
    KEY_GO_RELAY_PERCENT: (
        "Go 中继灰度比例（0–100，按用户+条目稳定分桶，默认 0）"),
    KEY_GO_RELAY_ALLOWLIST_USERS: (
        "Go 中继灰度用户白名单（逗号分隔的站内用户 id，命中即走 Go）"),
    KEY_GO_RELAY_ALLOWLIST_ITEMS: (
        "Go 中继灰度条目白名单（逗号分隔的条目 id，命中即走 Go）"),
    KEY_GO_RELAY_BASE_URL: (
        "Go 中继内网地址（默认 http://aetrix-go-relay:18081）"),
}

_FALSE_WORDS = ("0", "false", "no", "off")

#: Go 中继响应头透传名单（与 Python 挂载中继出流口径对齐：
#: streaming.serve_mount_relay_async 的 passthrough 集合）。
_PASSTHROUGH_HEADERS = (
    "Content-Range", "Accept-Ranges", "Content-Length",
    "Last-Modified", "ETag", "X-Accel-Buffering", "Retry-After",
    "X-Edge-Cache-Mode",
)


# ---------------------------------------------------------------------------
# 配置（SystemConfig 热读，fail-safe 回默认；无行＝全关）
# ---------------------------------------------------------------------------

def _raw_config(db, key):
    if db is None:
        return ""
    try:
        from backend.integrations import store
        return str(store.get_value(db, key, "") or "")
    except Exception:  # noqa: BLE001 — 配置读失败回默认关，不打挂播放
        return ""


def go_relay_enabled(db=None):
    """灰度总开关：未配行默认关；0/false/no/off 视为关。"""
    raw = _raw_config(db, KEY_GO_RELAY_ENABLED).strip().lower()
    if not raw:
        return False
    return raw not in _FALSE_WORDS


def go_relay_percent(db=None):
    """灰度比例（0–100）：未配/非法回默认 0，钳制 [0, 100]。"""
    raw = _raw_config(db, KEY_GO_RELAY_PERCENT).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return GO_RELAY_PERCENT_DEFAULT
    return max(0, min(100, value))


def _id_allowlist(db, key):
    """逗号分隔 id 白名单 → frozenset[int]；非法片段忽略。"""
    raw = _raw_config(db, key)
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(int(part))
        except ValueError:
            continue
    return frozenset(out)


def go_relay_base_url(db=None):
    """Go 中继内网地址：未配/空回默认服务名地址。"""
    raw = _raw_config(db, KEY_GO_RELAY_BASE_URL).strip()
    return raw or GO_RELAY_BASE_URL_DEFAULT


def _bucket(user_id, item_id):
    """(user_id, item_id) 稳定分桶 0–99：同用户同条目恒定。"""
    raw = f"{user_id}:{item_id}".encode("utf-8")
    return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100


def pick_go_relay(db=None, *, user_id=None, item_id=None):
    """本次挂载腿字节搬运是否交给 Go 中继。

    判定序：总开关关 → False；白名单（用户/条目任一命中）→
    True；其余按稳定分桶 < 比例。user_id/item_id 缺失时只认
    白名单外加比例 100 的全量档（分桶需要两个 id 都在）。
    """
    if not go_relay_enabled(db):
        return False
    if user_id is not None and user_id in _id_allowlist(
            db, KEY_GO_RELAY_ALLOWLIST_USERS):
        return True
    if item_id is not None and item_id in _id_allowlist(
            db, KEY_GO_RELAY_ALLOWLIST_ITEMS):
        return True
    pct = go_relay_percent(db)
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    if user_id is None or item_id is None:
        return False
    return _bucket(user_id, item_id) < pct


def go_relay_route(db=None, *, user_id=None, item_id=None):
    """热路径一站式判定：返回 (是否走 Go, base_url)。

    一次 run_db 内读完所有键；读失败一律 (False, 默认址)，
    等价于开关关。
    """
    try:
        return (pick_go_relay(db, user_id=user_id, item_id=item_id),
                go_relay_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_RELAY_BASE_URL_DEFAULT


def config_payload(db=None):
    """管理后台读取：当前值 + 默认值。"""
    return {
        "enabled": go_relay_enabled(db),
        "percent": go_relay_percent(db),
        "allowlist_users": sorted(
            _id_allowlist(db, KEY_GO_RELAY_ALLOWLIST_USERS)),
        "allowlist_items": sorted(
            _id_allowlist(db, KEY_GO_RELAY_ALLOWLIST_ITEMS)),
        "base_url": go_relay_base_url(db),
        "defaults": {
            "enabled": False,
            "percent": GO_RELAY_PERCENT_DEFAULT,
            "base_url": GO_RELAY_BASE_URL_DEFAULT,
        },
    }


def write_config(db, *, enabled: bool, percent: int,
                 allowlist_users=(), allowlist_items=(),
                 base_url: str = "") -> dict:
    """管理后台写入：走 config_service 的 go_relay 家族校验
    （比例越界抛 ValueError，端点转 400），保存即生效。"""
    from backend import config_service

    values = {
        KEY_GO_RELAY_ENABLED: "true" if enabled else "false",
        KEY_GO_RELAY_PERCENT: str(int(percent)),
        KEY_GO_RELAY_ALLOWLIST_USERS: ",".join(
            str(int(x)) for x in allowlist_users),
        KEY_GO_RELAY_ALLOWLIST_ITEMS: ",".join(
            str(int(x)) for x in allowlist_items),
        KEY_GO_RELAY_BASE_URL: str(base_url or ""),
    }
    config_service.save_config(db, values, schema="go_relay",
                               descriptions=DESCRIPTIONS)
    return config_payload(db)


# ---------------------------------------------------------------------------
# 出流（把已解析的挂载腿请求转交 Go 中继；传输失败回 None 回落）
# ---------------------------------------------------------------------------

_GO_RELAY_CLIENTS = {}


def _go_relay_client():
    """到 Go 中继的共享客户端（按 event loop 一份，口径同
    streaming._mount_relay_client）。connect/pool 超时压短：
    内网服务连不上要立刻失败、好让调用方回落 Python 中继。"""
    import asyncio

    import httpx

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # 无运行中 loop：按次创建，调用方自负关闭
        loop = None
    if loop is not None:
        for _dead in [l for l in _GO_RELAY_CLIENTS if l.is_closed()]:
            _GO_RELAY_CLIENTS.pop(_dead, None)
        client = _GO_RELAY_CLIENTS.get(loop)
        if client is not None and not client.is_closed:
            return client
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=3.0, read=30.0, write=30.0,
                              pool=3.0),
        limits=httpx.Limits(max_connections=32,
                            max_keepalive_connections=16,
                            keepalive_expiry=30.0),
        follow_redirects=False,
    )
    if loop is not None:
        _GO_RELAY_CLIENTS[loop] = client
    return client


async def serve_go_mount_relay(request, upstream_url, headers,
                               media_type="video/mp4",
                               hot_identity=None, *, base_url=None):
    """把一次挂载腿出流转交 Go 中继，返回 StreamingResponse。

    契约（aetrix-go relay-spec 第 2 节）：GET {base}/relay/mount
    带 u/identity/media_type 查询参数；客户端 Range 原样带上；
    上游凭据头逐个转 ``X-Relay-Fwd-<头名>``（值 URL 转义）；
    ``X-Pickcode`` 以同名头传（Go 侧剔除不转发、只用失效钩子）。

    失败口径：响应头到达前的任何传输失败（连不上/超时/池满）
    → 返回 None，调用方落回 Python 中继；响应头到达后状态码与
    字节原样透传，流中途断开只结束本流（与 Python 中继同口径）。
    """
    import httpx
    from starlette.responses import StreamingResponse

    base = (base_url or GO_RELAY_BASE_URL_DEFAULT).rstrip("/")
    params = {"u": upstream_url, "media_type": media_type}
    if hot_identity:
        params["identity"] = hot_identity
    url = base + "/relay/mount?" + urllib.parse.urlencode(params)
    fwd = {}
    range_header = request.headers.get("range")
    if range_header:
        fwd["Range"] = range_header
    for name, value in (headers or {}).items():
        if name.lower() == "x-pickcode":
            fwd["X-Pickcode"] = str(value)
        else:
            fwd[f"X-Relay-Fwd-{name}"] = urllib.parse.quote(
                str(value), safe="")
    client = _go_relay_client()
    try:
        req = client.build_request("GET", url, headers=fwd)
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        logger.warning(
            "go_relay outcome=fallback reason=transport url=%s: %s",
            upstream_url.split("?")[0], type(exc).__name__)
        return None
    passthrough = {}
    for name in _PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value
    content_type = resp.headers.get("content-type") or media_type

    async def _body():
        try:
            async for chunk in resp.aiter_bytes(1024 * 1024):
                yield chunk
        except httpx.TransportError as exc:
            # 响应头已发出：与 Python 中继同口径，只结束本流。
            logger.warning(
                "go_relay outcome=stream_aborted url=%s: %s",
                upstream_url.split("?")[0], type(exc).__name__)
        finally:
            try:
                await resp.aclose()
            except Exception:  # noqa: BLE001 — 关响应失败不外抛
                pass

    logger.info(
        "go_relay outcome=hit status=%s identity=%s url=%s",
        resp.status_code, hot_identity or "-",
        upstream_url.split("?")[0])
    return StreamingResponse(
        _body(), status_code=resp.status_code,
        headers=passthrough, media_type=content_type)
