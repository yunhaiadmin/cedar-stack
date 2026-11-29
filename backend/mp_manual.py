# -*- coding: utf-8 -*-
"""MP 手动通道（核心服务，插件化批 2 收编 / design-4 S8）。

为什么独立成核心服务
--------------------
MP（MoviePilot）的地址与 token 此前只住在缺集补集工人
（emby_server.mp_episode_fill）里——工人自带一份 MpClient 加
SystemConfig 家族 ``mp_episode_fill`` 的两件凭据。求片插件化后，
补集工人要随插件走，但凭据与 MP 客户端必须留核心（一套实现、
一处读取）：本模块就是这条「MP 手动通道」的唯一实现——

- 配置解析：``mp_fill_config_payload``（管理端 GET 与工人共用
  这一份，逐字自 mp_episode_fill 迁入，口径不变）；
- 客户端：``MpClient``（media 核身份 / 标题搜种 / 发起下载三
  端点，token 只进 X-API-Key 请求头，绝不进日志与异常文本）；
- 门面供函数：``media`` / ``search_title`` / ``start_download``
  （ctx.core.mp_manual 转调这三个；凭据未配时 MpError 响亮
  失败，不许静默假成功）。

凭据纪律（红线）：mp_download_base / mp_download_token 只许出现
在本模块与 config_schema 的 schema 登记里；插件 config_spec
绝不许声明这两件。地址代码默认必须为空（L-027：真实地址不许
写死进公开仓），未配即失败关闭。
"""

import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 配置（SystemConfig 家族 mp_episode_fill；与 config_schema 同口径）
# ---------------------------------------------------------------------------

MP_FILL_CONFIG_DEFAULTS: dict = {
    "mp_download_base": "",  # 地址只许管理端配置；代码默认必须为空，
    # 未配即失败关闭（L-027：真实地址不许写死进公开仓）
    "mp_download_token": "",
    "mp_episode_fill_enabled": False,
    "mp_episode_fill_daily_cap": 10,
    "mp_episode_fill_cooldown_hours": 24,
}


def _raw_config(db) -> dict:
    from backend.integrations import store

    defaults = {
        key: ("true" if value is True else "false" if value is False
              else str(value))
        for key, value in MP_FILL_CONFIG_DEFAULTS.items()
    }
    try:
        return store.get_values(db, list(MP_FILL_CONFIG_DEFAULTS), defaults)
    except Exception:  # noqa: BLE001 配置层异常不许把工人打成 500
        logger.warning("MP 补集配置读取失败，回落代码默认", exc_info=True)
        return defaults


def mp_fill_config_payload(db) -> dict:
    """补集通道配置生效值（类型化）：管理端 GET 与工人共用这一
    份解析，不许两处各解析一遍。注意返回值含 token 原文，只许
    核心内部用；管理端出口必须先脱敏（见 admin_missing_episodes）。"""
    raw = _raw_config(db)
    out: dict = {}
    for key, default in MP_FILL_CONFIG_DEFAULTS.items():
        value = raw.get(key, "")
        if isinstance(default, bool):
            out[key] = str(value).strip().lower() == "true"
        elif isinstance(default, int):
            try:
                out[key] = int(str(value).strip())
            except (TypeError, ValueError):
                out[key] = default
        else:
            out[key] = str(value) if value not in (None, "") else default
    return out


def missing_credential(cfg: dict) -> Optional[str]:
    """凭据缺失判定（唯一实现）：返回缺的那件——先 token 后地址
    （与补集工人既有让路顺序一致）；都配齐返回 None。"""
    if not str((cfg or {}).get("mp_download_token") or "").strip():
        return "token"
    if not str((cfg or {}).get("mp_download_base") or "").strip():
        return "base"
    return None


def credentials_configured(cfg: dict) -> bool:
    """地址与 token 是否都已配置。"""
    return missing_credential(cfg) is None


# ---------------------------------------------------------------------------
# MP 客户端（手动通道：media 核身份 / 标题搜种 / 发起下载）
# ---------------------------------------------------------------------------

class MpError(Exception):
    """MP 调用失败（网络、HTTP 非 2xx、信封 success=false）。"""


class MpClient:
    """MoviePilot 手动下载通道客户端。

    只用三个已实证的端点，全部不查媒体库库存：
    - GET  /api/v1/media/{tmdbid}?type_name=电视剧
      &media_source=themoviedb → 信封 data 是权威媒体信息；
    - GET  /api/v1/search/title?keyword=... → data 是结果数组，
      每项顶层带 torrent_info；
    - POST /api/v1/download/ {media_in, torrent_in} →
      data.download_id。
    token 只进 X-API-Key 请求头，绝不写日志/异常文本。
    """

    def __init__(self, base_url: str, token: str, http=None,
                 timeout: float = 30.0):
        self._base = (base_url or "").strip().rstrip("/")
        self._token = token or ""
        self._http = http if http is not None else httpx.Client(
            timeout=timeout)

    def _request(self, method: str, path: str, **kwargs):
        if not self._base:
            raise MpError("MP 地址未配置")
        try:
            resp = self._http.request(
                method, f"{self._base}{path}",
                headers={"X-API-Key": self._token}, **kwargs)
        except httpx.HTTPError as exc:
            raise MpError(f"MP 请求失败：{type(exc).__name__}") from exc
        if resp.status_code >= 400:
            raise MpError(f"MP HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise MpError("MP 响应非 JSON") from exc
        if not isinstance(payload, dict) or payload.get("success") is not True:
            message = ""
            if isinstance(payload, dict):
                message = str(payload.get("message") or "")[:120]
            raise MpError(f"MP 返回失败：{message}" if message
                          else "MP 返回失败")
        return payload.get("data")

    def get_media(self, tmdb_id) -> Optional[dict]:
        """按 TMDB 号取权威媒体信息；MP 侧没有返回 None。"""
        data = self._request(
            "GET", f"/api/v1/media/{int(tmdb_id)}",
            params={"type_name": "电视剧",
                    "media_source": "themoviedb"})
        return data if isinstance(data, dict) else None

    def search_title(self, keyword: str) -> list:
        """按标题搜种；返回结果数组（每项带 torrent_info）。"""
        data = self._request(
            "GET", "/api/v1/search/title", params={"keyword": keyword})
        return data if isinstance(data, list) else []

    def start_download(self, media_in: dict, torrent_in: dict) -> str:
        """发起手动下载，返回 download_id（取不到回空串）。"""
        data = self._request(
            "POST", "/api/v1/download/",
            json={"media_in": media_in, "torrent_in": torrent_in})
        if isinstance(data, dict):
            return str(data.get("download_id") or "")
        return ""


def client_from_config(cfg: dict) -> MpClient:
    """按生效配置建客户端（凭据读取单点：全站只许从这里建）。"""
    return MpClient(cfg["mp_download_base"], cfg["mp_download_token"])


# ---------------------------------------------------------------------------
# 门面供函数（ctx.core.mp_manual 转调；凭据未配响亮失败）
# ---------------------------------------------------------------------------

def _configured_client(db) -> MpClient:
    cfg = mp_fill_config_payload(db)
    missing = missing_credential(cfg)
    if missing == "token":
        raise MpError("MP 手动通道未配置 token")
    if missing == "base":
        raise MpError("MP 手动通道未配置地址")
    return client_from_config(cfg)


def media(db, tmdb_id) -> Optional[dict]:
    """按 TMDB 号取 MP 权威媒体信息；未配凭据/调用失败抛 MpError。"""
    return _configured_client(db).get_media(tmdb_id)


def search_title(db, keyword: str) -> list:
    """按标题搜种；未配凭据/调用失败抛 MpError。"""
    return _configured_client(db).search_title(keyword)


def start_download(db, media_in: dict, torrent_in: dict) -> str:
    """发起手动下载返回 download_id；未配凭据/失败抛 MpError。"""
    return _configured_client(db).start_download(media_in, torrent_in)
