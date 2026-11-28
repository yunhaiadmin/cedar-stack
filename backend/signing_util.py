"""Ed25519 签名公共件（横切能力只许一套，这里是唯一实现处）。

授权令牌验签（backend/license_client.py）与插件包签名（backend/plugins/）
共用同一套 canonical 序列化与 Ed25519 验签/签名实现，不许再写第二套。
字节口径与授权服务端 signing.py 一致：canonical JSON = sort_keys +
紧凑分隔符 + ensure_ascii=False，UTF-8 编码；密钥为 raw 32 字节的
base64 文本（公钥/私钥同口径）。
"""
from __future__ import annotations

import base64
import json
from typing import Tuple


def canonical_bytes(payload) -> bytes:
    """签名载荷的 canonical 序列化：与授权服务端 signing.py 同口径。"""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")


def verify_signature(message: bytes, signature_b64: str,
                     pubkey_b64: str) -> bool:
    """Ed25519 验签：签名对不上（篡改/换钥/坏钥）一律 False，不抛。"""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )
        pub = Ed25519PublicKey.from_public_bytes(
            base64.b64decode(pubkey_b64 or ""))
        pub.verify(base64.b64decode(signature_b64 or ""), message)
        return True
    except Exception:  # noqa: BLE001 — 验签失败就是失败，不区分原因
        return False


def sign_message(message: bytes, private_key_b64: str) -> str:
    """Ed25519 签名，返回 base64。私钥只许来自受控渠道（CI Secrets / 测试）。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    priv = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(private_key_b64 or ""))
    return base64.b64encode(priv.sign(message)).decode("ascii")


def generate_keypair() -> Tuple[str, str]:
    """生成一对新的 Ed25519 密钥，返回 (私钥 b64, 公钥 b64)，均为 raw 字节。"""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    priv = Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return (base64.b64encode(priv_raw).decode("ascii"),
            base64.b64encode(pub_raw).decode("ascii"))


__all__ = [
    "canonical_bytes", "verify_signature", "sign_message", "generate_keypair",
]
