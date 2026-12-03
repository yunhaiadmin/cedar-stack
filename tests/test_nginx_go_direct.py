"""回归：docker/nginx.conf 的 Emby 协议面直达 Go 双服务（第 7 步第 2 批）。

背景：协议流量原经 Python 网关（aetrix_backend）按灰度接线二次转发
到 Go。灰度全量后 Python 只剩一跳转发，第 7 步把它摘掉：nginx 按
路径形态分流——只读面（cmd/readapi 注册表：Items 列表/计数/筛选/
详情、Users/{uid}/Items 与 Latest/Resume、Shows 季/集/NextUp、
Items/Persons 图片）直达 aetrix_readapi，其余协议面（/emby/ 前缀块
与裸根段名单块）直达 aetrix_proto。

分界全在路径形态：带动作后缀的路径（Similar/PlaybackInfo/Rating/
FavoriteItems/{id} 等）归 proto，只读路径归 readapi；正则 location
按文件顺序取首个命中，分流块必须排在裸根段名单块之前。本测试把
分流块的存在、上游、文件顺序与路径形态钉死；上游的动态重解析形态
由 tests/test_nginx_upstream_resolve.py 钉。
"""
from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
NGINX_CONF = REPO / "docker" / "nginx.conf"


def _regex_locations(text: str) -> list[tuple[str, str]]:
    """按文件顺序取全部正则 location 的 (正则, 块体)。"""
    out: list[tuple[str, str]] = []
    for m in re.finditer(r"location\s+~\s+(\S+)\s*\{", text):
        brace = text.find("{", m.start())
        depth = 0
        for i in range(brace, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    out.append((m.group(1), text[brace + 1:i]))
                    break
    return out


def _readapi_location(text: str) -> tuple[str, str] | None:
    for pattern, block in _regex_locations(text):
        if "aetrix_readapi" in block:
            return pattern, block
    return None


def test_readapi_split_location_exists_and_proxies():
    text = NGINX_CONF.read_text(encoding="utf-8")
    found = _readapi_location(text)
    assert found is not None
    pattern, block = found
    assert pattern.startswith("^(/emby)?/")
    assert "proxy_pass http://aetrix_readapi;" in block
    assert "proxy_http_version 1.1;" in block
    assert 'proxy_set_header Connection "";' in block
    assert "proxy_set_header X-Real-IP $remote_addr;" in block
    assert "proxy_read_timeout 300s;" in block
    assert "proxy_buffering off;" in block


def test_readapi_split_precedes_bare_segment_location():
    # 正则按文件顺序取首个命中：分流块不在前，裸根只读路径会被段
    # 名单块先抢去 proto（proto 无这些路由、只会 404）。
    text = NGINX_CONF.read_text(encoding="utf-8")
    locations = _regex_locations(text)
    readapi_idx = next(i for i, (_, b) in enumerate(locations)
                       if "aetrix_readapi" in b)
    bare_idx = next(i for i, (p, _) in enumerate(locations)
                    if "UserViews" in p)
    assert readapi_idx < bare_idx


def test_readapi_pattern_matching():
    text = NGINX_CONF.read_text(encoding="utf-8")
    found = _readapi_location(text)
    assert found is not None
    pattern, _ = found
    rx = re.compile(pattern)
    should_match = [
        "/Items",
        "/emby/Items",
        "/Items/Counts",
        "/Items/Filters",
        "/Items/Filters2",
        "/Items/Intros",
        "/Items/abc123",
        "/emby/Items/abc123",
        "/Items/abc123/Images/Primary",
        "/Items/abc123/Images/Primary/0",
        "/Users/u1/Views",
        "/Users/u1/Items",
        "/Users/u1/Items/Resume",
        "/Users/u1/Items/Latest",
        "/Users/u1/Items/abc123",
        "/Users/u1/PlayedItems",
        "/Users/u1/FavoriteItems",
        "/Users/u1/Shows/NextUp",
        "/Shows/NextUp",
        "/Shows/s1/Seasons",
        "/Shows/s1/Episodes",
        "/Persons/Some Name/Images/Primary",
    ]
    for path in should_match:
        assert rx.search(path), path
    should_not_match = [
        "/Items/abc123/Similar",          # proto 动作面
        "/Items/abc123/PlaybackInfo",
        "/Items/abc123/Ancestors",
        "/Items/abc123/Images",           # 无图片类型、无此路由
        "/Users/AuthenticateByName",      # proto 鉴权面
        "/Users/u1/Items/abc123/PlaybackInfo",
        "/Users/u1/Items/abc123/Rating",
        "/Users/u1/PlayedItems/abc123",   # proto 写面（POST/DELETE）
        "/Users/u1/FavoriteItems/abc123",
        "/Shows/s1/Similar",
        "/Shows/s1/MissingEpisodes",
        "/Persons",                       # proto 列表面
        "/System/Info",
        "/Genres",                        # proto 筛选面
        "/Videos/abc123/stream.mkv",      # proto 流面
        "/Sessions/Playing",
        "/Search/Hints",                  # 非 readapi 面：落裸根段名单块归 proto 承接
        "/library",                       # SPA 路由
        "/",
    ]
    for path in should_not_match:
        assert not rx.search(path), path
