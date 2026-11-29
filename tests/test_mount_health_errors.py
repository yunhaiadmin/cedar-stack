"""节点连接报错的人话口径（服务器页截图问题）。

httpx 的原始英文异常（``All connection attempts failed``）曾被原样拼进
``fetch_ea_health`` / ``nodes._get_node`` 的结论里，一路冒到后台服务器页的
告警与 toast 上。这里钉死：任何连接类异常都只出中文人话，不带原文。
"""
import asyncio

import httpx
import pytest

from backend.emby_server import mount_health, nodes


class _RaisingClient:
    """假 httpx.AsyncClient：get 直接抛指定的连接异常"""

    def __init__(self, exc, *args, **kwargs):
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, **kwargs):
        raise self._exc


def _patch_raising(monkeypatch, exc):
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda *a, **kw: _RaisingClient(exc, *a, **kw)
    )
    from backend import node_auth

    monkeypatch.setattr(node_auth, "signed_headers", lambda method, url: {"X-Test": "1"})


def test_friendly_connection_error_hides_raw_english():
    text = mount_health.friendly_connection_error(
        httpx.ConnectError("All connection attempts failed"), "EA"
    )
    assert text.startswith("无法连接EA")
    assert "All connection" not in text
    assert "attempts" not in text


def test_friendly_connection_error_timeout_wording():
    text = mount_health.friendly_connection_error(
        httpx.ReadTimeout("timed out"), "EA"
    )
    assert "超时" in text
    assert "timed out" not in text


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("All connection attempts failed"),
        httpx.ConnectTimeout("timed out"),
    ],
)
def test_fetch_ea_health_maps_raw_network_errors(monkeypatch, exc):
    _patch_raising(monkeypatch, exc)
    out = asyncio.run(mount_health.fetch_ea_health("http://127.0.0.1:8001"))
    assert out["ok"] is False
    assert "无法连接" in out["error"] or "超时" in out["error"]
    assert "All connection attempts failed" not in out["error"]
    assert "timed out" not in out["error"]


def test_get_node_maps_raw_network_errors(monkeypatch):
    _patch_raising(monkeypatch, httpx.ConnectError("All connection attempts failed"))
    out = asyncio.run(nodes._get_node("http://127.0.0.1:8001", "/api/admin/nodes/me"))
    assert out["ok"] is False
    assert out["error"].startswith("无法连接节点")
    assert "All connection attempts failed" not in out["error"]
