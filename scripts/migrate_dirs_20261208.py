#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把知识库根目录改成带中文后缀的新名字，并迁移所有依赖旧名字的数据。

背景：PARA 七个根目录改成「英文编号 + 中文说明」的形式，让人一眼看懂。
单纯 mv 会打断三类依赖，所以这个脚本一起处理：
  1. _index/归纳台账.md  第 4 列「产出」存的是文件相对路径，审核流程靠它反查源
  2. _index/整理台账.md  第 4 列「笔记」、第 5 列「分类」，上传去重靠它判断
  3. 笔记 frontmatter 的 category 字段，记录的是所属分类目录

故意不改：文件操作日志.md / index.md / 体检报告.md 里的历史路径，
那是当时发生的事实，改写等于伪造记录。

用法：
    python migrate_dirs_20261208.py              # 干跑，只打印计划
    python migrate_dirs_20261208.py --apply      # 真正执行
    python migrate_dirs_20261208.py --apply --user wanzhou   # 只处理一个账号
"""
import argparse
import os
import re
import shutil
import sys
from pathlib import Path

NOTES_ROOT = Path(os.environ.get("NOTES_ROOT", "/srv/notes"))

# 旧名 -> 新名（顺序无关，映射里没有的目录不动）
RENAME = {
    "01-Projects": "01-Projects-任务",
    "02-Areas": "02-Areas-知识",
    "03-Resources": "03-Resources-资源",
    "04-Archive": "04-Archive-暂存",
    "05-Skills": "05-Skills-技能",
    "06-Wiki": "06-Wiki-定义",
}

# 已经替换过就不再重复加后缀：后面紧跟 - 或字母数字（含中文）时不算命中
_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(" + "|".join(re.escape(k) for k in RENAME) + r")(?![-\w])"
)

SKIP_DIRS = {".trash", ".stversions", ".obsidian", ".git"}


def repl(text):
    """把文本里的旧目录名换成新名；已是新名的不会二次追加。"""
    return _NAME_RE.sub(lambda m: RENAME[m.group(1)], text)


def users(root, only=None):
    out = []
    for p in sorted(root.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        if only and p.name != only:
            continue
        out.append(p)
    return out


def walk_md(root):
    """遍历根目录下所有 md，跳过同步/版本目录。"""
    for p in root.rglob("*.md"):
        if set(p.relative_to(root).parts) & SKIP_DIRS:
            continue
        yield p


def plan_renames(root):
    """返回 [(src, dst, 状态)]，状态为 ok / skip-已存在 / skip-缺失。"""
    ops = []
    for old, new in RENAME.items():
        src, dst = root / old, root / new
        if src.is_dir() and not dst.exists():
            ops.append((src, dst, "ok"))
        elif dst.exists():
            ops.append((src, dst, "skip-已存在新名"))
        else:
            ops.append((src, dst, "skip-旧目录不存在"))
    return ops


def fix_frontmatter(root, apply):
    """改笔记里 category 字段的取值。返回改动行数。"""
    n = 0
    pat = re.compile(r"(?m)^(category:\s*)(" + "|".join(re.escape(k) for k in RENAME) + r")\s*$")
    for p in walk_md(root):
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        new = pat.sub(lambda m: m.group(1) + RENAME[m.group(2)], txt)
        if new != txt:
            n += 1
            if apply:
                p.write_text(new, encoding="utf-8")
    return n


def fix_ledger(root, name, apply):
    """台账表格里以旧目录名开头的单元格，整体换前缀。返回改动行数。"""
    p = root / "_index" / name
    if not p.is_file():
        return 0
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    out, n = [], 0
    for ln in lines:
        if ln.startswith("|") and not set(ln.strip()) <= set("|-: "):
            cells = ln.split("|")
            changed = False
            for i, c in enumerate(cells):
                s = c.strip()
                for old, new in RENAME.items():
                    if s == old or s.startswith(old + "/"):
                        cells[i] = c.replace(old, new, 1)
                        changed = True
                        break
            if changed:
                ln = "|".join(cells)
                n += 1
        out.append(ln)
    if apply and n:
        p.write_text("\n".join(out) + "\n", encoding="utf-8")
    return n


def fix_docs(root, apply):
    """目录说明 / AGENTS 契约里的目录名。返回改动文件数。"""
    n = 0
    for name in ("目录说明.md", "AGENTS.md"):
        p = root / "_index" / name
        if not p.is_file():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        new = repl(txt)
        if new != txt:
            n += 1
            if apply:
                p.write_text(new, encoding="utf-8")
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正执行（默认只打印计划）")
    ap.add_argument("--user", help="只处理某个账号目录")
    args = ap.parse_args()
    apply = args.apply

    print("=" * 72)
    print("知识库根目录改名" + ("（执行）" if apply else "（干跑，不改任何文件）"))
    print("根目录:", NOTES_ROOT)
    print("=" * 72)

    total_ren = total_doc = total_led = total_fm = 0
    for u in users(NOTES_ROOT, args.user):
        print("\n## 账号：%s" % u.name)
        ops = plan_renames(u)
        for src, dst, st in ops:
            if st == "ok":
                # 统计要搬的文件数，方便预估
                cnt = sum(1 for _ in src.rglob("*") if _.is_file())
                print("  改名 %-14s -> %-18s (%d 个文件)" % (src.name, dst.name, cnt))
                total_ren += 1
                if apply:
                    shutil.move(str(src), str(dst))
            else:
                print("  跳过 %-14s (%s)" % (src.name, st))

        if apply:
            d = fix_docs(u, apply)
            l1 = fix_ledger(u, "归纳台账.md", apply)
            l2 = fix_ledger(u, "整理台账.md", apply)
            f = fix_frontmatter(u, apply)
        else:
            # 干跑也要知道会改多少，所以用只读方式数一遍
            d = fix_docs(u, False)
            l1 = fix_ledger(u, "归纳台账.md", False)
            l2 = fix_ledger(u, "整理台账.md", False)
            f = fix_frontmatter(u, False)

        print("  文档：目录说明/AGENTS 改动 %d 个文件" % d)
        print("  台账：归纳台账 %d 行，整理台账 %d 行" % (l1, l2))
        print("  笔记：frontmatter category 改动 %d 个文件" % f)
        total_doc += d
        total_led += l1 + l2
        total_fm += f

    print("\n" + "=" * 72)
    print("合计：改名 %d 个目录，文档 %d 个，台账 %d 行，笔记 %d 个"
          % (total_ren, total_doc, total_led, total_fm))
    if not apply:
        print("这是干跑。加 --apply 才会真正执行。")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    sys.exit(main())
