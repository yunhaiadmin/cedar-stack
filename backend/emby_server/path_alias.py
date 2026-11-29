# -*- coding: utf-8 -*-
"""路径显示名映射：通知/播报文案里的内部路径 → 人能看懂的显示名。

口径（2026-11-29 NovaEmby 借鉴清单「扫库通知路径映射」小单）：
- 挂载级显示名复用 ``storage_mounts.name``（本来就有，管理端可改）；
- 来源级显示名是 ``library_sources.display_name``（本单新增），比挂载名
  更具体，命中时优先；
- 替换只发生在**文案组装/发送前**（入库播报、扫库完成播报、系统告警），
  入库/扫描逻辑、落库数据、日志一字不动；
- 没有任何配置命中的路径**原样返回**——不截断、不编造、不藏信息；
- 本模块任何失败都回落原文：通知链路绝不能因为别名失败而挂。
"""
import logging
import re

logger = logging.getLogger(__name__)

# 路径 token 的结尾字符集：空白与中英文标点。alias_text 按「前缀 + 后续
# 路径字符」整段匹配，避免把句子里紧贴路径的标点吃进路径里。
_PATH_TAIL = r"[^\s，。；：、（）【】《》\"'「」『』<>]*"


def _norm_sub(sub_path: str) -> str:
    """来源子目录归一：空/根目录统一成 ''（拼前缀时不带尾巴）。"""
    s = (sub_path or "").strip()
    if s in ("", "/"):
        return ""
    return s if s.startswith("/") else f"/{s}"


def build_alias_rules(db) -> list[tuple[str, str]]:
    """从库里建 [(内部路径前缀, 显示名)]，按前缀长度降序（最长优先）。

    - 来源级：``mount://<mount_id><sub_path>``（挂载行）或 ``sub_path``
      本身（本机行）→ display_name；
    - 挂载级：``mount://<id>`` → 挂载名；挂载自身的 ``path``
      （``drive:<盘id>`` / ``rclone:<remote>`` / 本机根目录）→ 挂载名。
    显示名空白视为没配，不建规则。
    """
    from backend.emby_server import models as em

    rules: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(prefix: str, display: str) -> None:
        prefix = (prefix or "").strip()
        display = (display or "").strip()
        if not prefix or not display or prefix in seen:
            return
        seen.add(prefix)
        rules.append((prefix, display))

    for row in db.query(em.LibrarySource).all():
        name = (getattr(row, "display_name", "") or "").strip()
        if not name:
            continue
        if row.mount_id is None:
            _add((row.sub_path or "").strip(), name)
        else:
            _add(f"mount://{row.mount_id}{_norm_sub(row.sub_path)}", name)

    for mount in db.query(em.StorageMount).all():
        name = (mount.name or "").strip()
        if not name:
            continue
        _add(f"mount://{mount.id}", name)
        mpath = (mount.path or "").strip()
        # 挂载自身路径太短（如 "/"）时建规则会误伤全站路径，跳过
        if len(mpath) >= 3:
            _add(mpath, name)

    rules.sort(key=lambda kv: len(kv[0]), reverse=True)
    return rules


def _join(display: str, rest: str) -> str:
    if not rest:
        return display
    if rest.startswith("/") or display.endswith("/"):
        return display + rest
    return f"{display}/{rest}"


def alias_path(path: str, rules: list[tuple[str, str]]) -> str:
    """单条路径换名：最长前缀命中 → 显示名 + 剩余相对路径；没命中原样。"""
    p = path or ""
    for prefix, display in rules:
        if p == prefix:
            return display
        if p.startswith(prefix + "/"):
            return _join(display, p[len(prefix):])
    return p


def alias_text(text: str, rules: list[tuple[str, str]]) -> str:
    """整段文案换名：文中出现的内部路径逐个换成显示名 + 相对路径。"""
    out = text or ""
    if not out or not rules:
        return out
    for prefix, display in rules:
        pattern = re.compile(re.escape(prefix) + _PATH_TAIL)

        def _do(m: re.Match, _prefix: str = prefix,
                _display: str = display) -> str:
            token = m.group(0)
            rest = token[len(_prefix):]
            # 边界守卫：前缀后必须正好结束或接 "/"，否则是另一条更长的
            # 路径（如 mount://1 不能吃掉 mount://12），原样不动。
            if rest and not rest.startswith("/"):
                return token
            return _join(_display, rest)

        out = pattern.sub(_do, out)
    return out


def alias_text_with_db(db, text: str) -> str:
    """带库的便捷入口：建规则 + 换名；任何异常都原样返回原文。"""
    if db is None or not text:
        return text or ""
    try:
        rules = build_alias_rules(db)
        if not rules:
            return text
        return alias_text(text, rules)
    except Exception:  # noqa: BLE001 — 别名失败绝不能拖挂通知
        logger.warning("路径显示名替换失败，按原文发送", exc_info=True)
        return text


def alias_path_with_db(db, path: str) -> str:
    """单条路径版便捷入口，失败回落原文。"""
    if db is None or not path:
        return path or ""
    try:
        return alias_path(path, build_alias_rules(db))
    except Exception:  # noqa: BLE001
        logger.warning("路径显示名替换失败，按原文返回", exc_info=True)
        return path
