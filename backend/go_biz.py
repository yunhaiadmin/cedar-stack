# -*- coding: utf-8 -*-
"""Go 账本写面灰度接线骨架（迁移第 6 步 S7 灰度，G9a 影子捕获片）。

只含三样东西，不多不少：

1. **账本判定**——读 ``go_ledger_*`` 三键（``store`` 热读 60s、
   fail-safe 全关，与 ``go_readapi.py`` / ``go_relay.py`` 同形态：
   读取唯一实现、判定函数、无行＝关）；
2. **捕获钩子**——当 ``go_ledger_shadow`` 为真时，把一条已落账的
   账本写操作追加到共享卷上的 JSONL 操作流，供 G9b 的影子驱动喂
   给 ``cmd/ledger-shadow`` 重放；
3. **判定序**——可归属写按用户查白名单；不可归属写（易支付回调）
   按 ``out_trade_no`` 查订单归属（一次主键只读查询，查不到订单
   仍捕获、``user_id`` 留空，驱动在重放时按影子库再归属）。

本片**不写任何转发 / 切流逻辑**（切流是 G8 的事），不改变任何
请求的实际走向；捕获在响应提交之后做，失败只记日志、不影响主流程。

捕获清单（50 条，方法＋路径模板）＝ Go biz 写面中命中 S7 影子
diff 28 张表的全部 HTTP 入口，逐条按 Go handler 的实际写表与
Python 路由装饰器双边核对过（见模块末尾 ``CAPTURE_TABLE`` 注释
与 ``tests/test_go_biz_shadow_capture.py``）。其中两条 GET 例外，
不属设计稿 §4.2 的 POST/PUT/DELETE 口径，但确会写账，必须捕：

- ``GET /api/user/wallet/gift-codes``——列表前做惰性过期礼品码
  退款（写 ``wallet_ledger`` credit）；
- ``GET|POST /api/user/economy/payment/notify`` 与
  ``GET|POST /api/user/wallet/topup/notify``——易支付回调本身就
  是 GET-or-POST（``api_route`` 双方法），回调即履约入账。

有意不捕获的（写在 ``EXCLUDED_NOTES`` 里备查）：

- 纯配置写（经济/钱包/券/试用/提醒设置等）：只写
  ``system_configs``，配置漂移是 G9b 分流的事，不进账本操作流；
- 纯读 / 预览 / 报价面（券报价、团队预览、兑换预览）；
- ``GET /api/user/economy/payment/return``：只展示支付结果，不履约；
- 计划增改删（``subscription_plans`` 不在 28 张影子表内；删除只
  读 ``subscription_orders`` 做占用 guard，不写）；
- 非 HTTP 写面（不在捕获流里，属 G9c 夹具 / diff 分流范围）：
  自动续费（``auto_renew.py:_renew_one`` 的钱包扣款）、后台提醒
  任务（``reminders.py`` 写 ``subscription_reminders`` 去重行）、
  返利结算后台扫尾（若有）。

操作流格式（与 ``cmd/ledger-shadow`` 的 ``op`` 结构逐字对口，
Go 侧 ``json.Unmarshal`` 会忽略未知字段）：

    {"method": ..., "path": ..., "body": ..., "content_type": ...,
     "user_id": ..., "ts": ...}

- ``path`` 含查询串（回调 GET 的 ``out_trade_no`` 等全在查询串里）；
- ``body`` 是请求原文（JSON 或表单原文，不做解析、不做脱敏——
  账本写面请求体不含活凭据）；
- **不存原始 Authorization**（设计稿 §4.2／parent 裁定）：门户
  access JWT 只有 120 分钟时效，存原文会把重放节奏绑在凭据时效
  上，且活凭据落盘是无谓的风险面；驱动按 ``user_id`` 用生产
  ``SECRET_KEY`` 现签一枚 access JWT（G9b 的驱动自签扩展，
  op 的 ``authorization`` 字段保留给 S7 夹具）；
- ``user_id``：已鉴权请求取 JWT 的 ``sub``（管理面记管理员 id）；
  易支付回调无站内凭据，按 ``out_trade_no`` 查订单归属，查不到
  留 ``null``、只存 body 原文即可重放（影子库副本含同一商户 key，
  验签自洽）；
- ``ts``：UTC ISO-8601（``...Z``），仅作时序与轮转依据，不参与
  重放判定（驱动按 ``-ts`` 模式处理）。

落点：``/data/ledger-shadow/ops.jsonl``（``aetrix_data`` 共享卷，
api 与 go-biz 任务容器同见；单写者＝只有 aetrix-api 写 /api 面，
``O_APPEND`` 追加写安全），权限 600，按周轮转（见
``scripts/rotate_ledger_shadow.py``；翻闸后封存，长跑结束前不删）。
"""

import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import parse_qs

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 配置键（config_schema.py 的 GO_LEDGER_CONFIG_SCHEMA 登记，G0 已落地）
# ---------------------------------------------------------------------------

KEY_GO_LEDGER_ENABLED = "go_ledger_enabled"
KEY_GO_LEDGER_ALLOWLIST_USERS = "go_ledger_allowlist_users"
KEY_GO_LEDGER_SHADOW = "go_ledger_shadow"

DESCRIPTIONS = {
    KEY_GO_LEDGER_ENABLED: (
        "Go 账本写面切流总闸（不设 percent，切换粒度＝用户整面；"
        "默认关，关=账本写面全部走 Python 落账）"),
    KEY_GO_LEDGER_ALLOWLIST_USERS: (
        "Go 账本写面灰度用户白名单（逗号分隔的站内用户 id，"
        "命中且总闸开时该用户的账本写走 Go）"),
    KEY_GO_LEDGER_SHADOW: (
        "Go 账本写面影子捕获开关（开=把 Python 已落账的账本写请求"
        "追加进 /data/ledger-shadow/ops.jsonl 操作流）"),
}

_FALSE_WORDS = ("0", "false", "no", "off")

# ---------------------------------------------------------------------------
# 操作流落点
# ---------------------------------------------------------------------------

#: 共享卷上的操作流文件（aetrix_data 卷，api 与 go-biz 同见）。
OPS_DIR = os.environ.get("LEDGER_SHADOW_DIR", "/data/ledger-shadow")
OPS_FILE = os.environ.get("LEDGER_SHADOW_OPS_FILE",
                          os.path.join(OPS_DIR, "ops.jsonl"))

#: 操作流目录与文件权限（设计稿 §4.2：文件 600）。
OPS_DIR_MODE = 0o700
OPS_FILE_MODE = 0o600

#: 单条捕获正文上限（账本写面请求体都很小；超限说明请求异常，
#: 跳过捕获并记日志，不写截断行——截断行重放会造成假差异）。
MAX_BODY_BYTES = 65536

#: 易支付回调两路（无站内凭据，按 out_trade_no 查订单归属）。
NOTIFY_PAYMENT_PATH = "/api/user/economy/payment/notify"
NOTIFY_TOPUP_PATH = "/api/user/wallet/topup/notify"


# ---------------------------------------------------------------------------
# 捕获清单：50 条（方法，路径模板；{} 段匹配任意一段）
#
# 来源：Go biz 写面中命中 S7 影子 diff 28 张表的全部 HTTP 入口，
# 逐条按 handler 实际写表（含 helper 内写表）与 Python 路由装饰器
# 双边核对。模板段 {} 对应路径参数（订单号、券 id、成员 id 等），
# 捕获时写原文路径（不归一化），驱动按原文重放。
#
# 注意：{} 段会误吞同形字面路径——``PUT /api/admin/economy/coupons/settings``
# （券配置写）与 ``PUT /api/admin/economy/coupons/{coupon_id}`` 同形，
# 但前者是排除在外的配置写，必须显式排除（见 EXCLUDED_PATHS）。
# 其余模板经核查无同形真实路由碰撞。
# ---------------------------------------------------------------------------

CAPTURE_TABLE: tuple[tuple[str, str], ...] = (
    # -- 用户面：订阅下单与回调（订阅单 / 钱包流水 / 返利计提）--
    ("POST", "/api/user/economy/payment/order"),
    ("GET", NOTIFY_PAYMENT_PATH),
    ("POST", NOTIFY_PAYMENT_PATH),
    # -- 用户面：钱包充值单与回调（充值单 / 钱包流水）--
    ("POST", "/api/user/wallet/topup/orders"),
    ("GET", NOTIFY_TOPUP_PATH),
    ("POST", NOTIFY_TOPUP_PATH),
    # -- 用户面：钱包直接写（订阅直付 / 兑换码 / 礼品码）--
    ("POST", "/api/user/wallet/pay-subscription"),
    ("POST", "/api/user/wallet/redeem"),
    ("POST", "/api/user/wallet/gift-codes"),
    ("GET", "/api/user/wallet/gift-codes"),  # 惰性过期礼品码退款（写账）
    ("POST", "/api/user/membership/redeem"),
    # -- 用户面：流量（交换日志 / 购流量扣款）--
    ("POST", "/api/user/traffic/exchange"),
    ("POST", "/api/user/traffic/buy-balance"),
    # -- 用户面：邀请与试用（试用码 / 试用发放 / 邀请码）--
    ("POST", "/api/user/invite/trial-codes"),
    ("POST", "/api/user/invite/trial-codes/claim"),
    ("POST", "/api/user/invite/my-code/regenerate"),
    # -- 用户面：代理进货（代理购买 / 销售 / 余额流水）--
    ("POST", "/api/user/agent/purchase"),
    # -- 用户面：团队（团队购买 / 成员增删 / 改名）--
    ("POST", "/api/user/teams/purchase"),
    ("POST", "/api/user/teams/members"),
    ("DELETE", "/api/user/teams/members/{member_user_id}"),
    ("PUT", "/api/user/teams/name"),
    # -- 用户面：追剧订阅（emby_series_follows）--
    ("POST", "/api/user/series-follows"),
    ("DELETE", "/api/user/series-follows/{series_item_id}"),
    # -- 管理面：钱包调账与订单（钱包流水 / 订阅单 / 返利）--
    ("POST", "/api/admin/economy/wallet/adjust"),
    ("POST", "/api/admin/economy/orders/{order_id}/close"),
    ("POST", "/api/admin/economy/orders/{order_id}/refund"),
    ("POST", "/api/admin/economy/orders/{order_id}/mark-paid"),
    ("POST", "/api/admin/economy/wallet/rebate-reversals/{accrual_id}/retry"),
    ("POST", "/api/admin/economy/wallet/rebate-reversals/{accrual_id}/waive"),
    ("POST", "/api/admin/invite/rebates/settle"),
    ("POST", "/api/admin/economy/expiry-reminders/run"),
    ("POST", "/api/admin/users/{user_id}/subscriptions"),
    # -- 管理面：兑换码批（registration_codes）--
    ("POST", "/api/admin/registration-codes/batches/{batch_id}/disable"),
    ("POST", "/api/admin/registration-codes/generate"),
    ("PATCH", "/api/admin/registration-codes/{code_id}"),
    ("DELETE", "/api/admin/registration-codes/{code_id}"),
    ("POST", "/api/admin/registration-codes/whitelist-accounts/{user_id}/revoke"),
    # -- 管理面：券（coupon_codes）--
    ("POST", "/api/admin/economy/coupons"),
    ("PUT", "/api/admin/economy/coupons/{coupon_id}"),
    ("DELETE", "/api/admin/economy/coupons/{coupon_id}"),
    # -- 管理面：代理等级与代理（agent_levels / agents / 余额流水）--
    ("POST", "/api/admin/agents/levels"),
    ("PATCH", "/api/admin/agents/levels/{level_id}"),
    ("DELETE", "/api/admin/agents/levels/{level_id}"),
    ("POST", "/api/admin/agents"),
    ("PATCH", "/api/admin/agents/{agent_id}"),
    ("POST", "/api/admin/agents/{agent_id}/balance"),
    # -- 管理面：团队配置与激活（teams）--
    ("PUT", "/api/admin/teams/config"),
    ("POST", "/api/admin/teams/{team_id}/activate"),
    # -- 管理面：推广员（invite_promoter_profiles）--
    ("PUT", "/api/admin/invite/promoters/{user_id}"),
    # -- 管理面：追剧订阅取消（emby_series_follows）--
    ("POST", "/api/admin/series-follows/{follow_id}/cancel"),
)

# 按（方法，首段）建索引：非账本面请求一次查表即放行，不逐条比对。
_CAPTURE_INDEX: dict[tuple[str, str], list[tuple[str, str]]] = {}
for _method, _template in CAPTURE_TABLE:
    _parts = tuple(p for p in _template.split("/") if p)
    _key = (_method, _parts[1] if len(_parts) > 1 else "")
    _CAPTURE_INDEX.setdefault(_key, []).append((_method, _template))


# 显式排除：与捕获模板同形、但属于排除类别（配置写）的真实路由。
# {} 段匹配是纯形态的，分不清字面段与参数段，只能白名单排除。
EXCLUDED_PATHS: frozenset[tuple[str, str]] = frozenset({
    # 券配置写（system_configs），与 PUT /coupons/{coupon_id} 同形。
    ("PUT", "/api/admin/economy/coupons/settings"),
})


def _split_path(path: str) -> tuple[str, ...]:
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return tuple(p for p in path.split("/") if p)


def _template_matches(template: str, path: str) -> bool:
    t_parts = _split_path(template)
    p_parts = _split_path(path)
    if len(t_parts) != len(p_parts):
        return False
    for t_seg, p_seg in zip(t_parts, p_parts):
        if t_seg.startswith("{") and t_seg.endswith("}"):
            if not p_seg:
                return False
            continue
        if t_seg != p_seg:
            return False
    return True


def is_capture_path(method: str, path: str) -> bool:
    """（方法，路径）是否在账本写面捕获清单里。"""
    normalized = path.rstrip("/") if len(path) > 1 else path
    if (method, normalized) in EXCLUDED_PATHS:
        return False
    parts = _split_path(path)
    key = (method, parts[1] if len(parts) > 1 else "")
    for _method, template in _CAPTURE_INDEX.get(key, ()):  # noqa: B007
        if _method == method and _template_matches(template, path):
            return True
    return False


def _notify_kind(path: str):
    """易支付回调归属：'payment' / 'topup'，非回调返回 None。"""
    if path == NOTIFY_PAYMENT_PATH:
        return "payment"
    if path == NOTIFY_TOPUP_PATH:
        return "topup"
    return None


# ---------------------------------------------------------------------------
# 配置（SystemConfig 热读，fail-safe 回默认；无行＝全关）
# ---------------------------------------------------------------------------

def _raw_config(db, key: str) -> str:
    if db is None:
        return ""
    try:
        from backend.integrations import store
        return str(store.get_value(db, key, "") or "")
    except Exception:  # noqa: BLE001 — 配置读失败回默认关，不打挂读路径
        return ""


def is_ledger_shadow_enabled(db=None) -> bool:
    """影子捕获总开关：未配行默认关；0/false/no/off 视为关。"""
    raw = _raw_config(db, KEY_GO_LEDGER_SHADOW).strip().lower()
    if not raw:
        return False
    return raw not in _FALSE_WORDS


def parse_allowlist_users(raw) -> set:
    """白名单原文（逗号分隔的 user_id）→ int 集合；非法段跳过。"""
    users = set()
    if raw is None:
        return users
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            users.add(int(part))
        except (TypeError, ValueError):
            continue
    return users


def ledger_go_enabled_for(db, user_id) -> bool:
    """账本写面切流判定（G8 用；本片只提供判定，不接线）：

    总闸开 **且** 用户在白名单里 → 走 Go；其余一律走 Python。
    白名单为空＝无人命中（fail-closed：切流粒度是用户整面，
    空白名单时不许整面静默翻过去）。user_id 为 None（不可归属
    写，如查不到订单的回调）恒走 Python。
    """
    if user_id is None:
        return False
    try:
        raw = _raw_config(db, KEY_GO_LEDGER_ENABLED).strip().lower()
        if not raw or raw in _FALSE_WORDS:
            return False
        allowlist = parse_allowlist_users(
            _raw_config(db, KEY_GO_LEDGER_ALLOWLIST_USERS))
        return int(user_id) in allowlist
    except Exception:  # noqa: BLE001 — 判定失败回 Python，不打挂请求
        return False


# ---------------------------------------------------------------------------
# 归属判定（判定序：JWT → 回调订单归属 → None）
# ---------------------------------------------------------------------------

def _parse_out_trade_no(body: bytes, query: bytes):
    """从回调正文（表单）或查询串里取 out_trade_no。"""
    for raw in (query, body):
        if not raw:
            continue
        try:
            parsed = parse_qs(raw.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 — 解析失败即当无此参数
            continue
        values = parsed.get("out_trade_no")
        if values and values[0]:
            return values[0]
    return None


def resolve_callback_user_id(db, kind: str, body: bytes, query: bytes):
    """易支付回调归属：按 out_trade_no 一次主键只读查询找订单主人。

    - payment：``SubscriptionOrder.order_id == out_trade_no``
     （订阅单的键列是 ``order_id``，见 api/economy.py 的回调）；
    - topup：``WalletTopupOrder.order_no == out_trade_no``
      （见 api/wallet.py 的充值回调）。
    查不到订单返回 None（仍捕获、user_id 留空；驱动在重放时按
    影子库再归属）。任何异常返回 None，不打挂主流程。
    """
    if db is None or kind not in ("payment", "topup"):
        return None
    out_trade_no = _parse_out_trade_no(body, query)
    if not out_trade_no:
        return None
    try:
        from backend import models
        if kind == "payment":
            row = db.query(models.SubscriptionOrder.user_id).filter(
                models.SubscriptionOrder.order_id == out_trade_no).first()
        else:
            row = db.query(models.WalletTopupOrder.user_id).filter(
                models.WalletTopupOrder.order_no == out_trade_no).first()
        return int(row[0]) if row is not None else None
    except Exception:  # noqa: BLE001 — 归属查失败不影响捕获本身
        logger.warning("ledger-shadow 回调归属查询失败 kind=%s",
                       kind, exc_info=True)
        return None


def resolve_capture_user_id(scope, db, body: bytes, query: bytes):
    """捕获行的 user_id 归属（判定序）：

    1. Authorization Bearer JWT → ``security.resolve_jwt_user_id``
      （纯解码、不查库；管理面记管理员 id）；
    2. 易支付回调（无站内凭据）→ 按 out_trade_no 查订单归属；
    3. 都查不到 → None（仍捕获，驱动重放时再归属）。
    """
    headers = dict(
        (k.decode("latin-1").lower(), v.decode("latin-1"))
        for k, v in scope.get("headers", []))
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            from backend import security
            user_id = security.resolve_jwt_user_id(auth[7:].strip())
        except Exception:  # noqa: BLE001 — JWT 解析失败走下一步归属
            user_id = None
        if user_id is not None:
            return user_id
    kind = _notify_kind(scope.get("path", "") or "")
    if kind is not None:
        return resolve_callback_user_id(db, kind, body, query)
    return None


# ---------------------------------------------------------------------------
# 捕获写盘
# ---------------------------------------------------------------------------

def build_op(method: str, path: str, body: bytes, content_type: str,
             user_id) -> dict:
    """拼一条操作流记录（字段顺序与设计稿 §4.2 一致）。"""
    return {
        "method": method,
        "path": path,
        "body": body.decode("utf-8", errors="replace"),
        "content_type": content_type or "",
        "user_id": user_id,
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def capture_ledger_op(op: dict) -> bool:
    """把一条操作记录追加进共享卷 JSONL 操作流。

    成功返回 True；任何失败记 warning 返回 False，**永不抛异常**
    （调用方在主流程之后调，绝不能反噬已提交的响应）。
    文件不存在时创建并置 600；已存在的文件每次追加时也校正为 600。
    """
    try:
        line = (json.dumps(op, ensure_ascii=False, separators=(",", ":"))
                + "\n").encode("utf-8")
        os.makedirs(OPS_DIR, mode=OPS_DIR_MODE, exist_ok=True)
        fd = os.open(OPS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                     OPS_FILE_MODE)
        try:
            os.fchmod(fd, OPS_FILE_MODE)
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except Exception:  # noqa: BLE001 — 捕获失败只记日志，不影响主流程
        logger.warning("ledger-shadow 捕获写盘失败 op=%s",
                       {k: op.get(k) for k in ("method", "path", "user_id")},
                       exc_info=True)
        return False


# ---------------------------------------------------------------------------
# 中间件：纯 ASGI（与 AdminWriteAuditMiddleware 同一手法——@app.middleware
# 的 BaseHTTPMiddleware 会整包缓冲响应体，不适合只做“响应后追加一行”
# 的活；纯 ASGI 只转发消息、不碰响应体）。
# ---------------------------------------------------------------------------

class LedgerShadowCaptureMiddleware:
    """账本写面影子捕获中间件（G9a）。

    行为：
    - 非清单路径：零开销透传（不读请求体、不开 DB 会话）；
    - 清单路径：先读影子开关（热缓存键，60s TTL；关时透传）；
    - 影子开时：读请求体（超 64KiB 则跳过捕获、仍透传）、调应用、
      响应提交后按状态码定夺——2xx/4xx 追加一行，5xx/异常不进流
      （事务已回滚，影子重放反而可能成功、造成假差异）；
    - 任何一步异常都只记日志，绝不改变响应、绝不抛到主流程。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "")
        path = scope.get("path", "") or ""
        if not is_capture_path(method, path):
            await self.app(scope, receive, send)
            return

        # 影子关时透传（开一次短会话读热缓存键；缓存命中不碰 DB）。
        try:
            from backend.database import SessionLocal
            with SessionLocal() as db:
                if not is_ledger_shadow_enabled(db):
                    await self.app(scope, receive, send)
                    return
        except Exception:  # noqa: BLE001 — 开关读失败＝当关处理，透传
            logger.warning("ledger-shadow 开关读取失败，透传", exc_info=True)
            await self.app(scope, receive, send)
            return

        # 读请求体（带上限；超限则跳过捕获、把剩余正文留给应用原样读）。
        cached_messages: list = []
        total = 0
        oversized = False
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                break
            chunk = message.get("body", b"") or b""
            if not oversized:
                cached_messages.append(message)
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    oversized = True
                    break
            if not message.get("more_body", False):
                break

        replay_index = 0

        async def receive_wrapper():
            nonlocal replay_index
            if replay_index < len(cached_messages):
                message = cached_messages[replay_index]
                replay_index += 1
                return message
            return await receive()

        status_holder: dict = {}

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                status_holder["status"] = message.get("status")
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            status = status_holder.get("status")
            if status is None or status >= 500:
                # 5xx / 异常：未落账，不进操作流（单独记一行备查）。
                if status is not None:
                    logger.debug(
                        "ledger-shadow 跳过 5xx op=%s %s status=%s",
                        method, path, status)
                return
            if oversized:
                logger.warning(
                    "ledger-shadow 跳过超大正文 op=%s %s bytes>%s",
                    method, path, MAX_BODY_BYTES)
                return
            try:
                body = b"".join(
                    m.get("body", b"") or b"" for m in cached_messages)
                query = scope.get("query_string", b"") or b""
                full_path = path
                if query:
                    full_path = path + "?" + query.decode(
                        "utf-8", errors="replace")
                headers = dict(
                    (k.decode("latin-1").lower(), v.decode("latin-1"))
                    for k, v in scope.get("headers", []))
                from backend.database import SessionLocal
                with SessionLocal() as db:
                    user_id = resolve_capture_user_id(
                        scope, db, body, query)
                    op = build_op(method, full_path, body,
                                  headers.get("content-type", ""), user_id)
                capture_ledger_op(op)
            except Exception:  # noqa: BLE001 — 捕获失败不影响已提交的响应
                logger.warning("ledger-shadow 捕获失败 op=%s %s",
                               method, path, exc_info=True)
