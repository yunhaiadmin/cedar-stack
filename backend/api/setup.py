"""管理后台 · 首次运行向导（setup_mode，借鉴 twilight-kotomi）

全新部署没有管理员时，管理后台不再靠「默认 admin/admin 裸奔」：
第一次打开 /admin/ 会被前端送到初始化向导页（/setup），在这里建第一个管理员；
成功后入口**永久关闭**（``setup_completed=True``），此后 POST 直接 403。

两个端点都是免鉴权的——还没有身份可鉴（见
``scripts/check_auth_coverage.py`` 的 PRE_AUTH 登记与
``scripts/check_admin_audit_coverage.py`` 的 EXCEPTIONS 登记）：

- ``GET  /api/admin/setup/status`` → ``{"setup_completed": bool}``
- ``POST /api/admin/setup``         → ``{username, password}`` 建第一个管理员并置旗

安全要点（都是真实会踩到的坑）：

1. **完成后永久 403**：置旗成功后 POST 只认 ``setup_completed``，不再看别的；
2. **防「旗丢了、库里有管理员」**：如果库里已经有 ``is_staff`` 账号但旗没置
   （比如从老版本升级上来、或被人手动删了配置行），视为已完成：自愈补旗并 403，
   不给攻击者留一个「再造一个超级管理员」的洞；
3. **限流**：与管理员登录同口径（8 次/分钟/IP），防字典跑向导入口；
4. **不写第二套建账号逻辑**：复用 ``backend/admin_accounts.py`` 的
   ``validate_username / check_password_strength / upsert_admin``；
5. **部署者凭据（P0-4 + 初始化码双轨）**：向导 POST 必须携带部署者凭据
   ``bootstrap_token``，防未初始化时被任意访问者抢占管理员。凭据双轨：
   部署者显式设置 ``SETUP_BOOTSTRAP_TOKEN`` 时以它为准（强口径，码模式
   关闭）；未设置时服务自生成一次性随机初始化码，写日志（醒目分隔行）
   并落盘 ``/data/setup_code.txt``（路径可由 ``AETRIX_SETUP_CODE_FILE``
   覆盖），向导改输该码，码一次性、建完管理员即删文件作废。两种口径
   都不保留「无凭据放行」，抢注窗口不存在（GET status 只读端点不受
   凭据影响，另回 ``bootstrap_mode`` 供前端提示部署者去哪拿凭据）；
6. **跨进程互斥（P0-5）**：``threading.Lock`` 只在进程内有效，多 worker 下
   两个进程可同时通过检查并创建不同用户名的管理员。改用 PG advisory lock
   （SQLite 沿用进程内锁）把「检查→创建→置旗」做成临界区。
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend import models
from backend.admin_accounts import (
    AdminAccountError,
    check_password_strength,
    upsert_admin,
    validate_username,
)
from backend.authlog import client_ip as log_ip, record_event, user_agent
from backend.database import get_db
from backend.ratelimit import check_rate_limit, client_ip

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/setup", tags=["管理后台·首次运行向导"])

SETUP_COMPLETED_KEY = "setup_completed"
SETUP_COMPLETED_DESC = "首次运行向导是否已完成（True 后初始化入口永久关闭）"

# P0-4 修复：一次性 bootstrap token。
# 部署时通过环境变量 SETUP_BOOTSTRAP_TOKEN 注入（受保护渠道交付，如密钥管理/部署脚本），
# 向导 POST 必须携带一致的 token 才能建第一个管理员。成功后入口永久关闭，token 自然失效。
# 该变量为新装必填：未设置时 fail-closed，POST 一律 403（旧行为是无凭据放行，
# 新装部署在部署者配置 token 前存在抢注窗口，故不再兼容放行）。已完成初始化的
# 实例不受影响：POST 本就因 setup_completed 永久 403，管理员走正常登录。
def _bootstrap_token() -> str:
    return (os.getenv("SETUP_BOOTSTRAP_TOKEN") or "").strip()


# 初始化码双轨（部署体验，插件体系一期）：未配置 SETUP_BOOTSTRAP_TOKEN
# 时启用。码只在「尚无管理员」期间存在，建完即删；比对走
# secrets.compare_digest；生成/读取的并发用独占创建收敛到一份。
def _setup_code_path() -> str:
    return (os.getenv("AETRIX_SETUP_CODE_FILE") or "").strip() \
        or "/data/setup_code.txt"


def get_or_create_setup_code() -> str:
    """取当前初始化码；不存在则生成一份并醒目写日志 + 落盘。"""
    import secrets as _secrets

    path = _setup_code_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            existing = fh.read().strip()
        if existing:
            return existing
    except OSError:
        pass
    code = _secrets.token_urlsafe(18)
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(code + "\n")
    except FileExistsError:
        # 并发下别人先写了：以盘上那份为准
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read().strip() or code
        except OSError:
            return code
    except OSError:
        logger.warning("初始化码落盘失败（%s），仅以日志为准", path,
                       exc_info=True)
    logger.warning(
        "\n==================== Aetrix 初始化码 ====================\n"
        "首次运行向导初始化码：%s\n"
        "（未配置 SETUP_BOOTSTRAP_TOKEN 时凭此码建第一个管理员；"
        "码同时保存在 %s，建完即作废）\n"
        "==========================================================",
        code, path)
    return code


def _discard_setup_code() -> None:
    try:
        os.remove(_setup_code_path())
    except OSError:
        pass


# P0-5 修复：跨进程的 setup 互斥锁。
# threading.Lock 只在进程内有效；多 worker 下两个进程可同时通过 is_setup_completed
# 检查，各自 upsert 不同用户名的管理员。改用 PG advisory lock（跨进程）；
# SQLite（测试/单机）沿用进程内锁。
_setup_thread_lock = threading.Lock()
# pg_advisory_lock 的 64 位 key：由固定字符串派生，避免与其他锁冲突
_SETUP_PG_LOCK_KEY = int.from_bytes(
    hashlib.sha256(b"aetrix-setup-first-admin").digest()[:8], "big", signed=True
)


def _is_postgres(db: Session) -> bool:
    try:
        return db.bind.dialect.name == "postgresql"
    except Exception:
        return False


class _SetupLock:
    """跨进程 setup 互斥锁（上下文管理器）。"""

    def __init__(self, db: Session):
        self.db = db
        self._pg_locked = False

    def __enter__(self):
        if _is_postgres(self.db):
            # 会话级 advisory lock，跨进程互斥；finally 里显式解锁
            self.db.execute(
                text("SELECT pg_advisory_lock(:k)"), {"k": _SETUP_PG_LOCK_KEY}
            )
            self._pg_locked = True
        else:
            _setup_thread_lock.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._pg_locked:
            try:
                self.db.execute(
                    text("SELECT pg_advisory_unlock(:k)"), {"k": _SETUP_PG_LOCK_KEY}
                )
            except Exception:
                # 解锁失败不影响已完成的操作；连接归还池前会清理
                logger.warning("setup advisory lock 解锁失败", exc_info=True)
            self._pg_locked = False
        else:
            _setup_thread_lock.release()
        return False


def is_setup_completed(db: Session) -> bool:
    """向导是否已完成。

    两个真相源：``setup_completed`` 配置旗，以及库里是否已有管理员。
    库里已有管理员但旗没置 = 老版本升级/配置行丢失，视为已完成并自愈补旗，
    防止向导入口在已有管理员的部署上被重新打开。
    """
    row = db.query(models.SystemConfig).filter(
        models.SystemConfig.key == SETUP_COMPLETED_KEY
    ).first()
    if row and (row.value or "").strip().lower() == "true":
        return True
    has_admin = (
        db.query(models.WebUser.id)
        .filter(models.WebUser.is_staff.is_(True))
        .first()
        is not None
    )
    if has_admin:
        # 自愈：管理员已存在，补旗，避免入口悬空
        if row:
            row.value = "true"
        else:
            db.add(models.SystemConfig(
                key=SETUP_COMPLETED_KEY, value="true", description=SETUP_COMPLETED_DESC,
            ))
        db.commit()
        logger.warning("setup_completed 旗缺失但库里已有管理员：已自愈补旗，向导入口保持关闭")
        return True
    return False


def _mark_setup_completed(db: Session) -> None:
    row = db.query(models.SystemConfig).filter(
        models.SystemConfig.key == SETUP_COMPLETED_KEY
    ).first()
    if row:
        row.value = "true"
    else:
        db.add(models.SystemConfig(
            key=SETUP_COMPLETED_KEY, value="true", description=SETUP_COMPLETED_DESC,
        ))
    db.commit()


@router.get("/status")
def setup_status(db: Session = Depends(get_db)) -> dict:
    """向导状态：前端进 /admin/ 前先问一次，决定去向导页还是登录页。"""
    completed = is_setup_completed(db)
    mode = "token" if _bootstrap_token() else "code"
    if not completed and mode == "code":
        # 码模式下提前生成：部署者打开向导时码已在日志与盘上可取
        get_or_create_setup_code()
    return {"setup_completed": completed, "bootstrap_mode": mode}


class SetupRequest(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)
    # P0-4：一次性 bootstrap token。部署时通过 SETUP_BOOTSTRAP_TOKEN 环境变量注入
    # （新装必填）；请求必须携带一致的 token，否则 403；服务端未配置该变量时
    # fail-closed，POST 一律 403。
    bootstrap_token: str | None = Field(default=None, max_length=256)


@router.post("")
def setup_first_admin(
    http_request: Request,
    request: SetupRequest,
    db: Session = Depends(get_db),
) -> dict:
    """建第一个管理员并永久关闭向导入口。完成后再次调用一律 403。"""
    ip = client_ip(http_request)

    # P1-2 修复：限流必须在凭据校验之前，所有尝试（含失败的 token 试探）
    # 都先过限流，防止无限试探与审计表被刷爆。
    allowed, retry_after = check_rate_limit(f"admin_setup:{ip}", 8, 60)
    if not allowed:
        record_event(
            db, username=request.username.strip(), ip=log_ip(http_request),
            agent=user_agent(http_request), success=False, reason="admin_setup_failed",
            detail=f"尝试过于频繁，已限流（{retry_after}s）",
        )
        raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")

    # P0-4 + 初始化码双轨：部署者凭据。两种口径都要求请求携带凭据，
    # 不保留无凭据放行：
    # - 配了 SETUP_BOOTSTRAP_TOKEN → 强口径，以它为准，码模式关闭；
    # - 没配 → 服务自生成的初始化码（日志 + /data/setup_code.txt）。
    import secrets

    expected_token = _bootstrap_token()
    provided = (request.bootstrap_token or "").strip()
    if expected_token:
        credential_ok = bool(provided) and secrets.compare_digest(
            provided, expected_token)
        fail_detail = "bootstrap token 缺失或错误"
        fail_message = "初始化需要部署者凭据（bootstrap token）"
    else:
        credential_ok = bool(provided) and secrets.compare_digest(
            provided, get_or_create_setup_code())
        fail_detail = "初始化码缺失或错误"
        fail_message = ("初始化需要初始化码（见服务器日志或 "
                        "/data/setup_code.txt）")
    if not credential_ok:
        record_event(
            db, username=request.username.strip(), ip=log_ip(http_request),
            agent=user_agent(http_request), success=False, reason="admin_setup_failed",
            detail=fail_detail,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=fail_message,
        )

    # （限流检查已移到本函数开头，见 P1-2）

    # P0-5 修复：跨进程互斥。threading.Lock 只在进程内有效，多 worker 下
    # 两个进程可同时通过 is_setup_completed 检查并各自创建不同用户名的管理员。
    # 现在用 PG advisory lock（SQLite 沿用进程内锁）把"检查→创建→置旗"做成临界区。
    with _SetupLock(db):
        if is_setup_completed(db):
            record_event(
                db, username=request.username.strip(), ip=log_ip(http_request),
                agent=user_agent(http_request), success=False, reason="admin_setup_failed",
                detail="初始化已完成，入口已关闭",
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="初始化已完成：向导入口已永久关闭",
            )

        try:
            username = validate_username(request.username)
            check_password_strength(request.password)
        except AdminAccountError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        try:
            user, created, _applied = upsert_admin(db, username, password=request.password)
        except AdminAccountError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        _mark_setup_completed(db)
        _discard_setup_code()  # 初始化码一次性：建完即作废
        user_id = user.id

    record_event(
        db, username=username, user_id=user_id, ip=log_ip(http_request),
        agent=user_agent(http_request), success=True, reason="admin_setup",
        detail="首次运行向导创建第一个管理员" if created else "首次运行向导（账号已存在，已升级为管理员）",
    )
    logger.info("首次运行向导完成：管理员 %r 已就绪，向导入口永久关闭", username)
    return {"ok": True, "username": username, "setup_completed": True}
