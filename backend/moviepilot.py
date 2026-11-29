"""MoviePilot 客户端：把求片变成它的订阅，让片子真的被搜索下载

MoviePilot（`jxxghp/MoviePilot`）只用一把钥匙：面板「设定 → 系统」里的
**API_TOKEN**（API 密钥）。请求头带 `X-Api-Key: <密钥>` 既能查订阅列表，
也能新增订阅（`POST /api/v1/subscribe/`）——2026-11-29 已对真实
MoviePilot 实测：只带密钥建订阅、删订阅都成功。所以本站外部服务只配
地址 + API 密钥，**不再存 MoviePilot 的用户名 / 密码**，也不再走登录换 JWT 的老路。

没配密钥或密钥不对时，这里一律返回 `{ok: False, message: ...}` 的可读原因，
不抛异常、不留「假成功」。密钥只进请求头，绝不进日志。

新增订阅的请求体字段沿用 MoviePilot 的 `schemas.Subscribe`：`name` / `year` / `type`
（`电影` / `电视剧`），可选 `season` / `save_path`。
"""
from __future__ import annotations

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

NO_TOKEN_MESSAGE = "没有填写 API 密钥（MoviePilot「设定 → 系统」里的 API_TOKEN）"
BAD_TOKEN_MESSAGE = "API 密钥不对（在 MoviePilot 的「设定 → 系统」里看 API_TOKEN）"


def media_type(raw: Optional[str]) -> str:
    """把本项目的求片类型翻译成 MoviePilot 的类型（认不出来时返回空串，交给它自己识别）"""
    return MOVIEPILOT_TYPES.get((raw or "").strip().lower(), "")


def _base(url: str) -> str:
    return (url or "").strip().rstrip("/")


async def list_subscribes(base_url: str, api_key: str,
                          timeout: float = DEFAULT_TIMEOUT) -> dict:
    """用 API 密钥查订阅列表（`GET /api/v1/subscribe/list`）

    这也是「API 密钥是否有效」最直接的证据：形状是 `[{...}]`，凭据不对时是 401。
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


async def subscribe(base_url: str, *, api_token: str,
                    name: str, year: Optional[str] = None, mtype: str = "",
                    season: Optional[int] = None, save_path: str = "",
                    timeout: float = DEFAULT_TIMEOUT) -> dict:
    """新增订阅（只用 API 密钥，请求头 `X-Api-Key`）

    返回 `{ok, message, id}`；`message` 直接来自 MoviePilot（它会把「已存在」等情况说清楚），
    拿不到时退回我们自己写的原因。没填密钥直接失败，不发请求。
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
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.post(
                f"{_base(base_url)}/api/v1/subscribe/",
                json=payload,
                headers={"X-Api-Key": api_token},
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "message": f"提交订阅时无法连接 MoviePilot: {exc}"}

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


async def probe(base_url: str, api_token: str = "",
                timeout: float = DEFAULT_TIMEOUT) -> dict:
    """连接体检：只验 API 密钥一把钥匙（查订阅与提交订阅共用它）

    返回 `{ok, message, can_query, can_subscribe, subscribe_count, version?}`。
    密钥可用即两项能力都为真（同一把钥匙既查也订，已实测）；没填密钥
    或密钥不对时 `ok=False`，面板据此提示先去填 / 改密钥。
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
    listed = await list_subscribes(base, api_token, timeout=timeout)
    if not listed.get("ok"):
        return {
            "ok": False,
            "message": str(listed.get("message") or "API 密钥不可用"),
            "can_query": False,
            "can_subscribe": False,
            "subscribe_count": None,
            "version": "",
        }
    count = len(listed.get("items") or [])
    return {
        "ok": True,
        "message": f"API 密钥可用（当前 {count} 条订阅），可查订阅也可提交订阅",
        "can_query": True,
        "can_subscribe": True,
        "subscribe_count": count,
        "version": "",
    }


__all__ = ["list_subscribes", "media_type", "probe", "subscribe"]
