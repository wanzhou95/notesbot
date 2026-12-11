#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提交前安全检查：防止把别人的开发弄丢。

用法：
    python scripts/preflight.py              # 检查本地
    python scripts/preflight.py --remote     # 额外检查服务器现状（需 ssh）

退出码：
    0 = 通过
    1 = 有阻塞问题，不要提交 / 不要部署

检查项：
    1. 是否落后远端（需先合并）
    2. 改动里有没有整段删除别人的 import / 路由 / 常量
    3. CATEGORIES 目录名有没有被改小
    4. 部署前：服务器上有本地没有的模块吗
"""
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BLOCKERS = []
WARNS = []
OKS = []


def sh(cmd, cwd=None, check=False):
    r = subprocess.run(cmd, shell=True, cwd=cwd or ROOT,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        return ""
    return r.stdout.strip()


def block(msg):
    BLOCKERS.append(msg)


def warn(msg):
    WARNS.append(msg)


def ok(msg):
    OKS.append(msg)


# ---------- 1. 远端同步状态 ----------
def check_remote_sync():
    sh("git fetch origin --quiet")
    behind = sh("git log --oneline HEAD..origin/main")
    if behind:
        names = [l for l in behind.splitlines() if l.strip()]
        block("落后 origin/main %d 个提交，先 git rebase/merge 再提交：\n      %s"
              % (len(names), "\n      ".join(names[:5])))
    else:
        ok("与 origin/main 同步")

    ahead = sh("git log --oneline origin/main..HEAD")
    if ahead:
        n = len([l for l in ahead.splitlines() if l.strip()])
        warn("本地领先 origin/main %d 个提交（记得提交后推送，或说明为何不推）" % n)


# ---------- 2. 破坏性删除检查 ----------
PROTECT_PATTERNS = [
    (r"^import\s+\w+", "import 语句"),
    (r"^from\s+\w+\s+import", "from import"),
    (r"@app\.(get|post|put|delete|patch)\(", "API 路由"),
    (r"^\w+_DIR\s*=", "目录常量"),
    (r"^(CATEGORIES|SKILL_DIR|WIKI_DIR|VIDEO_DIR|PROJECTS)\s*=", "分类/目录常量"),
    (r'^\s*"\d\d-[\w\u4e00-\u9fff-]+"', "目录名字面量"),
]


def check_destructive_deletions():
    # 只看已跟踪文件的改动（未跟踪的新文件不算删除）
    diff = sh("git diff --unified=0 HEAD")
    if not diff:
        ok("无未提交改动")
        return

    deleted = [l for l in diff.splitlines()
               if l.startswith("-") and not l.startswith("---")]
    hits = []
    for ln in deleted:
        body = ln[1:]
        for pat, label in PROTECT_PATTERNS:
            if re.search(pat, body):
                hits.append((label, body.strip()[:90]))
                break

    if hits:
        block("检测到删除受保护内容（可能是别人的代码），逐条确认是否你本意要删：")
        for label, body in hits[:15]:
            BLOCKERS.append("      [%s] %s" % (label, body))
        if len(hits) > 15:
            BLOCKERS.append("      …还有 %d 条" % (len(hits) - 15))
    else:
        ok("无受保护内容的删除（import / 路由 / 目录常量）")

    # 大段删除提示
    if len(deleted) > 80:
        warn("删除了 %d 行，规模较大，确认不是误删整个文件" % len(deleted))


# ---------- 3. CATEGORIES 是否被改小 ----------
def check_categories():
    cfg = ROOT / "config.py"
    if not cfg.exists():
        return
    text = cfg.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"CATEGORIES\s*=\s*\[(.*?)\]", text, re.S)
    if not m:
        warn("config.py 里找不到 CATEGORIES")
        return
    cur = re.findall(r'"([^"]+)"', m.group(1))

    # 与 HEAD 版本对比
    old_text = sh("git show HEAD:config.py")
    old_m = re.search(r"CATEGORIES\s*=\s*\[(.*?)\]", old_text or "", re.S)
    if not old_m:
        ok("CATEGORIES 当前 %d 项：%s" % (len(cur), "、".join(cur)))
        return
    old = re.findall(r'"([^"]+)"', old_m.group(1))

    removed = [c for c in old if c not in cur]
    added = [c for c in cur if c not in old]
    if removed:
        block("CATEGORIES 里删掉了目录：%s\n"
              "      如果是别人加的目录，保留它；确实要删请说明原因。" % "、".join(removed))
    else:
        ok("CATEGORIES 未删任何目录（当前 %d 项%s）"
           % (len(cur), ("，新增 " + "、".join(added)) if added else ""))


# ---------- 4. 服务器现状（可选） ----------
def check_server():
    # 服务器地址从环境变量读，别把真实 IP 写进仓库（会被 pre-commit 拦）
    host = os.environ.get("NOTESBOT_HOST", "").strip()
    if not host:
        warn("未设置 NOTESBOT_HOST，跳过服务器检查"
             "（部署前请 export NOTESBOT_HOST=<你的服务器>）")
        return
    r = subprocess.run(
        'ssh -o BatchMode=yes -o ConnectTimeout=8 %s '
        '"ls -1 /srv/app/notesbot/app/*.py 2>/dev/null | xargs -n1 basename | tr \'\\n\' \' \'"' % host,
        shell=True, capture_output=True, text=True)
    if r.returncode != 0:
        warn("连不上服务器，跳过服务器检查")
        return
    remote = set((r.stdout or "").split())
    local = {p.name for p in ROOT.glob("*.py")}

    only_remote = sorted(remote - local)
    if only_remote:
        block("服务器上有本地没有的模块：%s\n"
              "      它们可能属于别人正在开发的功能。部署前务必确认，"
              "传 web.py 时不能删掉对应的 import 和路由。" % "、".join(only_remote))
    else:
        ok("服务器模块本地都有（%d 个）" % len(remote))

    # 关键：本地 web.py 是否 import 了本地不存在的模块
    web = ROOT / "web.py"
    if web.exists():
        imports = re.findall(r"^import\s+(\w+)", web.read_text(encoding="utf-8", errors="replace"), re.M)
        missing = [m for m in imports if m not in local and m not in sys.builtin_module_names
                   and (ROOT / (m + ".py")).exists() is False]
        # 只关心项目内模块
        proj_missing = [m for m in imports
                        if not (ROOT / (m + ".py")).exists()
                        and not (ROOT / m).is_dir()]
        # 过滤标准库/第三方
        std = {"os", "re", "sys", "time", "json", "shutil", "secrets", "html",
               "datetime", "pathlib", "typing", "contextlib", "subprocess"}
        third = {"fastapi", "starlette", "httpx", "langgraph", "uvicorn"}
        suspicious = [m for m in proj_missing if m not in std and m not in third]
        if suspicious:
            block("web.py 里 import 了项目内不存在的模块：%s\n"
                  "      部署会把服务打挂，或说明你漏提交了文件。" % "、".join(suspicious))


# ---------- 输出 ----------
def main():
    do_server = "--remote" in sys.argv

    check_remote_sync()
    check_destructive_deletions()
    check_categories()
    if do_server:
        check_server()

    print("\n" + "=" * 62)
    print("提交前安全检查")
    print("=" * 62)

    for m in OKS:
        print("  OK    " + m)
    for m in WARNS:
        print("  WARN  " + m)
    for m in BLOCKERS:
        print("  STOP  " + m)

    print("=" * 62)
    if BLOCKERS:
        print("结果：有 %d 项阻塞，**不要提交 / 不要部署**" % len(BLOCKERS))
        print("先按上面的提示合并或恢复，再跑一次。")
        return 1
    print("结果：通过%s" % ("（含服务器检查）" if do_server else "（本地；部署前加 --remote）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
