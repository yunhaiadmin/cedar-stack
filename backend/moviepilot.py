"""MoviePilot 客户端：把求片变成它的订阅，让片子真的被搜索下载

MoviePilot（`jxxghp/MoviePilot`）只用一把钥匙：面板「设定 → 系统」里的
**API_TOKEN**（API 密钥）。请求头带 `X-Api-Key: <token>` 就能查当前用户
（`GET /api/v1/user/current`），也能新增订阅（`POST /api/v1/subscribe/`）——
2026-11-29 已对真实 MoviePilot 实测：只带密钥建订阅、删订阅都成功。
所以本站外部服务只配地址 + API 密钥，**不再存 MoviePilot 的用户名 / 密码**，
也不再走登录换 JWT 的老路。

没配密钥或密钥不对时，这里一律返回 `{ok: False, message: ...}` 的可读原因，
不抛异常、不留「假成功」。密钥只进请求头，绝不进日志。

新增订阅的请求体字段沿用 MoviePilot 的 `schemas.Subscribe`：`name` / `year` / `type`
（`电影` / `电视剧`），可选 `season` / `save_path`。

两个 2026-11-29 生产实证定下的口径（别改回去）：

- **体检走轻端点**：probe 只打 `GET /api/v1/user/current`。不许拿
  `GET /api/v1/subscribe/list` 做体检——生产 MP 有 6603 条订阅，这个
  端点 120 秒都回不完，体检必然超时，还会把 `remote_servers.last_check_ok`
  刷成 False，而推送选路要求它为 True，等于管理员点一次「测试连接」
  就把 MP 推送打断。
- **建订阅超时 60 秒＋超时重试一次**：MP 建订阅要先识别媒体，实测约
  22 秒，15 秒超时必然「假失败」（这里报无法连接、落库 failed，MP 侧
  其实已建成）。即便 60 秒仍读/写超时也不直接判失败：MP 的新增订阅带
  exist_ok 语义——同片同年同类型同季已有订阅时直接返回既有订阅 id 并
  报成功、绝不重复建（MP 源码 `app/chain/subscribe/create.py`：
  `async_find_existing_subscription` 命中即 `return existing.id, "订阅已存在"`，
  端点以 `exist_ok=True` 调用）。所以等片刻原样重试一次，以第二次的
  明确回执为准；两次都超时才如实报失败，并提醒先确认、不要重复提交。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# 求片类型（本项目存 movie / tv）→ MoviePilot 的 MediaType 取值
MOVIEPILOT_TYPES = {
    "movie": "电影",
    "tv": "电视剧",
    "电影": "电影",
    "电视剧": "电视剧",
}

DEFAULT_TIMEOUT = 15.0
# 建订阅要先走媒体识别，实测约 22 秒：提交订阅单独用 60 秒超时。
SUBSCRIBE_TIMEOUT = 60.0
# 提交读/写超时后、重试前的等待秒数：给 MP 把已受理的订阅落库留出时间。
SUBSCRIBE_RETRY_DELAY = 3.0

NO_TOKEN_MESSAGE = "没有填写 API 密钥（MoviePilot「设定 → 系统」里的 API_TOKEN）"
BAD_TOKEN_MESSAGE = "API 密钥不对（在 MoviePilot 的「设定 → 系统」里看 API_TOKEN）"


def media_type(raw: Optional[str]) -> str:
    """把本项目的求片类型翻译成 MoviePilot 的类型（认不出来时返回空串，交给它自己识别）"""
    return MOVIEPILOT_TYPES.get((raw or "").strip().lower(), "")


def _base(url: str) -> str:
    return (url or "").strip().rstrip("/")


async def check_api_key(base_url: str, api_key: str,
                        timeout: float = DEFAULT_TIMEOUT) -> dict:
    """用轻端点验 API 密钥：`GET /api/v1/user/current`（只带 `X-Api-Key` 头）

    200 = 密钥有效；401 = 密钥不对。这个端点只回当前用户一条记录，
    与订阅数量无关——体检只许走它，不许拉全量订阅列表（见模块头注）。
    """
    if not api_key:
        return {"ok": False, "message": NO_TOKEN_MESSAGE}
    url = f"{_base(base_url)}/api/v1/user/current"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url, headers={"X-Api-Key": api_key})
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"无法连接 MoviePilot: {exc}"}
    if resp.status_code in (401, 403):
        return {"ok": False, "message": BAD_TOKEN_MESSAGE}
    if resp.status_code >= 400:
        return {"ok": False, "message": f"MoviePilot 返回 HTTP {resp.status_code}"}
    return {"ok": True, "message": ""}


async def list_subscribes(base_url: str, api_key: str,
                          timeout: float = DEFAULT_TIMEOUT) -> dict:
    """用 API 密钥查订阅列表（`GET /api/v1/subscribe/list`）

    形状是 `[{...}]`，凭据不对时是 401。注意这个端点随订阅数变重
    （生产 6603 条时 120 秒回不完），只适合真要列表时用，体检别用它。
    """
    if not api_key:
        return {"ok": False, "message": NO_TOKEN_MESSAGE, "items": []}
    url = f"{_base(base_url)}/api/v1/subscribe/list"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url, params={"token": api_key},
                                    headers={"X-Api-Key": api_key})
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"无法连接 MoviePilot: {exc}", "items": []}
    if resp.status_code == 401:
        return {"ok": False, "message": BAD_TOKEN_MESSAGE, "items": []}
    if resp.status_code >= 400:
        return {"ok": False, "message": f"MoviePilot 返回 HTTP {resp.status_code}", "items": []}
    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "message": "MoviePilot 返回的不是 JSON（地址可能指向别的服务）", "items": []}
    items = data if isinstance(data, list) else (data.get("data") or [])
    return {"ok": True, "items": items if isinstance(items, list) else [], "message": ""}


async def _subscribe_once(base_url: str, api_token: str, payload: dict,
                          timeout: float) -> dict:
    """发一次新增订阅请求并解析回执；网络层异常（`httpx.HTTPError`）原样
    抛出，由 `subscribe` 决定是否重试。"""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.post(
            f"{_base(base_url)}/api/v1/subscribe/",
            json=payload,
            headers={"X-Api-Key": api_token},
        )
    if resp.status_code in (401, 403):
        return {"ok": False, "message": BAD_TOKEN_MESSAGE}
    if resp.status_code >= 400:
        return {"ok": False, "message": f"MoviePilot 返回 HTTP {resp.status_code}"}
    try:
        body = resp.json() or {}
    except ValueError:
        return {"ok": False, "message": "MoviePilot 返回的不是 JSON"}

    if isinstance(body, dict) and "success" in body:
        ok = bool(body.get("success"))
        return {
            "ok": ok,
            "message": str(body.get("message") or ("订阅已提交" if ok else "MoviePilot 未能创建订阅")),
            "id": (body.get("data") or {}).get("id") if isinstance(body.get("data"), dict) else None,
        }
    return {"ok": True, "message": "订阅已提交", "id": None}


async def subscribe(base_url: str, *, api_token: str,
                    name: str, year: Optional[str] = None, mtype: str = "",
                    season: Optional[int] = None, save_path: str = "",
                    timeout: float = SUBSCRIBE_TIMEOUT) -> dict:
    """新增订阅（只用 API 密钥，请求头 `X-Api-Key`）

    返回 `{ok, message, id}`；`message` 直接来自 MoviePilot（它会把「已存在」等情况说清楚），
    拿不到时退回我们自己写的原因。没填密钥直接失败，不发请求。

    超时口径见模块头注：默认 60 秒；读/写超时后等 `SUBSCRIBE_RETRY_DELAY`
    秒原样重试一次（MP 新增订阅幂等，重复提交只会拿到既有订阅，不会建两条）；
    两次都超时才报失败。连接错误不重试——那说明根本没连上，订阅不可能已建成。
    """
    if not (api_token or "").strip():
        return {"ok": False, "message": NO_TOKEN_MESSAGE}

    payload: dict = {"name": name}
    if year:
        payload["year"] = str(year)
    if mtype:
        payload["type"] = mtype
    if season is not None:
        payload["season"] = int(season)
    if save_path:
        payload["save_path"] = save_path

    try:
        return await _subscribe_once(base_url, api_token, payload, timeout)
    except (httpx.ReadTimeout, httpx.WriteTimeout):
        logger.warning(
            "MoviePilot 提交订阅超时（超时设定 %s 秒），等 %s 秒后重试一次确认结果",
            timeout, SUBSCRIBE_RETRY_DELAY)
        await asyncio.sleep(SUBSCRIBE_RETRY_DELAY)
        try:
            return await _subscribe_once(base_url, api_token, payload, timeout)
        except httpx.TimeoutException:
            return {"ok": False,
                    "message": "提交订阅两次都超时，MoviePilot 可能仍在处理；"
                               "请先到 MoviePilot 的订阅列表确认这条是否已建成，不要重复提交"}
        except httpx.HTTPError as exc:
            return {"ok": False, "message": f"提交订阅时无法连接 MoviePilot: {exc}"}
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"提交订阅时无法连接 MoviePilot: {exc}"}


async def probe(base_url: str, api_token: str = "",
                timeout: float = DEFAULT_TIMEOUT) -> dict:
    """连接体检：只验 API 密钥一把钥匙（查订阅与提交订阅共用它）

    走轻端点 `GET /api/v1/user/current`（见 `check_api_key`），不拉订阅列表。
    返回 `{ok, message, can_query, can_subscribe, subscribe_count, version?}`。
    密钥可用即两项能力都为真（同一把钥匙既查也订，已实测）；没填密钥
    或密钥不对时 `ok=False`，面板据此提示先去填 / 改密钥。
    `subscribe_count` 恒为 None：轻端点不数订阅数，别再指望这个数。
    """
    base = _base(base_url)
    if not (api_token or "").strip():
        return {
            "ok": False,
            "message": NO_TOKEN_MESSAGE,
            "can_query": False,
            "can_subscribe": False,
            "subscribe_count": None,
            "version": "",
        }
    checked = await check_api_key(base, api_token, timeout=timeout)
    if not checked.get("ok"):
        return {
            "ok": False,
            "message": str(checked.get("message") or "API 密钥不可用"),
            "can_query": False,
            "can_subscribe": False,
            "subscribe_count": None,
            "version": "",
        }
    return {
        "ok": True,
        "message": "API 密钥可用，可查订阅也可提交订阅",
        "can_query": True,
        "can_subscribe": True,
        "subscribe_count": None,
        "version": "",
    }


__all__ = ["check_api_key", "list_subscribes", "media_type", "probe", "subscribe"]
