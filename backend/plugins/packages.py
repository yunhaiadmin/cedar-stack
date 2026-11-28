"""插件包（*.aetrixpkg）验签与安装：一期只放行官方签名路径。

包格式（zip 容器）：
- manifest.json：清单（见 manifest.py）；
- files.sha256：包内每个代码/资源文件的 SHA-256 清单（签名覆盖它，
  即覆盖全部文件）；
- signature.sig：Ed25519 签名（base64），签名对象 =
  sha256(canonical(manifest) + "\n" + files.sha256 原始字节)；
- plugin/：插件代码（plugin/__init__.py 暴露 register(ctx)）。

信任口径（一期）：所有包必须用官方公钥验签通过才许安装；官方公钥
内置默认值为空、由 env AETRIX_PLUGIN_OFFICIAL_PUBKEY 注入（与
license 公钥同为「内置默认 + env 覆盖」模式，正式官方钥由运维在
发布商店前生成注入）。未签名/验签失败一律拒绝（三档信任中的强装
通道按设计预留，一期不放行）。官方前缀 id（aetrix.*）同样必须官方
签名，任何来源都不能例外。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import zipfile
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from backend import models
from backend.plugins import manifest as manifest_mod
from backend.plugins import registry
from backend.signing_util import canonical_bytes, sign_message, verify_signature

logger = logging.getLogger(__name__)

MAX_PACKAGE_BYTES = 20 * 1024 * 1024
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES = 500
_META_FILES = {"manifest.json", "files.sha256", "signature.sig"}


class PackageError(ValueError):
    """包非法/验签失败：安装直接拒绝，不落任何状态。"""


def official_pubkey_b64() -> str:
    return (os.getenv("AETRIX_PLUGIN_OFFICIAL_PUBKEY") or "").strip()


def plugin_root() -> Path:
    raw = (os.getenv("AETRIX_PLUGIN_DIR") or "").strip()
    return Path(raw) if raw else Path.cwd() / "plugins_data"


def signing_digest(manifest_dict: dict, files_sha256_bytes: bytes) -> bytes:
    return hashlib.sha256(
        canonical_bytes(manifest_dict) + b"\n" + files_sha256_bytes).digest()


def _files_digest_text(files: dict) -> str:
    lines = []
    for name in sorted(files):
        lines.append(f"{hashlib.sha256(files[name]).hexdigest()}  {name}")
    return "\n".join(lines) + ("\n" if lines else "")


def build_package(manifest_dict: dict, files: dict,
                  private_key_b64: str) -> bytes:
    """组一个已签名的插件包（商店打包/测试用）。files 键为包内路径。"""
    manifest_mod.parse_manifest(manifest_dict)  # 先校验，坏清单不打包
    files = {str(k).replace("\\", "/"): bytes(v) for k, v in files.items()}
    if "plugin/__init__.py" not in files:
        raise PackageError("包内缺少 plugin/__init__.py")
    digest_text = _files_digest_text(files)
    signature = sign_message(
        signing_digest(manifest_dict, digest_text.encode("utf-8")),
        private_key_b64)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json",
                    json.dumps(manifest_dict, ensure_ascii=False, indent=2))
        zf.writestr("files.sha256", digest_text)
        zf.writestr("signature.sig", signature)
        for name in sorted(files):
            zf.writestr(name, files[name])
    return buf.getvalue()


def _safe_name(name: str) -> str:
    name = name.replace("\\", "/")
    if name.startswith("/") or name.startswith("../") or "/../" in name:
        raise PackageError(f"包内路径非法：{name}")
    return name


def verify_package(data: bytes, *, pubkey_b64: Optional[str] = None):
    """验包：返回 (manifest, manifest 原文 dict, 代码文件 dict, 元文件 dict)。
    任一环节失败抛 PackageError。"""
    if not data or len(data) > MAX_PACKAGE_BYTES:
        raise PackageError("包为空或超过大小上限")
    pubkey = official_pubkey_b64() if pubkey_b64 is None else pubkey_b64
    if not pubkey:
        raise PackageError("官方公钥未配置（AETRIX_PLUGIN_OFFICIAL_PUBKEY），拒绝安装")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PackageError("不是合法的 zip 插件包")
    names = zf.namelist()
    if len(names) > MAX_FILES:
        raise PackageError("包内文件过多")
    raw: dict[str, bytes] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = _safe_name(info.filename)
        if info.file_size > MAX_FILE_BYTES:
            raise PackageError(f"单个文件过大：{name}")
        raw[name] = zf.read(info)
    for meta in _META_FILES:
        if meta not in raw:
            raise PackageError(f"包内缺少 {meta}")
    try:
        manifest_dict = json.loads(raw["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PackageError("manifest.json 不是合法 JSON")
    manifest = manifest_mod.parse_manifest(manifest_dict)
    # files.sha256 必须恰好覆盖全部非元文件，且逐个哈希对得上
    listed: dict[str, str] = {}
    for line in raw["files.sha256"].decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        digest, _, fname = line.partition("  ")
        listed[fname.strip()] = digest.strip()
    payload_files = {n: b for n, b in raw.items() if n not in _META_FILES}
    if set(listed) != set(payload_files):
        raise PackageError("files.sha256 与包内文件集合不一致")
    for fname, blob in payload_files.items():
        if hashlib.sha256(blob).hexdigest() != listed[fname]:
            raise PackageError(f"文件哈希不符（包被篡改）：{fname}")
    if "plugin/__init__.py" not in payload_files:
        raise PackageError("包内缺少 plugin/__init__.py")
    signature = raw["signature.sig"].decode("ascii", "ignore").strip()
    if not signature:
        raise PackageError("包未签名（一期只放行官方签名包）")
    digest = signing_digest(manifest_dict, raw["files.sha256"])
    if not verify_signature(digest, signature, pubkey):
        raise PackageError("签名验签失败（非官方签名或包被篡改）")
    meta = {name: raw[name] for name in _META_FILES if name != "manifest.json"}
    return manifest, manifest_dict, payload_files, meta


def install_package(db: Session, data: bytes, *, source: str = registry.SOURCE_UPLOAD,
                    pubkey_b64: Optional[str] = None) -> models.PluginRegistry:
    """验签 → 落盘版本目录 → 登记注册表。失败不落任何状态。"""
    manifest, manifest_dict, files, meta = verify_package(
        data, pubkey_b64=pubkey_b64)
    existing = registry.get_row(db, manifest.id)
    if existing is not None and existing.source == registry.SOURCE_BUILTIN:
        raise PackageError("内置插件不允许被安装包覆盖")
    target = plugin_root() / manifest.id / manifest.version
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    for name, blob in files.items():
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
    # 清单原文与签名材料一并落盘，供启用时复验（verify_installed）：
    # 必须写包内原文，canonical 摘要对清单内容逐字敏感。
    (target / "manifest.json").write_text(
        json.dumps(manifest_dict, ensure_ascii=False, indent=2),
        encoding="utf-8")
    for meta_name, meta_blob in meta.items():
        (target / meta_name).write_bytes(meta_blob)
    row = existing
    if row is None:
        row = models.PluginRegistry(
            id=manifest.id,
            status=(registry.STATUS_ENABLED if manifest.default_enabled
                    else registry.STATUS_DISABLED),
            source=source,
            config_json="{}",
        )
        db.add(row)
    row.name = manifest.name
    row.version = manifest.version
    row.runtime = manifest.runtime
    row.signature_status = registry.SIGN_OFFICIAL
    row.source = source
    row.manifest_json = json.dumps(manifest.to_dict(), ensure_ascii=False)
    row.install_path = str(target)
    row.last_error = None
    db.commit()
    registry.invalidate_status_cache()
    logger.info("插件包已安装 plugin=%s version=%s source=%s",
                manifest.id, manifest.version, source)
    return row


def verify_installed(row: models.PluginRegistry) -> tuple:
    """启用前复验已落盘的包：逐文件重算哈希对签名清单，再验签名。
    返回 (ok, reason)。"""
    if not row.install_path:
        return False, "缺少安装目录"
    root = Path(row.install_path)
    manifest_file = root / "manifest.json"
    sha_file = root / "files.sha256"
    sig_file = root / "signature.sig"
    if not (manifest_file.exists() and sha_file.exists() and sig_file.exists()):
        return False, "安装目录不完整（缺清单或签名材料）"
    try:
        manifest_dict = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "已装清单损坏"
    files: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            if rel not in _META_FILES:
                files[rel] = path.read_bytes()
    listed_bytes = sha_file.read_bytes()
    if listed_bytes.decode("utf-8", "ignore") != _files_digest_text(files):
        return False, "已装文件哈希与签名清单不一致"
    pubkey = official_pubkey_b64()
    if not pubkey:
        return False, "官方公钥未配置"
    digest = signing_digest(manifest_dict, listed_bytes)
    signature = sig_file.read_text(encoding="ascii", errors="ignore").strip()
    if not verify_signature(digest, signature, pubkey):
        return False, "已装包验签失败"
    return True, ""


def load_installed_module(row: models.PluginRegistry):
    """把已装插件的 plugin/__init__.py 以独立模块名载入并返回模块。"""
    import importlib.util
    root = Path(row.install_path or "")
    entry = root / "plugin" / "__init__.py"
    if not entry.exists():
        raise PackageError(f"插件入口不存在：{entry}")
    mod_name = "aetrix_plugin_" + re.sub(r"[^a-zA-Z0-9_]", "_", row.id)
    spec = importlib.util.spec_from_file_location(
        mod_name, entry, submodule_search_locations=[str(root / "plugin")])
    if spec is None or spec.loader is None:
        raise PackageError(f"插件入口无法载入：{row.id}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, "register"):
        raise PackageError(f"插件入口缺少 register(ctx)：{row.id}")
    return module
