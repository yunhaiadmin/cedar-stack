"""回归：docker/nginx.conf 的业务面直达 Go biz（第 7 步第 3 批）。

背景：灰度全量后 Python 网关只剩一跳转发。第 2 批已把 Emby 协议面
（/emby/ 与裸根段）直达 Go proto/readapi；第 3 批把剩余三个入口
直达 Go biz（aetrix-go-biz:18084）：面板/用户端 /api/、WebSocket
/ws/、测速 /speedtest/bin。业务面 556 路由已由第 6 步 S7 对拍收尽
（GOAL.md 第 6 步收口＋step7-inventory.md），/ws/ 由 biz 的
internal/biz/ws.go（websocket.py 移植）承接。

钉死形态：
- upstream aetrix_biz 在位且与 aetrix_proto 同口径（zone＋块内
  resolver＋server resolve＋keepalive 32；形态细节由
  tests/test_nginx_upstream_resolve.py 钉）；
- /api/（^~ 前缀块，A-067）与 /speedtest/bin（确切路径）与 /ws/
  的 proxy_pass 均指 aetrix_biz；
- /ws/ 保留升级头（HTTP/1.1＋Upgrade/Connection: upgrade）与
  长超时，缺一握手升不了级；
- /api/ 保留 client_max_body_size 10m（A-124）与 ^~；
- /speedtest/bin 保留 proxy_buffering off、gzip off 与 limit_conn；
- 顺带守 #118 纪律：两个 index.html 的 no-cache 块不许被动。
"""
from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
NGINX_CONF = REPO / "docker" / "nginx.conf"


def _block(text: str, header: str) -> str | None:
    """取指定块全文（花括号计数；块内注释不含花括号）。"""
    start = text.find(header)
    if start < 0 and header.startswith("location "):
        # A-067 起 /api/ 带 ^~ 修饰，找块兼容两种写法
        start = text.find("location ^~ " + header[len("location "):])
    if start < 0:
        return None
    brace = text.find("{", start)
    if brace < 0:
        return None
    depth = 0
    for i in range(brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[brace + 1:i]
    return None


def _directive_lines(block: str, name: str) -> list[str]:
    lines = []
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if re.match(rf"{re.escape(name)}\b", stripped):
            lines.append(stripped)
    return lines


def _conf() -> str:
    return NGINX_CONF.read_text(encoding="utf-8")


def test_biz_upstream_exists():
    text = _conf()
    block = _block(text, "upstream aetrix_biz")
    assert block is not None
    assert "aetrix-go-biz:18084" in block


def test_api_location_proxies_to_biz():
    block = _block(_conf(), "location /api/")
    assert block is not None
    passes = _directive_lines(block, "proxy_pass")
    assert len(passes) == 1
    assert "http://aetrix_biz" in passes[0]


def test_api_location_keeps_prefix_modifier_and_body_limit():
    text = _conf()
    assert re.search(r"location\s+\^~\s+/api/\s*\{", text), "/api/ 必须带 ^~"
    block = _block(text, "location /api/")
    assert block is not None
    sizes = _directive_lines(block, "client_max_body_size")
    assert sizes == ["client_max_body_size 10m;"]
    assert "proxy_http_version 1.1;" in block
    assert 'proxy_set_header Connection "";' in block


def test_ws_location_proxies_to_biz_and_keeps_upgrade():
    block = _block(_conf(), "location /ws/")
    assert block is not None
    passes = _directive_lines(block, "proxy_pass")
    assert len(passes) == 1
    assert "http://aetrix_biz" in passes[0]
    versions = _directive_lines(block, "proxy_http_version")
    assert len(versions) == 1 and "1.1" in versions[0]
    headers = _directive_lines(block, "proxy_set_header")
    upgrade = [h for h in headers if h.startswith("proxy_set_header Upgrade")]
    assert len(upgrade) == 1 and "$http_upgrade" in upgrade[0]
    conn = [h for h in headers if h.startswith("proxy_set_header Connection")]
    assert len(conn) == 1 and "upgrade" in conn[0].lower()
    timeouts = _directive_lines(block, "proxy_read_timeout")
    assert len(timeouts) == 1
    m = re.search(r"(\d+)s", timeouts[0])
    assert m is not None and int(m.group(1)) >= 3600


def test_speedtest_location_proxies_to_biz():
    block = _block(_conf(), "location = /speedtest/bin")
    assert block is not None
    passes = _directive_lines(block, "proxy_pass")
    assert len(passes) == 1
    assert "http://aetrix_biz" in passes[0]
    assert "proxy_buffering off;" in block
    assert "gzip off;" in block
    conns = _directive_lines(block, "limit_conn")
    assert len(conns) == 1


def test_no_location_still_proxies_to_python_backend():
    # 第 3 批后 aetrix_backend 上游零引用（只剩上游块本身与
    # ${BACKEND_HOST} 占位渲染），随第 4 批停 aetrix-api 后再删。
    text = _conf()
    for m in re.finditer(r"proxy_pass\s+http://aetrix_backend\b", text):
        raise AssertionError(f"仍有 location 指回 Python: {m.group(0)}")


def test_index_html_no_cache_blocks_survive():
    text = _conf()
    for header in ("location = /index.html", "location = /admin/index.html"):
        block = _block(text, header)
        assert block is not None, header
        headers = _directive_lines(block, "add_header")
        assert any(
            "Cache-Control" in h and "no-cache" in h for h in headers
        ), header
