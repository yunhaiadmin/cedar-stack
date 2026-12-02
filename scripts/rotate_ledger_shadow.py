#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""账本影子操作流轮转（G9a 捕获文件的运维脚本）。

策略（设计稿 §4.2：按周轮转；翻闸后封存，长跑结束前不删）：

- 当前文件 ``ops.jsonl`` 的首行 ``ts`` 落在**上一个 ISO 周**时，
  整文件轮转为 ``ops-YYYY-Www.jsonl``（周取首行内容的周，不是
  文件 mtime 的周——跨周停写几天后再跑，仍按内容归属）；
- 体积安全阀：文件超过 ``LEDGER_SHADOW_MAX_BYTES``（默认 256MiB）
  时也轮转，名字带时间戳 ``ops-YYYYMMDD-HHMMSS.jsonl``；
- **永不删除**已轮转文件（未重放段必须保留；清理是 G9b 驱动
  消费完水位后另行决策的事，不在本脚本里）；
- 空文件 / 首行无合法 ``ts`` 时不轮转（只报状态）。

用法（在生产机上跑；api 容器内 ``/data`` 即共享卷）：

    python3 scripts/rotate_ledger_shadow.py          # 按需轮转一次
    python3 scripts/rotate_ledger_shadow.py --dry-run

建议由 cron 每周跑一次（与轮转周期对齐即可；脚本本身是幂等的，
多跑无害）。轮转是原子 ``os.rename``（同一文件系统内），进行中
的追加写（``O_APPEND``）不会丢行：重命名后旧 fd 继续写旧文件，
新追加写进新建的 ``ops.jsonl``——因此轮转后若旧文件还在被写，
那只是轮转前已打开的 fd 的尾巴，行本身不丢不重（驱动按文件 +
行偏移消费，见 G9b）。
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

OPS_DIR = os.environ.get("LEDGER_SHADOW_DIR", "/data/ledger-shadow")
OPS_FILE = os.environ.get("LEDGER_SHADOW_OPS_FILE",
                          os.path.join(OPS_DIR, "ops.jsonl"))
MAX_BYTES = int(os.environ.get("LEDGER_SHADOW_MAX_BYTES", str(256 * 1024 * 1024)))


def _parse_ts(line: str):
    try:
        record = json.loads(line)
        ts = record.get("ts")
        if not ts:
            return None
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001 — 首行非法即当无 ts 处理
        return None


def _week_tag(dt: datetime) -> str:
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _unique_path(path: str) -> str:
    """目标文件已存在时加 -2、-3 后缀（不覆盖已轮转文件）。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem}-{n}{ext}"):
        n += 1
    return f"{stem}-{n}{ext}"


def rotate(dry_run: bool = False) -> int:
    """轮转一次。返回 0（无动作 / 已轮转均为 0）。"""
    if not os.path.exists(OPS_FILE):
        print(f"no ops file yet: {OPS_FILE}")
        return 0
    size = os.path.getsize(OPS_FILE)
    first_ts = None
    with open(OPS_FILE, "r", encoding="utf-8") as fh:
        first_line = fh.readline()
        if first_line.strip():
            first_ts = _parse_ts(first_line)

    now = datetime.now(timezone.utc)
    target = None
    reason = ""
    if size > MAX_BYTES:
        stamp = now.strftime("%Y%m%d-%H%M%S")
        target = os.path.join(OPS_DIR, f"ops-{stamp}.jsonl")
        reason = f"size {size} > {MAX_BYTES}"
    elif first_ts is not None:
        current_week = _week_tag(now)
        file_week = _week_tag(first_ts)
        if file_week != current_week:
            target = os.path.join(OPS_DIR, f"ops-{file_week}.jsonl")
            reason = f"week {file_week} -> {current_week}"
    if target is None:
        print(f"no rotation needed: {OPS_FILE} "
              f"(size={size}, first_ts={first_ts})")
        return 0

    target = _unique_path(target)
    if dry_run:
        print(f"[dry-run] would rotate {OPS_FILE} -> {target} ({reason})")
        return 0
    os.rename(OPS_FILE, target)
    print(f"rotated {OPS_FILE} -> {target} ({reason})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印将要做的轮转，不实际改名")
    args = parser.parse_args()
    return rotate(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
