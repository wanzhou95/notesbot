#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给所有账号补建 07-Daily-日志 目录 + 同步 _index/目录说明.md、AGENTS.md。

用法（服务器上，notesbot 用户）：
    /srv/app/notesbot/venv/bin/python scripts/migrate_jilu_20261211.py [--dry-run]

幂等：目录已存在就跳过；目录说明/AGENTS 只在「不含 07-Daily-日志」时才重写。
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config

JILU_DIR = "07-Daily-日志"


def ensure_jilu_dirs(dry_run=False):
    users = config.load_users() or {}
    if not users:
        print("没有账号，退出。")
        return

    for name, info in users.items():
        d = config.NOTES_ROOT / info.get("dir", name)
        target = d / JILU_DIR
        action = "SKIP" if target.is_dir() else ("DRY" if dry_run else "MKDIR")
        print("[%s] %s -> %s" % (name, action, target.relative_to(config.NOTES_ROOT)))
        if not dry_run and not target.is_dir():
            target.mkdir(parents=True, exist_ok=True)

        # 同步目录说明（只在不含新目录时重写，保留用户手改）
        for fname in ("目录说明.md", "AGENTS.md"):
            p = d / "_index" / fname
            if not p.exists():
                continue
            txt = p.read_text(encoding="utf-8")
            if JILU_DIR in txt:
                print("      %s 已含日志目录，跳过" % fname)
                continue
            print("      %s 需要补日志条目（不自动改，见下方提示）" % fname)
            # 不自动改写用户手改的说明文件，只提示
    print("\n提示：目录说明.md / AGENTS.md 的日志条目，")
    print("如需让 AI 归类时读到「07-Daily-日志 不要归入」，需手动把新条目加进各自账号的")
    print("_index/AGENTS.md「归类规则」节。或跑 config.ensure_user_dirs 的模板重新生成。")


if __name__ == "__main__":
    dry = "--dry-run" in sys.argv
    ensure_jilu_dirs(dry_run=dry)
