# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（后端迁移 Go 第 5 步灰度接线 G2，2026-12-02）。

分工与边界（迁移定格纪律，与第 1 步 go_relay、第 2 步 go_readapi
同一套 ops 形态）：

- 鉴权/门禁只有一套：本模块不做任何鉴权。目标端点的现行全链
  （``get_emby_user`` 依赖：令牌校验＋令牌 touch＋设备活跃刷新）
  全部在 FastAPI 依赖层跑完之后，handler 第一行才在本模块决定
  「这一次响应由谁组装」。无鉴权端点（System/Info/Public 等）
  本就没有依赖，拦截点即 handler 第一行。
- 命中灰度 → 把原始请求（路径＋原始 query＋鉴权头＋条件头＋
  转发头）按原样转交内网 Go proto 服务（aetrix-go 仓
  ``cmd/proto``，行为规格 docs/go-migration/protocol-spec.md，
  对拍全清后才接线），响应状态码/头/体原样回传。
- Go 侧传输失败（连不上/超时）或 5xx → 返回 None，调用方落回
  Python 现行本地组装，行为与开关关时逐字一致；错误绝不直接
  抛给用户。4xx 是 Go 按对拍口径给出的权威错误（形状与 Python
  逐字一致），原样透传、不回落（回落只会再算一遍同样的错）。
- HEAD 不做特殊处理：与 Go 侧 DV-37 口径一致——按方法原样
  转发/回落，GET 路由的 HEAD 由 Go 回 405 并作为 4xx 权威透传，
  本模块不另起 HEAD 口径。

本片（G2）只接两片，其余五片（writes/session/playback/auth/
stream）只留键与判定结构、**不挂任何拦截点**，留待 G3–G7：

- ``static``（第 5 步 S1 静态面）：无用户维度，按**逻辑路径**
  分桶（与 Go 侧 ``gray.go`` 的 ``AllowsPath`` 同口径）：逻辑
  路径 = 原始路径去掉 ``/emby`` 前缀（``/emby`` 本体除外），
  桶值 ``md5("go_proto:static:{path}")`` 前 8 位 hex % 100。
  白名单不参与静态片判定（gray.go 同口径）。
- ``reads``（第 5 步 S2 未迁只读面）：按 user_id 分桶（与
  ``AllowsUser`` 同口径）：白名单命中直接进，否则
  ``md5("go_proto:reads:{user_id}")`` 前 8 位 hex % 100 < 比例。
  匿名（user=None）恒不进。

开关（SystemConfig 热读，store 60 秒 TTL；无行＝全关。键名以
Go 侧 ``internal/proto/gray.go`` 已实现口径为真源，G0 已在
``config_schema.GO_PROTO_CONFIG_SCHEMA`` 注册）：

- ``go_proto_enabled``：总开关，默认关。关＝一键全量回滚点。
- ``go_proto_percent``：全局比例（0–100，默认 0）。
- ``go_proto_percent_<slice>``：片级比例覆盖，优先于全局
  （slice ∈ static/reads/writes/session/playback/auth/stream；
  片键存在且合法时才覆盖，非法回全局，与 gray.go 同口径）。
- ``go_proto_allowlist``：逗号分隔的站内用户 id 白名单
  （仅用户片判定用，命中即走 Go，优先于百分比）。
- ``go_proto_base_url``：Go proto 内网地址，默认
  ``http://aetrix-go-proto:18083``（同 compose 网络的服务名，
  端口不对外发布）。

带体请求（本片只有 POST /System/Ping）：同步 handler 里读不到
未缓存的请求体——Starlette 已缓存 body 时原样带上；声明非空体
又未缓存时不转发、留 Python（Ping 客户端实际不带体，此分支
只是防丢体的护栏）。
"""
import hashlib
import logging
import threading
from contextlib import contextmanager

logger = logging.getLogger(__name__)

KEY_GO_PROTO_ENABLED = "go_proto_enabled"
KEY_GO_PROTO_PERCENT = "go_proto_percent"
KEY_GO_PROTO_ALLOWLIST = "go_proto_allowlist"
KEY_GO_PROTO_BASE_URL = "go_proto_base_url"

#: 全部片名（顺序即爬坡次序；本片只接 static/reads）。
SLICES = ("static", "reads", "writes", "session", "playback",
          "auth", "stream")

#: 本片已挂拦截点的片。
WIRED_SLICES = ("static", "reads")


def _slice_percent_key(slice_):
    return f"go_proto_percent_{slice_}"


KEY_GO_PROTO_PERCENT_STATIC = _slice_percent_key("static")
KEY_GO_PROTO_PERCENT_READS = _slice_percent_key("reads")

GO_PROTO_PERCENT_DEFAULT = 0
GO_PROTO_BASE_URL_DEFAULT = "http://aetrix-go-proto:18083"

DESCRIPTIONS = {
    KEY_GO_PROTO_ENABLED: (
        "Go 协议面灰度总开关（默认关；关=协议面全部走 Python "
        "现行组装，一键回滚点）"),
    KEY_GO_PROTO_PERCENT: (
        "Go 协议面灰度全局比例（0–100，默认 0；片级键优先）"),
    KEY_GO_PROTO_PERCENT_STATIC: (
        "Go 协议面静态片比例（0–100，按路径稳定分桶，覆盖全局）"),
    KEY_GO_PROTO_PERCENT_READS: (
        "Go 协议面只读片比例（0–100，按用户稳定分桶，覆盖全局）"),
    KEY_GO_PROTO_ALLOWLIST: (
        "Go 协议面灰度用户白名单（逗号分隔的站内用户 id，"
        "命中即走 Go；仅用户片判定用）"),
    KEY_GO_PROTO_BASE_URL: (
        "Go 协议面内网地址（默认 http://aetrix-go-proto:18083）"),
}

_FALSE_WORDS = ("0", "false", "no", "off")

#: 转发给 Go 的请求头名单：鉴权（Go 按规格口径与 Python 逐字
#: 同口径复验）、内容协商、条件语义、基址推导用转发头。
_FORWARD_HEADERS = (
    "Authorization", "X-Emby-Token", "X-MediaBrowser-Token",
    "X-Emby-Authorization", "Accept", "If-None-Match",
    "If-Modified-Since", "X-Forwarded-Host",
    "X-Forwarded-Proto", "X-Forwarded-For",
    "X-Aetrix-Real-IP-Mark",
)

#: Go 响应头透传名单（逐跳头由 httpx/Starlette 各自处理，
#: 不透传）。
_PASSTHROUGH_HEADERS = (
    "Content-Type", "Content-Length", "ETag", "Last-Modified",
    "Cache-Control", "Accept-Ranges", "Content-Range", "Vary",
    "Expires", "Retry-After",
)


# ---------------------------------------------------------------------------
# 配置（SystemConfig 热读，fail-safe 回默认；无行＝全关）
# ---------------------------------------------------------------------------

@contextmanager
def _config_session(db):
    """配置读取用的会话：handler 已有 db 直接用；没有（静态面
    若干无 db 参数的 handler）就临时开一个短会话只读配置，
    用完即关。"""
    if db is not None:
        yield db
        return
    from backend.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _raw_config(db, key):
    if db is None:
        return ""
    try:
        from backend.integrations import store
        return str(store.get_value(db, key, "") or "")
    except Exception:  # noqa: BLE001 — 配置读失败回默认关，不打挂协议面
        return ""


def go_proto_enabled(db=None):
    """灰度总开关：未配行默认关；0/false/no/off 视为关。"""
    raw = _raw_config(db, KEY_GO_PROTO_ENABLED).strip().lower()
    if not raw:
        return False
    return raw not in _FALSE_WORDS


def _parse_percent(raw):
    """比例解析：空/非法 → None（表示「未配」）；合法 → 钳 [0,100]。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return max(0, min(100, value))


def go_proto_percent(db=None, slice_=None):
    """有效比例：片键存在且合法时优先（gray.go 同口径），
    否则全局；全局未配/非法回默认 0。"""
    if slice_:
        sliced = _parse_percent(
            _raw_config(db, _slice_percent_key(slice_)))
        if sliced is not None:
            return sliced
    parsed = _parse_percent(_raw_config(db, KEY_GO_PROTO_PERCENT))
    if parsed is None:
        return GO_PROTO_PERCENT_DEFAULT
    return parsed


def _id_allowlist(db):
    """逗号分隔 id 白名单 → frozenset[int]；非法片段忽略。"""
    raw = _raw_config(db, KEY_GO_PROTO_ALLOWLIST)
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


def go_proto_base_url(db=None):
    """Go proto 内网地址：未配/空回默认服务名地址。"""
    raw = _raw_config(db, KEY_GO_PROTO_BASE_URL).strip()
    return raw or GO_PROTO_BASE_URL_DEFAULT


# ---------------------------------------------------------------------------
# 分桶（与 Go 侧 internal/proto/gray.go 同数学，测试向量互证）
# ---------------------------------------------------------------------------

def _bucket(raw):
    return int(hashlib.md5(raw.encode("utf-8")).hexdigest()[:8], 16) % 100


def bucket_for_user(slice_, user_id):
    """用户片分桶 0–99：md5("go_proto:<slice>:{user_id}")。"""
    return _bucket(f"go_proto:{slice_}:{user_id}")


def bucket_for_path(logical_path):
    """静态片分桶 0–99：md5("go_proto:static:{path}")，
    path 为不带 /emby 前缀的逻辑路径（如 /System/Info）。"""
    return _bucket(f"go_proto:static:{logical_path}")


def pick_go_proto(db=None, slice_="reads", *, user_id=None,
                  logical_path=None):
    """本次请求是否交给 Go proto。

    判定序（与 gray.go 的 AllowsUser/AllowsPath 同口径）：
    总开关关 → False；static 片 → 路径分桶 < 静态片有效比例
    （无路径 → False，白名单不参与）；其余片 → 无 user_id
    （匿名）→ False；白名单命中 → True；其余按 user_id 稳定
    分桶 < 该片有效比例。
    """
    if not go_proto_enabled(db):
        return False
    pct = go_proto_percent(db, slice_)
    if slice_ == "static":
        if logical_path is None:
            return False
        return bucket_for_path(logical_path) < pct
    if user_id is None:
        return False
    if user_id in _id_allowlist(db):
        return True
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    return bucket_for_user(slice_, user_id) < pct


def go_proto_route(db=None, slice_="reads", *, user_id=None,
                   logical_path=None):
    """热路径一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_proto(db, slice_, user_id=user_id,
                              logical_path=logical_path),
                go_proto_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_PROTO_BASE_URL_DEFAULT


def config_payload(db=None):
    """管理后台读取：当前值 + 默认值。"""
    return {
        "enabled": go_proto_enabled(db),
        "percent": go_proto_percent(db),
        "percent_by_slice": {
            slice_: go_proto_percent(db, slice_) for slice_ in SLICES
        },
        "allowlist": sorted(_id_allowlist(db)),
        "base_url": go_proto_base_url(db),
        "defaults": {
            "enabled": False,
            "percent": GO_PROTO_PERCENT_DEFAULT,
            "base_url": GO_PROTO_BASE_URL_DEFAULT,
        },
    }


def write_config(db, *, enabled: bool, percent: int,
                 slice_percents=None, allowlist=(),
                 base_url: str = "") -> dict:
    """管理后台写入：走 config_service 的 go_proto 家族校验
    （比例越界抛 ValueError，端点转 400），保存即生效。"""
    from backend import config_service

    values = {
        KEY_GO_PROTO_ENABLED: "true" if enabled else "false",
        KEY_GO_PROTO_PERCENT: str(int(percent)),
        KEY_GO_PROTO_ALLOWLIST: ",".join(
            str(int(x)) for x in allowlist),
        KEY_GO_PROTO_BASE_URL: str(base_url or ""),
    }
    for slice_, pct in (slice_percents or {}).items():
        if slice_ in SLICES:
            values[_slice_percent_key(slice_)] = str(int(pct))
    config_service.save_config(db, values, schema="go_proto",
                               descriptions=DESCRIPTIONS)
    return config_payload(db)


# ---------------------------------------------------------------------------
# 打点（进程内计数 + 日志；与 go_relay/go_readapi 的 outcome= 口径同形）
# ---------------------------------------------------------------------------

_COUNTERS = {"hit": 0, "fallback_transport": 0, "fallback_5xx": 0}
_COUNTERS_LOCK = threading.Lock()


def _count(kind):
    with _COUNTERS_LOCK:
        _COUNTERS[kind] = _COUNTERS.get(kind, 0) + 1


def counters():
    """灰度打点快照（命中/传输回退/5xx 回退）。"""
    with _COUNTERS_LOCK:
        return dict(_COUNTERS)


# ---------------------------------------------------------------------------
# 转发（原始请求转交 Go proto；传输失败/5xx 回 None 回落）
# ---------------------------------------------------------------------------

_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _get_client():
    """到 Go proto 的共享同步客户端（handler 在线程池里跑，
    httpx.Client 本身线程安全）。connect/pool 超时压短：内网
    服务连不上要立刻失败、好让调用方回落 Python 本地组装。"""
    global _CLIENT
    import httpx

    if _CLIENT is not None and not _CLIENT.is_closed:
        return _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None or _CLIENT.is_closed:
            _CLIENT = httpx.Client(
                timeout=httpx.Timeout(connect=2.0, read=30.0,
                                      write=10.0, pool=2.0),
                limits=httpx.Limits(max_connections=64,
                                    max_keepalive_connections=32,
                                    keepalive_expiry=30.0),
                follow_redirects=False,
            )
        return _CLIENT


def _request_target(request):
    """原始 path＋query（逐字节保真：用 ASGI scope 的 raw_path /
    query_string，避免解码再编码把演员名、guid 的转义改样）。"""
    scope = getattr(request, "scope", None) or {}
    raw_path = scope.get("raw_path")
    if raw_path:
        path = raw_path.decode("latin-1")
    else:
        path = request.url.path
    query = scope.get("query_string") or b""
    if isinstance(query, bytes):
        query = query.decode("latin-1")
    return path, query


def logical_path_of(request):
    """分桶用逻辑路径：原始路径去掉 ``/emby`` 前缀
    （``/emby`` 本体与裸路径原样），与 gray.go BucketForPath
    的入参口径一致（如 /System/Info）。"""
    path, _ = _request_target(request)
    if path.startswith("/emby/"):
        return path[len("/emby"):]
    return path


def _forward_headers(request):
    headers = {}
    for name in _FORWARD_HEADERS:
        value = request.headers.get(name)
        if value:
            headers[name] = value
    host = request.headers.get("host")
    if host:
        headers["Host"] = host
    return headers


def _forward_body(request):
    """返回 (可转发, body)：GET/HEAD 无体恒可转发；带体请求只在
    Starlette 已缓存 body 时原样带上，声明非空体又未缓存 → 不可
    转发（留 Python，防丢体）。"""
    method = (request.method or "GET").upper()
    if method in ("GET", "HEAD"):
        return True, None
    body = getattr(request, "_body", None)
    if body is not None:
        return True, body
    length = request.headers.get("content-length")
    if length is None or length == "0":
        if request.headers.get("transfer-encoding"):
            return False, None
        return True, b""
    return False, None


def forward_proto(request, *, base_url=None, slice_="-", client=None):
    """把一次协议面请求转交 Go proto，返回 StreamingResponse。

    失败口径：响应头到达前的传输失败（连不上/超时/池满）与
    Go 5xx → 返回 None，调用方落回 Python 本地组装；其余状态
    码（2xx/3xx/4xx）与字节原样透传，流中途断开只结束本流。
    方法原样转发（HEAD 不做特殊处理，见模块头注）。
    """
    import httpx
    from starlette.responses import StreamingResponse

    ok_body, body = _forward_body(request)
    if not ok_body:
        _count("fallback_transport")
        logger.warning(
            "go_proto outcome=fallback reason=unreadable_body "
            "slice=%s path=%s", slice_, _request_target(request)[0])
        return None
    base = (base_url or GO_PROTO_BASE_URL_DEFAULT).rstrip("/")
    path, query = _request_target(request)
    url = base + path + (("?" + query) if query else "")
    client = client or _get_client()
    try:
        req = client.build_request(request.method or "GET", url,
                                   headers=_forward_headers(request),
                                   content=body)
        resp = client.send(req, stream=True)
    except httpx.HTTPError as exc:
        _count("fallback_transport")
        logger.warning(
            "go_proto outcome=fallback reason=transport slice=%s "
            "path=%s: %s", slice_, path, type(exc).__name__)
        return None
    if resp.status_code >= 500:
        _count("fallback_5xx")
        logger.warning(
            "go_proto outcome=fallback reason=upstream_5xx "
            "slice=%s path=%s status=%s",
            slice_, path, resp.status_code)
        try:
            resp.close()
        except Exception:  # noqa: BLE001 — 关响应失败不外抛
            pass
        return None
    passthrough = {}
    for name in _PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value

    def _body():
        try:
            yield from resp.iter_bytes(256 * 1024)
        except httpx.TransportError as exc:
            # 响应头已发出：只结束本流（与 go_relay 同口径）。
            logger.warning(
                "go_proto outcome=stream_aborted slice=%s "
                "path=%s: %s", slice_, path, type(exc).__name__)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 — 关响应失败不外抛
                pass

    _count("hit")
    logger.info(
        "go_proto outcome=hit slice=%s status=%s path=%s",
        slice_, resp.status_code, path)
    return StreamingResponse(_body(), status_code=resp.status_code,
                             headers=passthrough)


# ---------------------------------------------------------------------------
# 拦截点一站式入口（handler 顶部、鉴权依赖之后调用）
# ---------------------------------------------------------------------------

def maybe_forward_static(request, db=None):
    """static 片拦截入口：命中灰度且 Go 健康 → 返回 Go 的响应；
    未命中/判定异常/转发回落 → 返回 None，调用方走本地现行
    组装（与开关关时逐字一致）。

    静态片无用户维度：按逻辑路径分桶（gray.go AllowsPath
    同口径），db 缺省时自开短会话只读配置。
    """
    if request is None:
        return None
    try:
        logical = logical_path_of(request)
    except Exception:  # noqa: BLE001 — 拿不到路径按未命中
        return None
    with _config_session(db) as session:
        ok, base = go_proto_route(session, "static",
                                  logical_path=logical)
    if not ok:
        return None
    return forward_proto(request, base_url=base, slice_="static")


def maybe_forward_reads(request, user, db):
    """reads 片拦截入口：命中灰度且 Go 健康 → 返回 Go 的响应；
    未命中/判定异常/转发回落 → 返回 None，调用方走本地现行
    组装（与开关关时逐字一致）。

    user 为 None（匿名）恒不转发：reads 片按 user_id 分桶，
    无用户无从分桶（gray.go AllowsUser 同口径）。
    """
    if request is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    with _config_session(db) as session:
        ok, base = go_proto_route(session, "reads", user_id=user_id)
    if not ok:
        return None
    return forward_proto(request, base_url=base, slice_="reads")
