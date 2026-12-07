# -*- coding: utf-8 -*-
"""把服务代码里的 6 个旧目录名统一改成带中文后缀的新名。

为什么单独写脚本而不是手工改：名称引用散在 20 个文件、60 多处，
其中包括常量、prompt 模板、提示文案、前端文案。手工改必然漏。

安全点：
- 正则带前后边界，已经是新名的（后面紧跟 - 或字母数字）不会二次追加后缀
- 只改指定文件清单，不做全仓扫描，避免误伤
- 默认 dry-run，--apply 才写入
"""
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent

RENAME = {
    "01-Projects": "01-Projects-任务",
    "02-Areas": "02-Areas-知识",
    "03-Resources": "03-Resources-资源",
    "04-Archive": "04-Archive-暂存",
    "05-Skills": "05-Skills-技能",
    "06-Wiki": "06-Wiki-定义",
}

PAT = re.compile(
    r"(?<![A-Za-z0-9_-])(" + "|".join(re.escape(k) for k in RENAME) + r")(?![-\w])"
)

FILES = [
    "config.py", "tasks.py", "skills.py", "digest.py", "video.py",
    "persona.py", "rag.py", "index.py", "lint.py", "review.py",
    "fileops.py", "upload.py", "storage.py", "export.py",
    "agent_qa.py", "graph.py", "web.py",
    "static/index.html",
    "README.md", "使用说明.md",
]


def main():
    apply = "--apply" in sys.argv
    total_files = total_hits = 0
    print("模式:", "写入" if apply else "干跑")
    for rel in FILES:
        p = BASE / rel
        if not p.is_file():
            print("  缺失 %s" % rel)
            continue
        src = p.read_text(encoding="utf-8")
        hits = PAT.findall(src)
        if not hits:
            continue
        new = PAT.sub(lambda m: RENAME[m.group(1)], src)
        n = len(hits)
        total_files += 1
        total_hits += n
        stat = {}
        for h in hits:
            stat[h] = stat.get(h, 0) + 1
        detail = ", ".join("%s×%d" % (k, v) for k, v in sorted(stat.items()))
        print("  %-22s %2d 处  (%s)" % (rel, n, detail))
        if apply:
            p.write_text(new, encoding="utf-8")
    print("-" * 60)
    print("合计: %d 个文件, %d 处替换" % (total_files, total_hits))
    if not apply:
        print("干跑结束，加 --apply 写入")


if __name__ == "__main__":
    main()
