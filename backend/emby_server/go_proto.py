# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（后端迁移 Go 第 5 步灰度接线 G2＋G3＋G4＋G5
＋G7＋G6，2026-12-02/03）。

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
- 读片（static/reads）：Go 侧传输失败（连不上/超时）或 5xx →
  返回 None，调用方落回 Python 现行本地组装，行为与开关关时
  逐字一致；错误绝不直接抛给用户。4xx 是 Go 按对拍口径给出的
  权威错误（形状与 Python 逐字一致），原样透传、不回落（回落
  只会再算一遍同样的错）。
- 写片（writes，G3 起）：回落口径比读片严（protocol-spec §5
  定版）——只有「未派发」可回落：连接没建起来（ConnectError/
  ConnectTimeout）、没抢到连接池（PoolTimeout）、本地构造请求
  失败、请求体未缓存读不到，都算请求没离开本进程，重跑 Python
  不会重复写。请求已送出之后的一切失败（读/写超时、连接中途
  断、Go 5xx）一律**不重发、不回落**：Go 可能已经落库，结果
  未知 → 回 502（``{"detail":"Bad Gateway"}``，与 Go 侧错误体
  同为 detail JSON 形状）＋ ``outcome=dispatched_unknown``
  结构化日志待对账（收藏/置位类可由客户端重试自愈）。4xx 同
  读片：权威透传。
- HEAD 不做特殊处理：与 Go 侧 DV-37 口径一致——按方法原样
  转发/回落，GET 路由的 HEAD 由 Go 回 405 并作为 4xx 权威透传，
  本模块不另起 HEAD 口径。
- 会话片（session，G4 起）：拦截点不在 handler 顶部，而在
  ``session_routes`` 包装层（键归一化之后、compat 本体之前，
  protocol-spec §10 第 3 条定版）。分桶键不用 user_id 而用
  **session_key 黏性**：同一会话的 Playing→Progress→Stopped
  必须全程同侧，判定是 session_key 的纯函数
  ``md5("go_proto:session:{session_key}")`` 前 8 位 hex % 100
  < 会话片有效比例。**用户白名单不参与会话片判定**：会话键
  本身已用户维度归属（客户端自带键经占用校验、缺失时按
  用户|设备|条目 HMAC 派生），判定只认键可保证任何组件凭键
  即可重算同侧（含 S5 预建会话的同款黏性规则）；白名单编辑
  是运营动作，会让进行中会话无声翻侧。session_key 缺失/为空
  恒不进 Go。回落按端点分类（设计稿 §1.2 会话行＋写面三态
  的合成）：Playing/Stopped/停播是写类材质事件（建行/收尾/
  结算标记/守卫判定，重复处理有真实副作用）→ 与 writes 同
  三态（仅未派发可回落、已派发结果未知回 502 待对账）；
  Progress 是高频幂等上报（同键覆盖、客户端持续重报）→
  传输失败或 Go 5xx 一律回落 Python 本地处理（读片二态）。
  转发保真同其余片：原始请求逐字节转交，Go 侧 S4 自带与
  包装层同口径的键归一化（s4.go resolveSessionKey），按归一
  化前原样转发与 Python 本地处理（读归一化后 body）终态一致
  （第 5 步 S4 对拍已证）。
- 播放片（playback，G5 起）：拦截点在 ``playback_info`` 顶部
  （protocol-spec §10 第 3 条定版），端点只有 PlaybackInfo 一组
  （POST/GET ``Items/{id}/PlaybackInfo`` 与 ``Users/{uid}/
  Items/{id}/PlaybackInfo``，/emby 前缀与裸路径共 8 条注册）。
  判定分两路：请求带 PlaySessionId（query 参数或 JSON body，
  客户端续播/换档重请求时可能带回已下发的会话 id）→ **按 S4
  同款黏性规则**——判定即会话片判定本身（``pick_go_proto_
  session``：bucket_for_session＋会话片比例），该会话的上报面
  在哪侧、它的 PlaybackInfo 就在哪侧，不再落用户维度（playback
  比例再高也不能把已黏住的会话撕到另一侧）；无会话键 → 与
  reads/writes 同口径按 user_id 分桶（playback 片比例、白名单
  优先）。回落用读片二态（传输失败/Go 5xx 头出前回落、4xx
  权威透传）：protocol-spec §5 定版 PlaybackInfo 无写库副作
  用（预建会话除外）→ 可回落。核查明细：Python 本体的旁路写
  （探测入队写 emby_items.probe_* 列、门禁拒记 play_access_
  events、交付计划预计算、起播预热调度）Go 侧 S5 均已同口径
  移植（probeMaybeEnqueue / notePlayAccess / spawnEnsurePlan；
  预热本体属 S7），且入队与预计算本身幂等，回落后 Python 重
  跑不重复落效；一等会话预建（env PLAY_SESSION_FIRST_CLASS_
  ENABLED 默认关）是唯一真写行：Go 已建行但响应丢失时回落会
  再建一行无主会话行（awaiting_first_report，靠租约/收尾自然
  清理），不影响播放与账目——这正是 §5 把预建列为「除外」、
  以黏性规则兜底的形态：带键重请求恒与上报面同侧，新会话首
  请求无键可黏、双侧同表同构（S5 对拍已证）。

- 流片（stream，G6 起）：拦截点四处收口——``video_stream``
  函数体顶部（stream.{container}/后缀组/裸流/HLS 通配全部
  委派到它，一处收口）、``mount_routes.mounted_item_file``
  （/Items/{id}/File 运行期实效实现）、``media_routes.
  download_item``（/Items/{id}/Download）、``stream_routes.
  _serve_subtitle``（字幕两注册的收口点）。判定沿 playback
  先例：带 PlaySessionId → 会话片黏性判定（与该会话的上报面
  与 PlaybackInfo 恒同侧）；无键 → stream 片自身判定（白
  名单优先、按 user_id 分桶 ``md5("go_proto:stream:
  {user_id}")`` < stream 片有效比例，匿名恒不进）。转发分
  两路：主流/File/Download 可能整文件大响应、长流——走
  **stream 专用转发变体**（``forward_proto_stream``）：请求
  头补 ``Range``（共享名单不含 Range，丢了它 Go 只能从头
  出流、seek/分片全坏）、stream 专用 httpx 客户端（read
  超时关闭——长流中任何 >30s 的字节间隔都会被共享客户端
  的 read=30s 掐断；连接池独立且上限单独放大——长连接钉
  住连接数小时，不能与短请求共用 64 上限的池互相饿死）、
  响应头透传名单加 ``Content-Disposition``（Download/File
  的文件名）；字幕响应小、短请求——走普通 ``forward_
  proto``（slice_=stream 打点）。回落两路同读片二态：出
  字节前传输失败/Go 5xx 回 Python、出字节后断流只结束
  本流（GET 流幂等、无写副作用）。前置（U4 盘点定版）：
  生产可播条目 file_path 全 mount://、字节走 rcd HTTP 取
  流（proto 容器可直达），Go S7 流面路由已全注册；proto
  容器已补 ffmpeg、/mnt 只读 bind＋/data 卷＋独立热缓存
  目录（aetrix-go #81）。

- 鉴权片（auth，G7 起）：拦截点在 ``authenticate_by_name``
  顶部与 ``sessions_logout`` 顶部（protocol-spec §10 第 3 条
  定版）。签发非幂等（每次登录新建令牌行），回落规则全片最
  严（protocol-spec §5 定版）：**不回落、不设比例**，只走白
  名单→全量两段——auth 片有效比例 >= 100 即全量段（整端点
  切换），其余为白名单段（按 user_id 命中白名单才走 Go），
  比例 1–99 无任何效果。判定命中后转发永不回 None：任何传
  输失败/Go 5xx 一律回 502 待客户端重试登录（旧令牌不受影
  响），防 Python 重跑签发造成双签；唯一例外是派发前「体未
  缓存不可转发」的防丢体护栏（未派发、无双签可能，留本地）。
  登录前无已鉴权用户：白名单段按已缓存 body 的 Username 查
  名得 user_id（与登录本体同口径），解析/查名失败恒留
  Python；Logout 在鉴权依赖之后、user 已知，按其 id 判定。
  Go 侧 S6 已把登录编排（限流/失败锁定/查名/签发/日志）逐项
  同序复刻，转发不绕过这几道防线；账号→侧的映射由用户名查
  名确定性决定，同一账号的尝试恒同侧。

已挂拦截点的片：``static``/``reads``（G2）、``writes``（G3）、
``session``（G4）、``playback``（G5）、``auth``（G7）、
``stream``（G6）——七片全挂：

- ``static``（第 5 步 S1 静态面）：无用户维度，按**逻辑路径**
  分桶（与 Go 侧 ``gray.go`` 的 ``AllowsPath`` 同口径）：逻辑
  路径 = 原始路径去掉 ``/emby`` 前缀（``/emby`` 本体除外），
  桶值 ``md5("go_proto:static:{path}")`` 前 8 位 hex % 100。
  白名单不参与静态片判定（gray.go 同口径）。
- ``reads``（第 5 步 S2 未迁只读面）/``writes``（第 5 步 S3
  用户数据写面）：按 user_id 分桶（与 ``AllowsUser`` 同口径）：
  白名单命中直接进，否则 ``md5("go_proto:<slice>:{user_id}")``
  前 8 位 hex % 100 < 比例。匿名（user=None）恒不进。
- ``session``（第 5 步 S4 会话面）：按 session_key 分桶（见
  上文会话片条目），拦截点只在 ``session_routes`` 包装层与
  其自有停播 handler；S4 清单内无会话键可凭的端点不接线：
  ``GET /Sessions``（列表读、无单一会话键）、``Capabilities``
  （双边恒 success 的空壳、无键无状态）、``Logout``（令牌域
  写、无会话键）恒走 Python，理由逐条记于 G4 交付报告。
- ``playback``（第 5 步 S5 播放信息面）：拦截点只在
  ``playback_info`` 顶部；默认按 user_id 分桶（与 reads/
  writes 同口径），请求带 PlaySessionId 时改按 session_key
  黏性判定（与 session 片同一判定函数，见上文播放片条目）。
- ``stream``（第 5 步 S7 流面）：拦截点四处收口（见上文
  流片条目）；判定与 playback 同构（带 PlaySessionId 按
  会话片黏性、无键按 user_id 分桶），转发按响应体量分两
  路（大响应走 stream 专用变体、字幕走普通转发）。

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

带体请求：同步 handler 里读不到未缓存的请求体——Starlette
已缓存 body 时原样带上；声明非空体又未缓存时不转发、留
Python（防丢体护栏）。写面带体端点的体缓存来源：FastAPI 的
``Body(...)`` 参数在 handler 前已解析（体已缓存）；客户端会
带体、本地又忽略体的端点（评分、Policy 写、按库偏好写）是
async handler，顶部先 ``await request.body()`` 把原始体读进
缓存再问本模块（评分后续的 ``request.json()`` 走同一份缓存；
这几个 handler 均无阻塞 IO，本地行为不变）。路径参数型写
端点（收藏/已看/隐藏等）客户端不带体，护栏分支只是防御。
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

#: 全部片名（顺序即爬坡次序）。
SLICES = ("static", "reads", "writes", "session", "playback",
          "auth", "stream")

#: 已挂拦截点的片（G2: static/reads；G3: +writes；G4: +session；
#: G5: +playback；G7: +auth；G6: +stream）。
WIRED_SLICES = ("static", "reads", "writes", "session", "playback",
                "auth", "stream")


def _slice_percent_key(slice_):
    return f"go_proto_percent_{slice_}"


KEY_GO_PROTO_PERCENT_STATIC = _slice_percent_key("static")
KEY_GO_PROTO_PERCENT_READS = _slice_percent_key("reads")
KEY_GO_PROTO_PERCENT_WRITES = _slice_percent_key("writes")
KEY_GO_PROTO_PERCENT_SESSION = _slice_percent_key("session")
KEY_GO_PROTO_PERCENT_PLAYBACK = _slice_percent_key("playback")
KEY_GO_PROTO_PERCENT_AUTH = _slice_percent_key("auth")
KEY_GO_PROTO_PERCENT_STREAM = _slice_percent_key("stream")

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
    KEY_GO_PROTO_PERCENT_WRITES: (
        "Go 协议面写片比例（0–100，按用户稳定分桶，覆盖全局）"),
    KEY_GO_PROTO_PERCENT_SESSION: (
        "Go 协议面会话片比例（0–100，按 session_key 黏性分桶，"
        "覆盖全局；用户白名单不参与本片判定）"),
    KEY_GO_PROTO_PERCENT_PLAYBACK: (
        "Go 协议面播放片比例（0–100，按用户稳定分桶，覆盖全局；"
        "请求带 PlaySessionId 时改按会话片黏性判定）"),
    KEY_GO_PROTO_PERCENT_AUTH: (
        "Go 协议面鉴权片两段开关（不设比例分桶：>=100＝全量段"
        "整端点切换，其余＝白名单段按用户 id 命中才走 Go；"
        "1–99 无效果；未配时按全局比例继承，停在白名单段须"
        "显式配 0）"),
    KEY_GO_PROTO_PERCENT_STREAM: (
        "Go 协议面流片比例（0–100，按用户稳定分桶，覆盖全局；"
        "请求带 PlaySessionId 时改按会话片黏性判定）"),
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


def bucket_for_session(session_key):
    """会话片分桶 0–99：md5("go_proto:session:{session_key}")。

    与用户片/静态片同数学（md5 前 8 位 hex % 100）、独立命名
    空间。判定只依赖 session_key 本身：同一会话全程同侧，且
    任何组件凭键即可重算（S5 预建会话同款黏性规则的凭据）。
    """
    return _bucket(f"go_proto:session:{session_key}")


def pick_go_proto_session(db=None, session_key=None):
    """会话片判定：本次会话请求是否交给 Go proto。

    判定序：总开关关 → False；session_key 缺失/为空 → False
    （无键无从黏性，恒留 Python）；其余按 session_key 稳定
    分桶 < 会话片有效比例（片键优先全局，与其余片同口径）。
    **用户白名单不参与**（理由见模块头注会话片条目）。
    """
    if not go_proto_enabled(db):
        return False
    key = (session_key or "").strip()
    if not key:
        return False
    pct = go_proto_percent(db, "session")
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    return bucket_for_session(key) < pct


def go_proto_session_route(db=None, session_key=None):
    """会话片一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_proto_session(db, session_key),
                go_proto_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_PROTO_BASE_URL_DEFAULT


def pick_go_proto_playback(db=None, *, user_id=None, session_key=None):
    """playback 片判定：本次 PlaybackInfo 是否交给 Go proto。

    判定序（设计稿 §1.2 播放行＋protocol-spec §5 S5 行）：
    session_key 在场（非空）→ **会话黏性优先**：判定即会话片
    判定本身（pick_go_proto_session，bucket_for_session＋会话
    片比例），不再落用户维度——该会话的上报面在哪侧，它的
    PlaybackInfo 就在哪侧，playback 比例与用户白名单都不能把
    已黏住的会话撕到另一侧；无会话键 → 与 reads/writes 同口
    径（pick_go_proto 的 playback 片：白名单优先、按 user_id
    分桶 < playback 片有效比例，匿名恒 False）。
    """
    key = (session_key or "").strip()
    if key:
        return pick_go_proto_session(db, key)
    return pick_go_proto(db, "playback", user_id=user_id)


def go_proto_playback_route(db=None, *, user_id=None, session_key=None):
    """playback 片一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_proto_playback(db, user_id=user_id,
                                       session_key=session_key),
                go_proto_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_PROTO_BASE_URL_DEFAULT


def pick_go_proto_stream(db=None, *, user_id=None, session_key=None):
    """stream 片判定：本次流面请求是否交给 Go proto。

    判定序与 playback 片同构（设计稿 §6 G6 行＋U4 定版）：
    session_key 在场（非空）→ **会话黏性优先**：判定即会话片
    判定本身（pick_go_proto_session），该会话的上报面与
    PlaybackInfo 在哪侧、它的流就在哪侧，stream 比例与用户
    白名单都不能把已黏住的会话撕到另一侧；无会话键 →
    pick_go_proto 的 stream 片（白名单优先、按 user_id 分桶
    ``md5("go_proto:stream:{user_id}")`` < stream 片有效
    比例，匿名恒 False）。
    """
    key = (session_key or "").strip()
    if key:
        return pick_go_proto_session(db, key)
    return pick_go_proto(db, "stream", user_id=user_id)


def go_proto_stream_route(db=None, *, user_id=None, session_key=None):
    """stream 片一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_proto_stream(db, user_id=user_id,
                                     session_key=session_key),
                go_proto_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_PROTO_BASE_URL_DEFAULT


def pick_go_proto_auth(db=None, *, user_id=None):
    """auth 片判定：本次登录/登出是否交给 Go proto。

    两段式（protocol-spec §5 定版、设计稿 §1.2 auth 行）：本片
    **不设比例分桶**——总开关关 → False；auth 片有效比例
    >= 100 → 全量段 True（整端点切换）；其余为白名单段：
    user_id 命中 ``go_proto_allowlist`` 才 True，user_id 缺失
    （登录前用户名解析/查名失败、未知用户名）恒 False。
    **percent_auth 取 1–99 无任何效果**（与其它片不同：比例
    在本片只是两段开关——白名单段/全量段）。有效比例沿本模
    块通例（片键优先、未配继承全局）：全局已 100 而要把 auth
    停在白名单段，须显式配 ``go_proto_percent_auth=0``。
    """
    if not go_proto_enabled(db):
        return False
    if go_proto_percent(db, "auth") >= 100:
        return True
    if user_id is None:
        return False
    return user_id in _id_allowlist(db)


def go_proto_auth_route(db=None, *, user_id=None):
    """auth 片一站式判定：返回 (是否走 Go, base_url)。

    读失败一律 (False, 默认址)，等价于开关关。
    """
    try:
        return (pick_go_proto_auth(db, user_id=user_id),
                go_proto_base_url(db))
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return False, GO_PROTO_BASE_URL_DEFAULT


def _auth_username_from_body(request):
    """从已缓存的请求体取登录用户名（body 的 ``Username``）。

    只读 Starlette 已缓存的 body——``authenticate_by_name``
    的体由 FastAPI ``Body(...)`` 在 handler 前解析、必然已
    缓存；本函数绝不触发读流：直调用例的 Request 没有
    receive 通道，读流必抛 RuntimeError（G5 教训），缓存
    不在就按取不到处理。取不到/非 JSON/字段非串 → None。
    """
    body = getattr(request, "_body", None)
    if not body:
        return None
    try:
        import json

        data = json.loads(body)
    except Exception:  # noqa: BLE001 — 体非 JSON 按取不到处理
        return None
    if isinstance(data, dict):
        value = data.get("Username")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _auth_user_id_for_username(db, username):
    """按登录本体同口径只读查 user_id：``emby_username`` 或
    ``username`` 命中同一行（与 ``api.authenticate_by_name``
    的查名条件逐字一致）。仅供 auth 片白名单段判定；查不到
    /异常 → None（留 Python，未知用户名在白名单段永不进
    Go）。"""
    name = (username or "").strip()
    if db is None or not name:
        return None
    try:
        from sqlalchemy import or_

        from backend import models

        row = db.query(models.WebUser.id).filter(
            or_(models.WebUser.emby_username == name,
                models.WebUser.username == name)).first()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 — 查名失败留 Python
        return None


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

_COUNTERS = {"hit": 0, "fallback_transport": 0, "fallback_5xx": 0,
             "dispatched_unknown": 0}
_COUNTERS_LOCK = threading.Lock()


def _count(kind):
    with _COUNTERS_LOCK:
        _COUNTERS[kind] = _COUNTERS.get(kind, 0) + 1


def counters():
    """灰度打点快照（命中/传输回退/5xx 回退/写面已派发结果未知）。"""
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


def _forward_headers(request, names=_FORWARD_HEADERS):
    headers = {}
    for name in names:
        value = request.headers.get(name)
        if value:
            headers[name] = value
    host = request.headers.get("host")
    if host:
        headers["Host"] = host
    return headers


#: stream 片转发头名单：共享名单＋Range。Range 是流请求的
#: 核心语义（起播偏移/续传/seek），共享名单不含它——丢了
#: Range，Go 只能从头出流，分片与 seek 全坏（U4 定版）。
_STREAM_FORWARD_HEADERS = _FORWARD_HEADERS + ("Range",)

#: stream 片响应头透传名单：共享名单＋Content-Disposition
#: （File/Download 的下载文件名，丢了客户端存盘名就错）。
_STREAM_PASSTHROUGH_HEADERS = _PASSTHROUGH_HEADERS + (
    "Content-Disposition",)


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


_STREAM_CLIENT = None
_STREAM_CLIENT_LOCK = threading.Lock()


def _get_stream_client():
    """stream 片专用客户端：与共享客户端完全独立（U4 定版）。

    - read 超时关闭（None）：httpx 的 read 超时是两次读之间
      的间隔上限，长流中任何 >30s 的字节间隔（暂停续传、
      rcd/FUSE 抖动）都会被共享客户端的 read=30s 掐断；
      流的寿命由客户端断开与上游结束决定，不由本侧读超时。
    - 连接池独立、上限单独放大（256/128 对共享 64/32）：长
      连接会把连接钉住数小时，与短请求共用一个池必然互相
      饿死（短请求抢不到连接、或流被池上限拒）。
    - connect/pool 仍压短：内网服务连不上要立刻失败、好让
      调用方回落 Python 本地组装。
    """
    global _STREAM_CLIENT
    import httpx

    if _STREAM_CLIENT is not None and not _STREAM_CLIENT.is_closed:
        return _STREAM_CLIENT
    with _STREAM_CLIENT_LOCK:
        if _STREAM_CLIENT is None or _STREAM_CLIENT.is_closed:
            _STREAM_CLIENT = httpx.Client(
                timeout=httpx.Timeout(connect=2.0, read=None,
                                      write=10.0, pool=2.0),
                limits=httpx.Limits(max_connections=256,
                                    max_keepalive_connections=128,
                                    keepalive_expiry=30.0),
                follow_redirects=False,
            )
        return _STREAM_CLIENT


def forward_proto_stream(request, *, base_url=None, client=None,
                         slice_="stream"):
    """把一次流面请求转交 Go proto（stream 专用转发变体）。

    与读片 ``forward_proto`` 的差异只有三处（U4 定版，其余
    逐字同口径）：请求头名单补 ``Range``；客户端默认走
    stream 专用客户端（read 超时关闭、独立连接池），不碰
    共享客户端；响应头透传名单加 ``Content-Disposition``。

    失败口径同读片二态：响应头到达前的传输失败与 Go 5xx →
    返回 None，调用方落回 Python 本地组装；2xx/3xx/4xx 与
    字节原样透传（206＋Content-Range 是常态），流中途断开
    只结束本流。方法原样转发。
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
    client = client or _get_stream_client()
    try:
        req = client.build_request(
            request.method or "GET", url,
            headers=_forward_headers(request,
                                     _STREAM_FORWARD_HEADERS),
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
    for name in _STREAM_PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value

    def _body():
        try:
            yield from resp.iter_bytes(256 * 1024)
        except httpx.TransportError as exc:
            # 响应头已发出：只结束本流（与读片同口径）。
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


def _is_undispatched_transport(exc):
    """写面回落判定：这个传输异常是否属于「请求未派发」。

    未派发＝连接没建起来（ConnectError/ConnectTimeout）、没抢到
    连接池（PoolTimeout）——请求根本没离开本进程，落回 Python
    重跑不会重复写。其余传输异常（读/写超时、连接中途断、协议
    错）都发生在请求已送出之后：Go 可能已经落库，结果未知。
    """
    import httpx

    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.PoolTimeout))


def _unknown_outcome_response():
    """写面已派发结果未知的回话：502＋detail JSON（与 Go 侧错误
    体同形状），不重发、不回落，待结构化日志对账。"""
    from starlette.responses import JSONResponse

    return JSONResponse({"detail": "Bad Gateway"}, status_code=502)


def forward_proto_writes(request, *, base_url=None, client=None,
                         slice_="writes"):
    """把一次写面请求转交 Go proto（写类三态转发）。

    返回值三态（与读片 forward_proto 的二态不同，见模块头注）：
    - StreamingResponse：2xx/3xx/4xx 原样透传（4xx 权威）；
    - None：未派发（连接/池/本地构造失败、体不可读）→ 调用方
      落回 Python 本地组装，不会重复写；
    - 502 JSONResponse：已派发结果未知（派发后传输失败、Go
      5xx）→ 不重发、不回落，调用方原样回给客户端待对账。

    ``slice_`` 只决定打点日志里的片名：writes 片用默认
    ``"writes"``（G3 口径逐字不变）；会话片的写类端点
    （Playing/Stopped/停播）传 ``"session"`` 复用同一三态。
    """
    import httpx
    from starlette.responses import StreamingResponse

    ok_body, body = _forward_body(request)
    if not ok_body:
        # 体没读到就没派发：留 Python（与读片同口径）。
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
    except httpx.HTTPError as exc:
        # 本地构造失败（URL 非法等配置问题）：未派发，回落。
        _count("fallback_transport")
        logger.warning(
            "go_proto outcome=fallback reason=build_request "
            "slice=%s path=%s: %s", slice_, path, type(exc).__name__)
        return None
    try:
        resp = client.send(req, stream=True)
    except httpx.HTTPError as exc:
        if _is_undispatched_transport(exc):
            _count("fallback_transport")
            logger.warning(
                "go_proto outcome=fallback reason=transport "
                "slice=%s path=%s: %s",
                slice_, path, type(exc).__name__)
            return None
        # 已派发、结果未知：不重发不回落，回 502 待对账。
        _count("dispatched_unknown")
        logger.warning(
            "go_proto outcome=dispatched_unknown reason=transport "
            "slice=%s path=%s: %s", slice_, path, type(exc).__name__)
        return _unknown_outcome_response()
    if resp.status_code >= 500:
        # 响应已到达＝请求已被 Go 处理（或至少受理），写可能已
        # 落库：不回落重跑，回 502 待对账（读片此处是回落）。
        _count("dispatched_unknown")
        logger.warning(
            "go_proto outcome=dispatched_unknown reason=upstream_5xx "
            "slice=%s path=%s status=%s",
            slice_, path, resp.status_code)
        try:
            resp.close()
        except Exception:  # noqa: BLE001 — 关响应失败不外抛
            pass
        return _unknown_outcome_response()
    passthrough = {}
    for name in _PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value

    def _body():
        try:
            yield from resp.iter_bytes(256 * 1024)
        except httpx.TransportError as exc:
            # 响应头已发出：只结束本流（与读片同口径）。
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


def forward_proto_auth(request, *, base_url=None, client=None):
    """把一次鉴权面请求转交 Go proto（auth 片专用·无回落）。

    返回值只有两种（与读片二态/写片三态都不同，protocol-spec
    §5 定版）：

    - StreamingResponse：2xx/3xx/4xx 原样透传（4xx 权威，含
      登录失败 401——回落只会再算一遍同样的错）；
    - 502 JSONResponse：**任何**传输失败（含连接没建起来）、
      本地构造失败、Go 5xx 一律按已派发结果未知打点回 502，
      永不回 None 让 Python 重跑签发——签发非幂等，静默重跑
      会多发令牌行（双签）；客户端可重试登录、旧令牌不受
      影响（设计稿 §6 G7 行口径）。

    唯一例外（派发前留本地）：请求体未缓存不可转发时回 None
    ——请求根本没离开本进程，不存在双签可能，与写片防丢体
    护栏同口径。
    """
    import httpx
    from starlette.responses import StreamingResponse

    ok_body, body = _forward_body(request)
    if not ok_body:
        # 体没读到就没派发：留 Python（与读/写片同口径）。
        _count("fallback_transport")
        logger.warning(
            "go_proto outcome=fallback reason=unreadable_body "
            "slice=auth path=%s", _request_target(request)[0])
        return None
    base = (base_url or GO_PROTO_BASE_URL_DEFAULT).rstrip("/")
    path, query = _request_target(request)
    url = base + path + (("?" + query) if query else "")
    client = client or _get_client()
    try:
        req = client.build_request(request.method or "POST", url,
                                   headers=_forward_headers(request),
                                   content=body)
        resp = client.send(req, stream=True)
    except httpx.HTTPError as exc:
        # 无回落：连接失败也按结果未知处置——明确失败好过静默
        # 回 Python 重签（双签），客户端重试即可恢复。
        _count("dispatched_unknown")
        logger.warning(
            "go_proto outcome=dispatched_unknown reason=transport "
            "slice=auth path=%s: %s", path, type(exc).__name__)
        return _unknown_outcome_response()
    if resp.status_code >= 500:
        _count("dispatched_unknown")
        logger.warning(
            "go_proto outcome=dispatched_unknown reason=upstream_5xx "
            "slice=auth path=%s status=%s",
            path, resp.status_code)
        try:
            resp.close()
        except Exception:  # noqa: BLE001 — 关响应失败不外抛
            pass
        return _unknown_outcome_response()
    passthrough = {}
    for name in _PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value

    def _body():
        try:
            yield from resp.iter_bytes(256 * 1024)
        except httpx.TransportError as exc:
            # 响应头已发出：只结束本流（与读/写片同口径）。
            logger.warning(
                "go_proto outcome=stream_aborted slice=auth "
                "path=%s: %s", path, type(exc).__name__)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 — 关响应失败不外抛
                pass

    _count("hit")
    logger.info(
        "go_proto outcome=hit slice=auth status=%s path=%s",
        resp.status_code, path)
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


def maybe_forward_writes(request, user, db):
    """writes 片拦截入口：命中灰度 → 返回 Go 的响应（或已派发
    结果未知时的 502）；未命中/未派发回落 → 返回 None，调用方
    走本地现行组装（与开关关时逐字一致）。

    判定与 reads 同构（按 user_id 分桶、白名单优先）；转发走
    写面专用口径（forward_proto_writes）：已派发不回落。
    user 为 None（匿名）恒不转发。db 为 None（无 db 参数的
    handler）时自开短会话只读配置，与 static 片同法。
    """
    if request is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    with _config_session(db) as session:
        ok, base = go_proto_route(session, "writes", user_id=user_id)
    if not ok:
        return None
    return forward_proto_writes(request, base_url=base)


#: 会话片端点分类：kind → 转发口径。写类材质事件（playing /
#: stopped / stop＝停播）走写面三态；progress 是高频幂等上报，
#: 走读片二态（传输失败/5xx 回落本地，见模块头注会话片条目）。
SESSION_KIND_PROGRESS = "progress"
SESSION_WRITE_KINDS = ("playing", "stopped", "stop")


def maybe_forward_session(request, user, db, *, session_key=None,
                          kind="playing"):
    """session 片拦截入口（G4）：命中灰度 → 返回 Go 的响应；
    未命中/回落 → 返回 None，调用方走本地现行处理（与开关关
    时逐字一致）。

    调用点只在 ``session_routes`` 包装层（键归一化之后、
    compat 本体之前）与其自有停播 handler，不在 compat
    handler 顶部——归一化后的 session_key 是分桶与落行共用
    的同一把键。判定按 session_key 黏性分桶（pick_go_proto_
    session，用户白名单不参与）；session_key 缺失/为空恒不
    转发。user 为 None（匿名）恒不转发（包装层鉴权依赖已先
    行跑完，此处只是防御）。

    转发按 kind 分类：``progress`` 走读片二态（幂等高频上报，
    传输失败/5xx 回落 Python 本地处理）；``playing`` /
    ``stopped`` / ``stop`` 走写面三态（仅未派发可回落，已
    派发结果未知回 502 待对账，不重发）。
    """
    if request is None or user is None:
        return None
    if getattr(user, "id", None) is None:
        return None
    key = (session_key or "").strip()
    if not key:
        return None
    with _config_session(db) as session:
        ok, base = go_proto_session_route(session, key)
    if not ok:
        return None
    if kind == SESSION_KIND_PROGRESS:
        return forward_proto(request, base_url=base, slice_="session")
    return forward_proto_writes(request, base_url=base,
                                slice_="session")


def _playback_session_key(request):
    """从 PlaybackInfo 请求里取客户端带回的 PlaySessionId。

    来源两处：query 参数 ``PlaySessionId`` 优先，其次已缓存的
    JSON body 同名字段（playback_info 是 async handler，顶部已
    ``await request.body()`` 把原始体读进缓存，此处只读缓存、
    不触发二次读流）。取不到/为空/体不是 JSON 对象 → None
    （按无会话键走用户维度判定）。提取失败绝不外抛。
    """
    try:
        raw = request.query_params.get("PlaySessionId")
    except Exception:  # noqa: BLE001 — 取键失败按无键处理
        raw = None
    if raw and str(raw).strip():
        return str(raw).strip()
    body = getattr(request, "_body", None)
    if body:
        try:
            import json

            data = json.loads(body)
        except Exception:  # noqa: BLE001 — 体非 JSON 按无键处理
            data = None
        if isinstance(data, dict):
            value = data.get("PlaySessionId")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def maybe_forward_playback(request, user, db):
    """playback 片拦截入口（G5）：命中灰度且 Go 健康 → 返回 Go
    的响应；未命中/回落 → 返回 None，调用方走本地现行组装
    （与开关关时逐字一致）。

    调用点只在 ``playback_info`` 顶部（鉴权依赖之后）。判定
    两路（pick_go_proto_playback）：请求带 PlaySessionId →
    会话片黏性判定（与该会话的上报面同侧）；无键 → 按
    user_id 分桶（白名单优先）。转发走读片二态（forward_
    proto）：传输失败/Go 5xx 头出前回落、4xx 权威透传——
    PlaybackInfo 无写库副作用（预建会话除外，见模块头注
    播放片条目）。user 为 None（匿名）且无会话键恒不转发；
    带会话键时 user 为 None 同样不转发（拦截点在鉴权依赖
    之后，匿名到不了这里，此处只是防御）。
    """
    if request is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    key = _playback_session_key(request)
    with _config_session(db) as session:
        ok, base = go_proto_playback_route(
            session, user_id=user_id, session_key=key)
    if not ok:
        return None
    return forward_proto(request, base_url=base, slice_="playback")


def _stream_route(request, user, db):
    """stream 片共用判定：返回 (是否走 Go, base_url)。

    守卫：request/user 缺失、user 无 id → (False, 默认址)
    恒不转发（拦截点在鉴权依赖之后，匿名到不了这里，此处
    只是防御）。会话键提取与 playback 片共用同一实现
    （_playback_session_key：query 的 PlaySessionId 优先、
    其次已缓存 JSON body——流面是 GET，实际只走 query 路）。
    判定异常按关处理（go_proto_stream_route 内已 fail-safe）。
    """
    if request is None or user is None:
        return False, GO_PROTO_BASE_URL_DEFAULT
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False, GO_PROTO_BASE_URL_DEFAULT
    key = _playback_session_key(request)
    with _config_session(db) as session:
        return go_proto_stream_route(
            session, user_id=user_id, session_key=key)


def maybe_forward_stream(request, user, db):
    """stream 片拦截入口·大响应端点（G6）：``video_stream``
    （主流与全部委派形态）、``mounted_item_file``（File）、
    ``download_item``（Download）。命中灰度 → 返回 Go 的
    响应；未命中/回落 → 返回 None，调用方走本地现行组装
    （与开关关时逐字一致）。

    这三处都可能整文件大响应/长流：转发走 stream 专用变体
    （forward_proto_stream：补 Range 头、专用客户端、读片
    二态回落）。
    """
    ok, base = _stream_route(request, user, db)
    if not ok:
        return None
    return forward_proto_stream(request, base_url=base,
                                slice_="stream")


def maybe_forward_stream_small(request, user, db):
    """stream 片拦截入口·小响应端点（G6）：字幕收口点
    ``_serve_subtitle``。判定与大响应端点完全同一（同一
    _stream_route：会话黏性/用户分桶同侧），转发走普通
    ``forward_proto``——字幕响应小、短请求，用共享客户端
    的 30s 读超时与 64 连接池绰绰有余，不占 stream 专用
    池的长连接名额。回落同读片二态。
    """
    ok, base = _stream_route(request, user, db)
    if not ok:
        return None
    return forward_proto(request, base_url=base, slice_="stream")


def maybe_forward_auth(request, db=None, *, user=None):
    """auth 片拦截入口（G7）：命中灰度 → 返回 Go 的响应（或
    Go 不可用时的 502）；未命中 → 返回 None，调用方走本地
    现行签发/吊销（与开关关时逐字一致）。

    两个挂点共用本入口：

    - ``authenticate_by_name`` 顶部（user 不传）：登录前无已
      鉴权用户——全量段与 user 无关直接判定；白名单段按已
      缓存 body 的 Username 查名得 user_id 再判定，解析/查
      名失败恒留 Python（未知用户名永不进 Go）。
    - ``sessions_logout`` 顶部（user 为鉴权依赖给出的当前
      用户）：按其 id 判定（全量段同样与 id 无关）。

    转发走 auth 专用无回落口径（forward_proto_auth）：命中
    后永不回 None 让 Python 重跑签发，防双签（唯一例外是
    派发前体不可转发的护栏）。db 为 None 时自开短会话做判
    定与查名，与 static 片同法。
    """
    if request is None:
        return None
    user_id = getattr(user, "id", None) if user is not None else None
    with _config_session(db) as session:
        if not go_proto_enabled(session):
            # 总开关关先短路：不查名、不判定，与开关关时逐字一致
            # （登录热路径不许多一次查名查询）。
            return None
        if user is None and user_id is None:
            user_id = _auth_user_id_for_username(
                session, _auth_username_from_body(request))
        ok, base = go_proto_auth_route(session, user_id=user_id)
    if not ok:
        return None
    return forward_proto_auth(request, base_url=base)
