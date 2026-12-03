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

G9a 本片**不写任何转发 / 切流逻辑**，不改变任何请求的实际走向；
捕获在响应提交之后做，失败只记日志、不影响主流程。切流网关
（通用族判定＋分面判定＋转发/回落）由 G8 补全在本文件后半段
（「通用网关」节）：判定序写死为**账本路径先查账本族、再查通用
族**，账本路径不落通用族（防同用户双边混写）；本文件只立判定，
账本转发是 G11 翻闸的事，``maybe_forward_biz`` 对账本判定一律
返回 None 留 Python 落账。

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

import hashlib
import json
import logging
import os
import threading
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
        "命中且总闸开时该用户的账本写走 Go）；含特殊标记 * 时"
        "为全量语义：任何可归属用户都走 Go（G11 全量翻闸）"),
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


def parse_ledger_allowlist(raw):
    """账本白名单解析 → (user_id 集合, 全量标记)。

    段 "*" 是全量标记（G11 全量翻闸，用户 2026-12-03 亲令全部
    切 Go）：名单含 "*" 时任何可归属 user_id 都走 Go，补上
    「新注册用户不在名单里、动钱写回落 Python」的口子；"*"
    与具体 id 混写时 "*" 生效。通用族白名单不认此标记，故不
    改 parse_allowlist_users 本体、只在账本判定处叠加解析。
    """
    all_users = False
    if raw is not None:
        for part in str(raw).split(","):
            if part.strip() == "*":
                all_users = True
                break
    return parse_allowlist_users(raw), all_users


def ledger_go_enabled_for(db, user_id) -> bool:
    """账本写面切流判定（G8 用；本片只提供判定，不接线）：

    总闸开 **且** 用户在白名单里 → 走 Go；其余一律走 Python。
    白名单为空＝无人命中（fail-closed：切流粒度是用户整面，
    空白名单时不许整面静默翻过去）。user_id 为 None（不可归属
    写，如查不到订单的回调）恒走 Python。

    全量语义（G11）：白名单含 "*" 时任何可归属 user_id 都命中
    （见 parse_ledger_allowlist）；None 与空名单口径不变，总闸
    关时 "*" 同样不生效——回滚仍是关总闸一键回 Python。
    """
    if user_id is None:
        return False
    try:
        raw = _raw_config(db, KEY_GO_LEDGER_ENABLED).strip().lower()
        if not raw or raw in _FALSE_WORDS:
            return False
        allowlist, all_users = parse_ledger_allowlist(
            _raw_config(db, KEY_GO_LEDGER_ALLOWLIST_USERS))
        return all_users or int(user_id) in allowlist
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
# 通用网关（G8：通用族判定＋分面判定＋转发/回落）
#
# 形态与 go_readapi.py / go_proto.py 同构（config_schema 注册键族
# ＋本模块判定/分桶/转发/回落/打点＋handler 顶部拦截＋store 60s
# 热读 fail-safe 默认关），分桶数学照 go_readapi 的 user_id 桶：
# md5("go_biz:{user_id}") 前 8 位 hex % 100，同一用户恒落同一侧。
#
# 判定序（写死，设计稿 §1.3/§1.4）：
#   1. 账本写面路径（CAPTURE_TABLE 命中）→ 先查账本族判定
#      （ledger_go_enabled_for）：命中 kind="ledger"，未命中
#      kind="python"——账本路径**不落通用族**，账目写不许被
#      通用分桶/econ 面顺手捞去 Go 造成同用户双边混写；
#   2. 其余路径 → 通用族判定：总开关 → 分面启用 → user_id →
#      路径门 → 白名单 → percent 分桶。
#
# 回落口径（设计稿 §1.3，biz 写面比 readapi 严、照 proto writes）：
#   - 读面（GET/HEAD）：传输失败/5xx（响应头出前）回落 Python，
#     4xx 权威透传；
#   - 写面（非账本）：仅未派发（连接/池超时/本地构造失败/体未
#     缓存）可回落；已派发结果未知（派发后传输失败、Go 5xx）
#     回 502＋结构化日志待对账，不重发；
#   - 插件分发面：回落＝返回 None，handler 继续走 Python 插件
#     宿主本地分发（宿主在 api 进程内仍在）。
# ---------------------------------------------------------------------------

KEY_GO_BIZ_ENABLED = "go_biz_enabled"
KEY_GO_BIZ_PERCENT = "go_biz_percent"
KEY_GO_BIZ_ALLOWLIST_USERS = "go_biz_allowlist_users"
KEY_GO_BIZ_ALLOWLIST_PATHS = "go_biz_allowlist_paths"
KEY_GO_BIZ_BASE_URL = "go_biz_base_url"

#: 分面名（顺序即 G8 接线次序）→ 分面启用键。
FACES = ("plugins", "account", "seek", "notify", "admin", "econ")


def _face_key(face: str) -> str:
    return f"go_biz_{face}_enabled"


KEY_GO_BIZ_PLUGINS_ENABLED = _face_key("plugins")
KEY_GO_BIZ_ACCOUNT_ENABLED = _face_key("account")
KEY_GO_BIZ_SEEK_ENABLED = _face_key("seek")
KEY_GO_BIZ_NOTIFY_ENABLED = _face_key("notify")
KEY_GO_BIZ_ADMIN_ENABLED = _face_key("admin")
KEY_GO_BIZ_ECON_ENABLED = _face_key("econ")

GO_BIZ_PERCENT_DEFAULT = 0
GO_BIZ_BASE_URL_DEFAULT = "http://aetrix-go-biz:18084"

BIZ_DESCRIPTIONS = {
    KEY_GO_BIZ_ENABLED: (
        "Go 业务面灰度总开关（默认关；关=业务面全部走 Python "
        "现行组装，一键回滚点）"),
    KEY_GO_BIZ_PERCENT: (
        "Go 业务面灰度比例（0–100，按用户稳定分桶，默认 0）"),
    KEY_GO_BIZ_ALLOWLIST_USERS: (
        "Go 业务面灰度用户白名单（逗号分隔的站内用户 id，"
        "命中即走 Go，优先于比例）"),
    KEY_GO_BIZ_ALLOWLIST_PATHS: (
        "Go 业务面灰度路径门（逗号分隔的分面名或 / 路径前缀，"
        "空=全部灰度面路径）"),
    KEY_GO_BIZ_BASE_URL: (
        "Go 业务面内网地址（默认 http://aetrix-go-biz:18084）"),
    KEY_GO_BIZ_PLUGINS_ENABLED: (
        "Go 业务面·插件分面启用（默认关；未启用=插件分发全走 "
        "Python 宿主，启用后按比例＋白名单分桶）"),
    KEY_GO_BIZ_ACCOUNT_ENABLED: (
        "Go 业务面·账号分面启用（默认关，口径同插件分面）"),
    KEY_GO_BIZ_SEEK_ENABLED: (
        "Go 业务面·求片分面启用（默认关，口径同插件分面）"),
    KEY_GO_BIZ_NOTIFY_ENABLED: (
        "Go 业务面·通知分面启用（默认关，口径同插件分面）"),
    KEY_GO_BIZ_ADMIN_ENABLED: (
        "Go 业务面·管理分面启用（默认关；管理面不走比例爬坡，"
        "白名单＋面内 100 一步到位）"),
    KEY_GO_BIZ_ECON_ENABLED: (
        "Go 业务面·经济读面启用（默认关；账本写面不归本面管，"
        "归账本族单独判定）"),
}

#: 转发给 Go 的请求头名单：鉴权（门户 JWT，Go 按同口径复验）、
#: 内容协商/类型、基址推导用转发头。
_FORWARD_HEADERS = (
    "Authorization", "Accept", "Content-Type",
    "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-For",
    "X-Aetrix-Real-IP-Mark",
)

#: Go 响应头透传名单（逐跳头由 httpx/Starlette 各自处理，
#: 不透传）。
_PASSTHROUGH_HEADERS = (
    "Content-Type", "Content-Length", "ETag", "Last-Modified",
    "Cache-Control", "Accept-Ranges", "Content-Range", "Vary",
    "Expires", "Retry-After",
)


def _bool_config(db, key: str) -> bool:
    """布尔键读取：未配行默认关；0/false/no/off 视为关。"""
    raw = _raw_config(db, key).strip().lower()
    if not raw:
        return False
    return raw not in _FALSE_WORDS


def go_biz_enabled(db=None) -> bool:
    """通用族总开关：未配行默认关（一键全量回滚点）。"""
    return _bool_config(db, KEY_GO_BIZ_ENABLED)


def go_biz_face_enabled(db, face: str) -> bool:
    """分面启用键：面未启用→该面全走 Python；未知面名恒关。"""
    if face not in FACES:
        return False
    return _bool_config(db, _face_key(face))


def go_biz_percent(db=None) -> int:
    """通用族比例（0–100）：未配/非法回默认 0，钳制 [0, 100]。"""
    raw = _raw_config(db, KEY_GO_BIZ_PERCENT).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return GO_BIZ_PERCENT_DEFAULT
    return max(0, min(100, value))


def go_biz_base_url(db=None) -> str:
    """Go biz 内网地址：未配/空回默认服务名地址。"""
    raw = _raw_config(db, KEY_GO_BIZ_BASE_URL).strip()
    return raw or GO_BIZ_BASE_URL_DEFAULT


def bucket_for_user(user_id) -> int:
    """user_id 稳定分桶 0–99：md5("go_biz:{user_id}") 前 8 位
    hex % 100（与 go_readapi 的 user_id 桶同数学、不同命名空间，
    两条灰度互不牵连）。"""
    raw = f"go_biz:{user_id}".encode("utf-8")
    return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100


def _path_allowlist(db) -> frozenset:
    """路径门条目 → frozenset[str]（分面名或 / 路径前缀）。"""
    raw = _raw_config(db, KEY_GO_BIZ_ALLOWLIST_PATHS)
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            out.add(part)
    return frozenset(out)


def _path_scope_ok(db, face, path) -> bool:
    """路径门：未配＝全路径可进；配了须分面名或路径前缀任一
    命中（go_readapi 的端点范围门同口径）。"""
    entries = _path_allowlist(db)
    if not entries:
        return True
    if face and face in entries:
        return True
    if path:
        for entry in entries:
            if entry.startswith("/") and path.startswith(entry):
                return True
    return False


def pick_go_biz(db=None, *, user_id=None, face=None, path=None) -> bool:
    """通用族判定：本次请求是否交给 Go biz。

    判定序：总开关关 → False；分面未启用（传了 face 时）→
    False（面未启用是硬门，白名单也不放行）；无 user_id →
    False；路径门不过 → False；用户白名单命中 → True；其余
    按 user_id 稳定分桶 < 比例。
    """
    if not go_biz_enabled(db):
        return False
    if face is not None and not go_biz_face_enabled(db, face):
        return False
    if user_id is None:
        return False
    if not _path_scope_ok(db, face, path):
        return False
    if user_id in parse_allowlist_users(
            _raw_config(db, KEY_GO_BIZ_ALLOWLIST_USERS)):
        return True
    pct = go_biz_percent(db)
    if pct <= 0:
        return False
    if pct >= 100:
        return True
    return bucket_for_user(user_id) < pct


def go_biz_route(db=None, *, user_id=None, face=None, path=None,
                 method="GET"):
    """热路径一站式判定：返回 (kind, base_url)。

    kind ∈ {"ledger", "go", "python"}，判定序写死（模块头注）：
    账本写面路径先查账本族（命中 "ledger"、未命中 "python"，
    不落通用族）；其余路径查通用族（"go" / "python"）。
    读/判定失败一律 ("python", 默认址)，等价于全关。
    """
    try:
        base = go_biz_base_url(db)
        if path and is_capture_path((method or "GET").upper(), path):
            if ledger_go_enabled_for(db, user_id):
                return "ledger", base
            return "python", base
        if pick_go_biz(db, user_id=user_id, face=face, path=path):
            return "go", base
        return "python", base
    except Exception:  # noqa: BLE001 — 判定异常按关处理
        return "python", GO_BIZ_BASE_URL_DEFAULT


def config_payload(db=None):
    """管理后台读取：当前值 + 默认值。"""
    return {
        "enabled": go_biz_enabled(db),
        "percent": go_biz_percent(db),
        "allowlist_users": sorted(parse_allowlist_users(
            _raw_config(db, KEY_GO_BIZ_ALLOWLIST_USERS))),
        "allowlist_paths": sorted(_path_allowlist(db)),
        "faces": {face: go_biz_face_enabled(db, face)
                  for face in FACES},
        "base_url": go_biz_base_url(db),
        "defaults": {
            "enabled": False,
            "percent": GO_BIZ_PERCENT_DEFAULT,
            "base_url": GO_BIZ_BASE_URL_DEFAULT,
        },
    }


def write_config(db, *, enabled: bool, percent: int,
                 allowlist_users=(), allowlist_paths=(),
                 faces=None, base_url: str = "") -> dict:
    """管理后台写入：走 config_service 的 go_biz 家族校验
    （比例越界抛 ValueError，端点转 400），保存即生效。"""
    from backend import config_service

    values = {
        KEY_GO_BIZ_ENABLED: "true" if enabled else "false",
        KEY_GO_BIZ_PERCENT: str(int(percent)),
        KEY_GO_BIZ_ALLOWLIST_USERS: ",".join(
            str(int(x)) for x in allowlist_users),
        KEY_GO_BIZ_ALLOWLIST_PATHS: ",".join(
            str(x) for x in allowlist_paths),
        KEY_GO_BIZ_BASE_URL: str(base_url or ""),
    }
    for face, on in (faces or {}).items():
        if face in FACES:
            values[_face_key(face)] = "true" if on else "false"
    config_service.save_config(db, values, schema="go_biz",
                               descriptions=BIZ_DESCRIPTIONS)
    return config_payload(db)


# ---------------------------------------------------------------------------
# 网关打点（进程内计数 + 日志；outcome= 口径与 go_readapi/go_proto 同形）
# ---------------------------------------------------------------------------

_COUNTERS = {"hit": 0, "fallback_transport": 0, "fallback_5xx": 0,
             "dispatched_unknown": 0}
_COUNTERS_LOCK = threading.Lock()


def _count(kind):
    with _COUNTERS_LOCK:
        _COUNTERS[kind] = _COUNTERS.get(kind, 0) + 1


def counters():
    """灰度打点快照（命中/传输回退/5xx 回退/已派发结果未知）。"""
    with _COUNTERS_LOCK:
        return dict(_COUNTERS)


# ---------------------------------------------------------------------------
# 网关转发（原始请求转交 Go biz；逐字节保真）
# ---------------------------------------------------------------------------

_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _get_client():
    """到 Go biz 的共享同步客户端（handler 在线程池里跑，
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
    query_string，避免解码再编码把转义改样）。"""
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


def _forward_body(request):
    """返回 (可转发, body)：GET/HEAD 无体恒可转发；带体请求只在
    Starlette 已缓存 body 时原样带上，声明非空体又未缓存 → 不可
    转发（留 Python，防丢体）。与 go_proto 同口径。"""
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


def _passthrough_response(request, resp, face):
    """2xx/3xx/4xx 原样透传（4xx 是 Go 的权威错误，不回落）。"""
    from starlette.responses import StreamingResponse

    passthrough = {}
    for name in _PASSTHROUGH_HEADERS:
        value = resp.headers.get(name)
        if value:
            passthrough[name] = value
    path = _request_target(request)[0]

    def _body():
        import httpx

        try:
            yield from resp.iter_bytes(256 * 1024)
        except httpx.TransportError as exc:
            # 响应头已发出：只结束本流（与 go_relay 同口径）。
            logger.warning(
                "go_biz outcome=stream_aborted face=%s "
                "path=%s: %s", face, path, type(exc).__name__)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001 — 关响应失败不外抛
                pass

    _count("hit")
    logger.info(
        "go_biz outcome=hit face=%s status=%s path=%s",
        face, resp.status_code, path)
    return StreamingResponse(_body(), status_code=resp.status_code,
                             headers=passthrough)


def forward_biz_read(request, *, base_url=None, face="-",
                     client=None):
    """读面转发（二态）：响应头到达前的传输失败与 Go 5xx →
    返回 None 回落 Python；其余状态码与字节原样透传。"""
    import httpx

    base = (base_url or GO_BIZ_BASE_URL_DEFAULT).rstrip("/")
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
            "go_biz outcome=fallback reason=transport face=%s "
            "path=%s: %s", face, path, type(exc).__name__)
        return None
    if resp.status_code >= 500:
        _count("fallback_5xx")
        logger.warning(
            "go_biz outcome=fallback reason=upstream_5xx "
            "face=%s path=%s status=%s",
            face, path, resp.status_code)
        try:
            resp.close()
        except Exception:  # noqa: BLE001 — 关响应失败不外抛
            pass
        return None
    return _passthrough_response(request, resp, face)


def _is_undispatched_transport(exc):
    """写面回落判定：这个传输异常是否属于「请求未派发」。

    未派发＝连接没建起来（ConnectError/ConnectTimeout）、没抢到
    连接池（PoolTimeout）——请求根本没离开本进程，落回 Python
    重跑不会重复写。其余传输异常（读/写超时、连接中途断、协议
    错）都发生在请求已送出之后：Go 可能已经落库，结果未知。
    与 go_proto 的写面分类同口径。
    """
    import httpx

    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.PoolTimeout))


def _unknown_outcome_response():
    """写面已派发结果未知的回话：502＋detail JSON（与 Go 侧错误
    体同形状），不重发、不回落，待结构化日志对账。"""
    from starlette.responses import JSONResponse

    return JSONResponse({"detail": "Bad Gateway"}, status_code=502)


def forward_biz_write(request, *, base_url=None, face="-",
                      client=None):
    """写面转发（三态，与 go_proto 的 forward_proto_writes 同口径）：

    - StreamingResponse：2xx/3xx/4xx 原样透传（4xx 权威）；
    - None：未派发（连接/池/本地构造失败、体不可读）→ 调用方
      落回 Python 本地组装，不会重复写；
    - 502 JSONResponse：已派发结果未知（派发后传输失败、Go
      5xx）→ 不重发、不回落，调用方原样回给客户端待对账。
    """
    import httpx

    ok_body, body = _forward_body(request)
    if not ok_body:
        # 体没读到就没派发：留 Python（与读面同口径）。
        _count("fallback_transport")
        logger.warning(
            "go_biz outcome=fallback reason=unreadable_body "
            "face=%s path=%s", face, _request_target(request)[0])
        return None
    base = (base_url or GO_BIZ_BASE_URL_DEFAULT).rstrip("/")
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
            "go_biz outcome=fallback reason=build_request "
            "face=%s path=%s: %s", face, path, type(exc).__name__)
        return None
    try:
        resp = client.send(req, stream=True)
    except httpx.HTTPError as exc:
        if _is_undispatched_transport(exc):
            _count("fallback_transport")
            logger.warning(
                "go_biz outcome=fallback reason=transport "
                "face=%s path=%s: %s",
                face, path, type(exc).__name__)
            return None
        # 已派发、结果未知：不重发不回落，回 502 待对账。
        _count("dispatched_unknown")
        logger.warning(
            "go_biz outcome=dispatched_unknown reason=transport "
            "face=%s path=%s: %s", face, path, type(exc).__name__)
        return _unknown_outcome_response()
    if resp.status_code >= 500:
        # 响应已到达＝请求已被 Go 处理（或至少受理），写可能已
        # 落库：不回落重跑，回 502 待对账（读面此处是回落）。
        _count("dispatched_unknown")
        logger.warning(
            "go_biz outcome=dispatched_unknown reason=upstream_5xx "
            "face=%s path=%s status=%s",
            face, path, resp.status_code)
        try:
            resp.close()
        except Exception:  # noqa: BLE001 — 关响应失败不外抛
            pass
        return _unknown_outcome_response()
    return _passthrough_response(request, resp, face)


def forward_biz(request, *, base_url=None, face="-", client=None):
    """按方法分派读/写转发：GET/HEAD 走读面二态，其余走写面
    三态。"""
    method = (request.method or "GET").upper()
    if method in ("GET", "HEAD"):
        return forward_biz_read(request, base_url=base_url,
                                face=face, client=client)
    return forward_biz_write(request, base_url=base_url,
                             face=face, client=client)


def maybe_forward_biz(request, user, db, *, face):
    """handler 拦截点一站式入口（handler 顶部、鉴权依赖之后
    调用）：命中灰度且 Go 健康 → 返回 Go 的响应；未命中/判定为
    账本面/转发回落 → 返回 None，调用方走本地现行组装（与开关
    关时逐字一致；写面已派发结果未知时返回 502 响应而非 None，
    调用方原样返回）。

    user 为 None 恒不转发：通用族按 user_id 分桶，无用户无从
    分桶。账本判定（kind="ledger"）本片不接转发：一律返回
    None 留 Python 落账，翻闸是 G11 的事。
    """
    if request is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    if user_id is None:
        return None
    try:
        path = request.url.path
        method = request.method or "GET"
    except Exception:  # noqa: BLE001 — 拿不到路径/方法按未命中
        return None
    kind, base = go_biz_route(db, user_id=user_id, face=face,
                              path=path, method=method)
    if kind != "go":
        return None
    return forward_biz(request, base_url=base, face=face)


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
