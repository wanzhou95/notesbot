# -*- coding: utf-8 -*-
"""重建全部账号的 RAG 索引，并做一次检索自检。

改名后向量库里存的相对路径全部失效（rag.search 会过滤不存在的路径），
必须全量重建，否则搜索是空的。
"""
import sys
import time

sys.path.insert(0, "/srv/app/notesbot/app")

import config  # noqa: E402
import rag  # noqa: E402


def main():
    config.reload_users()
    users = list(config.USERS.keys())
    print("账号:", users)
    total = {}
    for u in users:
        t0 = time.time()
        try:
            n = rag.reindex_user(u)
        except Exception as e:
            print("  %-10s 失败: %s" % (u, e))
            continue
        total[u] = n
        print("  %-10s %5d 段  用时 %.1fs" % (u, n, time.time() - t0))

    print("\n=== 检索自检 ===")
    for u in users:
        for q in ("面试知识点", "爬虫"):
            try:
                hits = rag.search(u, q, limit=3)
                print("  %-10s %-10s -> %d 条  %s" % (
                    u, q, len(hits),
                    (hits[0].get("path", "")[:44] if hits else "无结果")))
            except Exception as e:
                print("  %-10s %-10s -> 异常 %s" % (u, q, e))


if __name__ == "__main__":
    main()
