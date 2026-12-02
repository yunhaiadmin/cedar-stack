# -*- coding: utf-8 -*-
"""Go 只读高频接口灰度开关接线（后端迁移 Go 第 2 步后半段·下，2026-11-29）。

分工与边界（迁移定格纪律，与第 1 步 go_relay 同一套 ops 形态）：

- 鉴权/门禁只有一套：本模块不做任何鉴权。目标端点的现行全链
  （``get_emby_user`` / ``optional_emby_user`` 依赖：令牌校验＋
  令牌 touch＋设备活跃刷新）全部在 FastAPI 依赖层跑完之后，
  handler 第一行才在本模块决定「这一次读响应由谁组装」。
- 命中灰度 → 把原始请求（路径＋原始 query＋鉴权头＋条件/Range
  头＋转发头）按原样转交内网 Go readapi 服务（aetrix-go 仓
  ``cmd/readapi``，行为规格 docs/go-migration/readapi-spec.md，
  对拍全清＋生产抽查 15/15 后才接线），响应状态码/头/体原样
  回传（含图片字节、ETag/304、Range 206）。
- Go 侧传输失败（连不上/超时）或 5xx → 返回 None，调用方落回
  Python 现行本地组装，行为与开关关时逐字一致；错误绝不直接
  抛给用户。4xx 是 Go 按对拍口径给出的权威错误（形状与 Python
  逐字一致），原样透传、不回落（回落只会再算一遍同样的错）。
- 匿名图片（user=None）不进灰度：灰度按 user_id 分桶，无用户
  无从分桶；且 Go 侧匿名图片门按连接 IP 限流，转发会把全体
  匿名流量并进 Python 容器一个 IP 桶、改变现行口径。匿名图
  继续走 Python 本地路径。

开关（SystemConfig 热读，store 60 秒 TTL；无行＝全关）：

- ``go_readapi_enabled``：总开关，默认关。关＝一键全量回滚点。
- ``go_readapi_percent``：按 user_id 稳定哈希分桶的百分比
  （0–100，默认 0）；同一用户恒落同一侧，便于对拍与排障。
- ``go_readapi_allowlist_users``：逗号分隔的站内用户 id 白
  名单，命中即走 Go（优先于百分比）。
- ``go_readapi_allowlist_paths``：端点范围门（可空）。空＝全部
  灰度面端点可进；非空时只有命中的端点可进——条目是端点名
  （views/items/detail/seasons/episodes/resume/latest/nextup/
  favorites/played/filters/counts/intros/item_image/
  person_image）或以 ``/`` 开头的路径前缀，两者任一命中即可。
- ``go_readapi_base_url``：Go readapi 内网地址，默认
  ``http://aetrix-go-readapi:18082``（同 compose 网络的服务名，
  端口不对外发布）。

写副作用清单（规格 §16 对照逐项查证，2026-11-29 本单亲查
Python 源码；结论：无一承重，承重候选只有令牌 touch、且它
根本没被跳过）：

1. 令牌 touch（``last_used_at`` 节流写）与 ``touch_device``
   （设备 ``last_seen_at``/ip 刷新）：发生在鉴权依赖
   ``get_emby_user`` / ``optional_emby_user`` 内部，**先于**
   本模块的拦截点执行，转发与否都照常发生，未被跳过。且已
   核实 ``play_sign.token_is_usable`` 只看 ``is_revoked``＋
   ``expires_at``（签发时定死），``last_used_at`` 不参与有
   效期判定（无滑动过期），仅供账号安全页展示排序；
   ``touch_device`` 对不存在的设备行直接返回、不建行，设备
   数上限在签发时判定。→ 非承重，且不跳过。
2. 热搜计数 ``search_stats.record_search_term``（get_items）：
   聚合匿名计数（只存归一化词＋次数、不关联用户），现行即
   best-effort（失败只记日志）。→ 2026-12-02 起改口径：Go
   readapi 已在自身 Items 路径落账（迁移 MB-14，aetrix-go
   PR #76），转发路径 Python 侧**不再补做**（补做即双计）；
   本地路径仍执行同一份代码，计数不丢、恰好一笔。
3. first_play 预热 spawn（items/resume/latest/nextup/
   episodes/detail 均有）：后台线程做直链预检写 playback
   域共享缓存，只影响起播提前量、不改响应。items 的预热
   只依赖请求参数，转发路径同款补做；其余端点的预热目标
   依赖本地查询结果，转发时跳过——起播时 PlaybackInfo 链
   路（不在灰度面）会现做预检。→ 非承重。
4. 详情 probe 入队 ``probe_worker.maybe_enqueue``：缺媒体
   信息条目入后台探测队列，结果异步回填、本次响应不含；
   PlaybackInfo 同样调 maybe_enqueue（模块文档明示），扫描
   侧另有入队来源。跳过只少一个触发点。→ 非承重。
5. 详情预转存 ``transfer_variant.maybe_prefetch_transfer``：
   详情页触发的后台预转存，自带 24h 节流/每天 5 单/每用户
   2 单在途的内部帽子，不扣用户额度、不改可见性与订阅判
   定；跳过后灰度用户详情页不预建转存，播放时走现行按需
   路径（中继主线）。→ 非承重。
6. facets ``ensure_ready`` 回填（_query_items 内部分类筛
   选）：未就绪时按预算补一块关联表回填写；退回全表 ILIKE
   与关联表结果等价（facets 文档明示「结果一样正确，只是
   慢」）。Go 侧走 ILIKE 等价口径不回填，非灰度流量继续推
   进回填水位。→ 非承重（结果等价）。
7. 图片 localize 落盘＋``_remember_local_image`` 写库：远
   程图首次下载落盘并把本地路径记回条目行，是读加速缓存。
   Go 侧只认已落盘（landed 只读命中），未命中走代理腿回源
   （SSRF 守卫同口径），响应字节与 Python 一致（对拍已
   验）。跳过意味着灰度流量不新增落盘：已落盘的照常命
   中，未落盘的每次回源代理（慢一点，不错）。→ 非承重。
8. 图片 ``_queue_image_repair`` 入队：缺图/坏图自愈队列，
   跳过只少一个入队触发点，响应不变；后台另有图片队列巡
   检来源。→ 非承重。
9. 图片变体落盘：Go 侧 resized_variant 内容寻址缓存落盘
   与 Python 同性质（规格 §17.10 明示例外），不算写偏差。
"""
import hashlib
import logging
import threading

logger = logging.getLogger(__name__)

KEY_GO_READAPI_ENABLED = "go_readapi_enabled"
KEY_GO_READAPI_PERCENT = "go_readapi_percent"
KEY_GO_READAPI_ALLOWLIST_USERS = "go_readapi_allowlist_users"
KEY_GO_READAPI_ALLOWLIST_PATHS = "go_readapi_allowlist_paths"
KEY_GO_READAPI_BASE_URL = "go_readapi_base_url"

GO_READAPI_PERCENT_DEFAULT = 0
GO_READAPI_BASE_URL_DEFAULT = "http://aetrix-go-readapi:18082"

DESCRIPTIONS = {
    KEY_GO_READAPI_ENABLED: (
        "Go 只读接口灰度总开关（默认关；关=只读高频面全部走 "
        "Python 现行组装，一键回滚点）"),
    KEY_GO_READAPI_PERCENT: (
        "Go 只读接口灰度比例（0–100，按用户稳定分桶，默认 0）"),
    KEY_GO_READAPI_ALLOWLIST_USERS: (
        "Go 只读接口灰度用户白名单（逗号分隔的站内用户 id，命中即走 Go）"),
    KEY_GO_READAPI_ALLOWLIST_PATHS: (
        "Go 只读接口灰度端点范围门（逗号分隔的端点名或 / 路径前缀，"
        "空=全部灰度面端点）"),
    KEY_GO_READAPI_BASE_URL: (
        "Go 只读接口内网地址（默认 http://aetrix-go-readapi:18082）"),
}

_FALSE_WORDS = ("0", "false", "no", "off")

#: 灰度面端点名（拦截点逐个声明；allowlist_paths 的端点名口径）。
ENDPOINTS = (
    "views", "items", "detail", "seasons", "episodes", "resume",
    "latest", "nextup", "favorites", "played", "filters",
    "counts", "intros", "item_image", "person_image",
)

#: 转发给 Go 的请求头名单：鉴权（Go 按规格 §4 与 Python 逐字
#: 同口径复验）、内容协商、条件/Range 语义、基址推导用转发头。
_FORWARD_HEADERS = (
    "Authorization", "X-Emby-Token", "X-MediaBrowser-Token",
    "X-Emby-Authorization", "Accept", "Range", "If-None-Match",
    "If-Modified-Since", "If-Range", "X-Forwarded-Host",
    "X-Forwarded-Proto", "X-Forwarded-For",
    "X-Aetrix-Real-IP-Mark",
)

#: Go 响应头透传名单（JSON 与图片共用；逐跳头由 httpx/Starlette
#: 各自处理，不透传）。
_PASSTHROUGH_HEADERS = (
    "Content-Type", "Content-Length", "ETag", "Last-Modified",
    "Cache-Control", "Accept-Ranges", "Content-Range", "Vary",
    "Expires", "Retry-After",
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
    except Exception:  # noqa: BLE001 — 配置读失败回默认关，不打挂读路径
        return ""


def go_readapi_enabled(db=None):
    """灰度总开关：未配行默认关；0/false/no/off 视为关。"""
    raw = _raw_config(db, KEY_GO_READAPI_ENABLED).strip().lower()
    if not raw:
        return False
    return raw not in _FALSE_WORDS


def go_readapi_percent(db=None):
    """灰度比例（0–100）：未配/非法回默认 0，钳制 [0, 100]。"""
    raw = _raw_config(db, KEY_GO_READAPI_PERCENT).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return GO_READAPI_PERCENT_DEFAULT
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


def _path_allowlist(db):
    """端点范围门条目 → frozenset[str]（端点名或 / 路径前缀）。"""
    raw = _raw_config(db, KEY_GO_READAPI_ALLOWLIST_PATHS)
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            out.add(part)
    return frozenset(out)


def go_readapi_base_url(db=None):
    """Go readapi 内网地址：未配/空回默认服务名地址。"""
    raw = _raw_config(db, KEY_GO_READAPI_BASE_URL).strip()
    return raw or GO_READAPI_BASE_URL_DEFAULT


def _bucket(user_id):
    """user_id 稳定分桶 0–99：同一用户恒定（与 go_relay 的
    (user,item) 桶加不同命名空间，两条灰度互不牵连）。"""
    raw = f"go_readapi:{user_id}".encode("utf-8")
    return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100


def _path_scope_ok(db, endpoint, path):
    """端点范围门：未配＝全端点可进；配了须端点名或路径前缀
    任一命中。"""
    entries = _path_allowlist(db)
    if not entries:
        return True
    if endpoint and endpoint in entries:
        return True
    if path:
        for entry in entries:
            if entry.startswith("/") and path.startswith(entry):
                return True
    return False


def pick_go_readapi(db=None, *, user_id=None, endpoint=None, path=None):
    """本次读请求是否交给 Go readapi。

    判定序：总开关关 → False；无 user_id（匿名）→ False；
    端点范围门不过 → False；用户白名单命中 → True；其余按
    user_id 稳定分桶 < 比例。
    """
    if not go_readapi_enabled(db):
        return False
    if user_id is None:
        return False
    if not _path_scope_ok(db, endpoint, path):
        return False
    if user_id in _id_allowlist(db, KEY_GO_READAPI_ALLOWLIST_USERS):
        return True
    pct = go_readapi_percent(db)
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    return _bucket(user_id) < pct


def go_readapi_route(db=None, *, user_id=None, endpoint=None, path=None):
    """热路径一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_readapi(db, user_id=user_id,
                                endpoint=endpoint, path=path),
                go_readapi_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_READAPI_BASE_URL_DEFAULT


def config_payload(db=None):
    """管理后台读取：当前值 + 默认值。"""
    return {
        "enabled": go_readapi_enabled(db),
        "percent": go_readapi_percent(db),
        "allowlist_users": sorted(
            _id_allowlist(db, KEY_GO_READAPI_ALLOWLIST_USERS)),
        "allowlist_paths": sorted(_path_allowlist(db)),
        "base_url": go_readapi_base_url(db),
        "defaults": {
            "enabled": False,
            "percent": GO_READAPI_PERCENT_DEFAULT,
            "base_url": GO_READAPI_BASE_URL_DEFAULT,
        },
    }


def write_config(db, *, enabled: bool, percent: int,
                 allowlist_users=(), allowlist_paths=(),
                 base_url: str = "") -> dict:
    """管理后台写入：走 config_service 的 go_readapi 家族校验
    （比例越界抛 ValueError，端点转 400），保存即生效。"""
    from backend import config_service

    values = {
        KEY_GO_READAPI_ENABLED: "true" if enabled else "false",
        KEY_GO_READAPI_PERCENT: str(int(percent)),
        KEY_GO_READAPI_ALLOWLIST_USERS: ",".join(
            str(int(x)) for x in allowlist_users),
        KEY_GO_READAPI_ALLOWLIST_PATHS: ",".join(
            str(x) for x in allowlist_paths),
        KEY_GO_READAPI_BASE_URL: str(base_url or ""),
    }
    config_service.save_config(db, values, schema="go_readapi",
                               descriptions=DESCRIPTIONS)
    return config_payload(db)


# ---------------------------------------------------------------------------
# 打点（进程内计数 + 日志；与 go_relay 的 outcome= 口径同形）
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
# 转发（原始请求转交 Go readapi；传输失败/5xx 回 None 回落）
# ---------------------------------------------------------------------------

_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _get_client():
    """到 Go readapi 的共享同步客户端（handler 在线程池里跑，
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


def forward_readapi(request, *, base_url=None, endpoint="-",
                    client=None):
    """把一次只读请求转交 Go readapi，返回 StreamingResponse。

    失败口径：响应头到达前的传输失败（连不上/超时/池满）与
    Go 5xx → 返回 None，调用方落回 Python 本地组装；其余状态
    码（2xx/3xx/4xx）与字节原样透传，流中途断开只结束本流。
    """
    import httpx
    from starlette.responses import StreamingResponse

    base = (base_url or GO_READAPI_BASE_URL_DEFAULT).rstrip("/")
    path, query = _request_target(request)
    url = base + path + (("?" + query) if query else "")
    client = client or _get_client()
    try:
        req = client.build_request(request.method or "GET", url,
                                   headers=_forward_headers(request))
        resp = client.send(req, stream=True)
    except httpx.HTTPError as exc:
        _count("fallback_transport")
        logger.warning(
            "go_readapi outcome=fallback reason=transport endpoint=%s "
            "path=%s: %s", endpoint, path, type(exc).__name__)
        return None
    if resp.status_code >= 500:
        _count("fallback_5xx")
        logger.warning(
            "go_readapi outcome=fallback reason=upstream_5xx "
            "endpoint=%s path=%s status=%s",
            endpoint, path, resp.status_code)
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
                "go_readapi outcome=stream_aborted endpoint=%s "
                "path=%s: %s", endpoint, path, type(exc).__name__)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 — 关响应失败不外抛
                pass

    _count("hit")
    logger.info(
        "go_readapi outcome=hit endpoint=%s status=%s path=%s",
        endpoint, resp.status_code, path)
    return StreamingResponse(_body(), status_code=resp.status_code,
                             headers=passthrough)


def maybe_forward(request, user, db, *, endpoint):
    """handler 拦截点一站式入口：命中灰度且 Go 健康 → 返回 Go
    的响应；未命中/判定异常/转发回落 → 返回 None，调用方走
    本地现行组装（与开关关时逐字一致）。

    user 为 None（匿名图片）恒不转发，见模块头注。
    """
    if request is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    try:
        path = request.url.path
    except Exception:  # noqa: BLE001 — 拿不到路径按未命中
        return None
    ok, base = go_readapi_route(db, user_id=user_id,
                                endpoint=endpoint, path=path)
    if not ok:
        return None
    return forward_readapi(request, base_url=base, endpoint=endpoint)
