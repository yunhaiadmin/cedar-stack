"""插件清单（manifest.json）格式与校验。

字段口径与能力中心 integrations 的 SPEC、license 的 canonical JSON
对齐：同一套序列化、同一套字段类型（str/secret/int/bool/select）。
清单是安装确认页与商店列表的数据来源，校验从严：未知能力、非法 id、
不兼容的 core_api 范围一律拒绝装载。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

#: 核心契约版本（独立于产品版本号）。契约只增不改语义时保持大版本。
CORE_API_VERSION = "1.1"

#: 官方插件保留前缀：只有官方签名包/内置插件可用。
OFFICIAL_ID_PREFIX = "aetrix."

CAPABILITIES = frozenset({"routes", "events", "metadata", "tasks"})
RUNTIMES = frozenset({"inprocess", "subprocess"})
CONFIG_FIELD_TYPES = frozenset({"str", "secret", "int", "bool", "select"})

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)+$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_RANGE_TOKEN_RE = re.compile(r"^(>=|<=|==|>|<)\s*(\d+(?:\.\d+){0,2})$")


class ManifestError(ValueError):
    """清单非法：安装/装载直接拒绝。"""


def _version_tuple(text: str) -> tuple:
    parts = [int(p) for p in str(text).split(".") if p != ""]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def core_api_compatible(range_expr: str,
                        core_version: str = CORE_API_VERSION) -> bool:
    """core_api 范围（如 >=1.0 <2.0）是否覆盖当前核心契约版本。"""
    expr = (range_expr or "").strip()
    if not expr:
        return False
    current = _version_tuple(core_version)
    for token in re.split(r"[\s,]+", expr):
        if not token:
            continue
        m = _RANGE_TOKEN_RE.match(token)
        if not m:
            return False
        op, ver = m.group(1), _version_tuple(m.group(2))
        if op == ">=" and not current >= ver:
            return False
        if op == "<=" and not current <= ver:
            return False
        if op == ">" and not current > ver:
            return False
        if op == "<" and not current < ver:
            return False
        if op == "==" and not current == ver:
            return False
    return True


@dataclass
class PluginManifest:
    id: str
    name: str
    version: str
    core_api: str
    runtime: str = "inprocess"
    entry: str = ""
    description: str = ""
    author: str = ""
    homepage: str = ""
    capabilities: list = field(default_factory=list)
    permissions: list = field(default_factory=list)
    config_spec: list = field(default_factory=list)
    data_scope: list = field(default_factory=list)
    default_enabled: bool = True

    @property
    def is_official_id(self) -> bool:
        return self.id.startswith(OFFICIAL_ID_PREFIX)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "version": self.version,
            "core_api": self.core_api, "runtime": self.runtime,
            "entry": self.entry, "description": self.description,
            "author": self.author, "homepage": self.homepage,
            "capabilities": list(self.capabilities),
            "permissions": list(self.permissions),
            "config_spec": list(self.config_spec),
            "data_scope": list(self.data_scope),
            "default_enabled": bool(self.default_enabled),
        }


def _validate_config_spec(spec: Any) -> list:
    if spec is None:
        return []
    if not isinstance(spec, list):
        raise ManifestError("config_spec 必须是数组")
    out = []
    seen = set()
    for i, item in enumerate(spec):
        if not isinstance(item, dict):
            raise ManifestError(f"config_spec[{i}] 必须是对象")
        key = str(item.get("key") or "").strip()
        if not key or not re.match(r"^[a-z][a-z0-9_]*$", key):
            raise ManifestError(f"config_spec[{i}] 的 key 非法：{key!r}")
        if key in seen:
            raise ManifestError(f"config_spec 字段重复：{key}")
        seen.add(key)
        ftype = str(item.get("type") or "str").strip()
        if ftype not in CONFIG_FIELD_TYPES:
            raise ManifestError(f"config_spec 字段 {key} 类型非法：{ftype}")
        entry = {
            "key": key, "type": ftype,
            "label": str(item.get("label") or key),
            "default": item.get("default"),
            "help": str(item.get("help") or ""),
        }
        if ftype == "select":
            options = item.get("options")
            if not isinstance(options, list) or not options:
                raise ManifestError(f"config_spec 字段 {key} 是 select 必须给 options")
            entry["options"] = [str(o) for o in options]
        out.append(entry)
    return out


def _validate_data_scope(scope: Any) -> list:
    """业务数据表归属声明（可选）：卸载可选清理只许动声明内的表，
    框架按白名单执法。表名从严（小写标识符），防注入形态混入。"""
    if scope is None:
        return []
    if not isinstance(scope, list):
        raise ManifestError("data_scope 必须是数组")
    out = []
    for name in scope:
        name = str(name or "").strip()
        if not re.match(r"^[a-z][a-z0-9_]*$", name):
            raise ManifestError(f"data_scope 表名非法：{name!r}")
        if name in out:
            raise ManifestError(f"data_scope 表名重复：{name}")
        out.append(name)
    return out


def parse_manifest(data: Any) -> PluginManifest:
    """把 manifest.json 的 dict 校验成 PluginManifest，非法抛 ManifestError。"""
    if not isinstance(data, dict):
        raise ManifestError("manifest 必须是 JSON 对象")
    pid = str(data.get("id") or "").strip()
    if not _ID_RE.match(pid):
        raise ManifestError(f"插件 id 非法（须反向域名风格）：{pid!r}")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ManifestError("插件 name 不能为空")
    version = str(data.get("version") or "").strip()
    if not _VERSION_RE.match(version):
        raise ManifestError(f"插件 version 非法（须 semver x.y.z）：{version!r}")
    core_api = str(data.get("core_api") or "").strip()
    if not core_api or not core_api_compatible(core_api):
        raise ManifestError(
            f"core_api 范围 {core_api!r} 与当前核心契约 {CORE_API_VERSION} 不兼容")
    runtime = str(data.get("runtime") or "inprocess").strip()
    if runtime not in RUNTIMES:
        raise ManifestError(f"runtime 非法：{runtime!r}")
    capabilities = data.get("capabilities") or []
    if not isinstance(capabilities, list):
        raise ManifestError("capabilities 必须是数组")
    caps = []
    for cap in capabilities:
        cap = str(cap).strip()
        if cap not in CAPABILITIES:
            raise ManifestError(f"未知能力声明：{cap!r}")
        if cap not in caps:
            caps.append(cap)
    permissions = data.get("permissions") or []
    if not isinstance(permissions, list):
        raise ManifestError("permissions 必须是数组")
    perms = [str(p).strip() for p in permissions if str(p).strip()]
    return PluginManifest(
        id=pid, name=name, version=version, core_api=core_api,
        runtime=runtime, entry=str(data.get("entry") or ""),
        description=str(data.get("description") or ""),
        author=str(data.get("author") or ""),
        homepage=str(data.get("homepage") or ""),
        capabilities=caps, permissions=perms,
        config_spec=_validate_config_spec(data.get("config_spec")),
        data_scope=_validate_data_scope(data.get("data_scope")),
        default_enabled=bool(data.get("default_enabled", True)),
    )
