# -*- coding: utf-8 -*-
"""每日日志（07-Daily-日志）：按天记录做了什么，可挂任务也可不挂。

与任务体系的硬边界（改这个模块前先读）：
- 日志只写 `07-Daily-日志/<年-月>/<日期>.md`，**不建任何任务目录**。
- `[task::名字]` 只是单向引用：不写任务文件、不改任务状态、不刷新任务总览。
- 任务侧要「看这个任务的日志」是只读跳转，反向也从不写入。

格式（一行一条，纯文本可 grep，Obsidian Dataview 也能查）：

    - HH:MM 内容 [task::任务名] #标签

`[task::]` 空值 = 明确「不挂任务」，与「没写这个字段」区分开。

步骤区复用 tasks.STEP_RE 的格式（`- [ ] N. 文本`），这样「做成技能卡」能直接读到步骤。

为什么 `parse_day` 不用 yaml 库：和 tasks.py 一样，frontmatter 只用 `k: v` 单行，
不引入依赖，也不会被用户手改的嵌套 yaml 搞崩。
"""
import re
from datetime import date as _date, datetime, timedelta
from pathlib import Path

import tasks
from config import user_dir

# ---------------- 常量 ----------------

JILU_DIR = "07-Daily-日志"        # 与 config.CATEGORIES 对齐；改名前先改 config
SUMMARY_DIR = "_汇总"
DRAFT_DIR = "_待审"
MAX_TEXT = 4000
MAX_TAGS = 12
MAX_TOOLS = 12

SECTIONS = ("记录", "步骤", "卡住", "明天")
RECORD_SECTION = "记录"
STEP_SECTION = "步骤"

WD = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

ENTRY_RE = re.compile(r"^\s*-\s*(\d{1,2}:\d{2})\s+(.*)$")
TASK_FIELD_RE = re.compile(r"\[task::([^\]]*)\]")
TOOL_FIELD_RE = re.compile(r"\[tool::([^\]]*)\]")
TAG_RE = re.compile(r"(?<!\S)#([\w\u4e00-\u9fff/]+)")
HEADING_RE = re.compile(r"^##\s*(\S.*)$")
STEP_COUNT_RE = re.compile(r"(?m)^\s*-\s*\[[ xX]\]\s*\d+\.")

DAY_TMPL = """# %(date)s %(weekday)s

## 记录

## 步骤

## 卡住

## 明天
"""


# ---------------- 小工具 ----------------

def _now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _as_date(d, strict=False):
    """接受 date / datetime / 'YYYY-MM-DD' / None（=今天）。

    API 用 strict=True，错日期直接报 400；读旧文件时才静默跳过坏日期。
    """
    if d is None or (isinstance(d, str) and not d.strip()):
        if strict and d is not None:
            raise ValueError("日期不能为空")
        return _date.today()
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, _date):
        return d
    s = str(d).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    if strict:
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return _date.today()


def _clean_words(values, limit):
    if isinstance(values, str):
        values = re.split(r"[,，、;；]+", values)
    out = []
    for value in (values or []):
        value = str(value).strip().lstrip("#")
        value = re.sub(r"[\[\]\r\n]", "", value)
        if value and value not in out:
            out.append(value)
        if len(out) >= limit:
            break
    return out


def _clean_text(text):
    # 行格式日志必须保持一条一行；正文中的换行压成空格，不允许伪造区块。
    return " ".join((text or "").split()).strip()[:MAX_TEXT]


def _without_tags(text):
    return TAG_RE.sub("", text or "").strip()


def _rel(user, p):
    try:
        return str(p.relative_to(user_dir(user))).replace("\\", "/")
    except Exception:
        return p.name


def _reindex(user, p):
    """写盘后更新向量索引。失败不影响写入（和 storage._reindex 同策略）。"""
    try:
        from rag import index_file
        index_file(user, _rel(user, p))
    except Exception:
        pass


# ---------------- 路径 ----------------

def month_dir(user, d):
    """`07-Daily-日志/2026-12/`，不存在就建。"""
    d = _as_date(d)
    p = user_dir(user) / JILU_DIR / d.strftime("%Y-%m")
    p.mkdir(parents=True, exist_ok=True)
    return p


def day_path(user, d=None):
    """`07-Daily-日志/2026-12/2026-12-11.md`（只算路径，不建文件）。"""
    d = _as_date(d)
    return month_dir(user, d) / ("%s.md" % d.strftime("%Y-%m-%d"))


def ensure_day(user, d=None):
    """当天文件不存在就按模板建，返回 Path。"""
    d = _as_date(d)
    p = day_path(user, d)
    if not p.exists():
        wd = WD[d.weekday()]
        fm = "\n".join([
            "title: %s" % d.strftime("%Y-%m-%d"),
            "type: daily",
            "date: %s" % d.strftime("%Y-%m-%d"),
            "weekday: %s" % wd,
            "tags: []",
            "created: %s" % _now_str(),
            "updated: %s" % _now_str(),
        ])
        # tasks._write_raw 拼的是 "---\n{fm}\n---\n{body}"，body 首行会顶在 --- 下一行。
        # 这里补一个空行，产出才是标准 Markdown（实测踩过）。
        body = "\n" + DAY_TMPL % {"date": d.strftime("%Y-%m-%d"), "weekday": wd}
        tasks._write_raw(p, fm, body)
        _reindex(user, p)
    return p


# ---------------- 解析 ----------------

def parse_day(path, rel=None):
    """单日文件 → {date, weekday, entries[], steps[], blocks{}, rel, mtime}。

    entries: [{time, text, task, tags}]    task 为 "" 表示不挂任务
    steps:   [{n, done, text}]             复用 tasks.STEP_RE
    blocks:  {区块名: [行]}                 卡住 / 明天 等自由区
    """
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return None
    raw, body = tasks.split_fm(text)
    fm = tasks.parse_fm(raw)

    entries, steps, blocks = [], [], {}
    cur = None
    for line in body.splitlines():
        m = HEADING_RE.match(line)
        if m:
            cur = m.group(1).strip()
            continue
        if cur == STEP_SECTION:
            sm = tasks.STEP_RE.match(line)
            if sm:
                steps.append({"n": int(sm.group(2)),
                              "done": sm.group(1).lower() == "x",
                              "text": sm.group(3).strip()})
            continue
        if cur == RECORD_SECTION:
            em = ENTRY_RE.match(line)
            if em:
                raw_content = em.group(2)
                tm = TASK_FIELD_RE.search(raw_content)
                task = (tm.group(1).strip() if tm else "")
                tools = [x.strip() for x in TOOL_FIELD_RE.findall(raw_content) if x.strip()]
                tags = TAG_RE.findall(raw_content)
                # text 里去掉 task/tool/tag 三个字段，避免正文残留 #标签 或 [task::]
                content = TASK_FIELD_RE.sub("", raw_content)
                content = TOOL_FIELD_RE.sub("", content)
                content = TAG_RE.sub("", content)
                # sub 之后会留双空格，先压空白再 strip（实测踩过）
                content = re.sub(r"\s+", " ", content).strip()
                entries.append({"time": em.group(1), "text": content,
                                "task": task, "tags": tags, "tools": tools})
                continue
        if cur and line.strip():
            blocks.setdefault(cur, []).append(line.rstrip())

    try:
        mtime = path.stat().st_mtime
    except Exception:
        mtime = 0
    return {
        "date": tasks.clean(fm.get("date")) or path.stem,
        "weekday": tasks.clean(fm.get("weekday")),
        "title": tasks.clean(fm.get("title")) or path.stem,
        "entries": entries,
        "steps": steps,
        "blocks": blocks,
        "rel": rel or path.name,
        "mtime": mtime,
    }


def read_day(user, d=None):
    p = day_path(user, d)
    if not p.exists():
        d = _as_date(d)
        return {"date": d.strftime("%Y-%m-%d"), "weekday": WD[d.weekday()],
                "title": d.strftime("%Y-%m-%d"), "entries": [], "steps": [],
                "blocks": {}, "rel": _rel(user, p), "mtime": 0}
    return parse_day(p, rel=_rel(user, p))


# ---------------- 写入 ----------------

def guess_task(user, text):
    """自动猜任务：遍历任务名，看哪个名字出现在正文里，取最长匹配。

    不要用 tasks.find_task(user, text) —— 它是「拿整句去任务名里找子串」，
    方向反了，传一整句话永远返回 None（实测踩过）。
    取最长匹配是为了「网页」不抢「网页版」。
    """
    if not text:
        return ""
    hits = []
    for t in tasks.list_tasks(user):
        nm = t["name"]
        if nm and nm in text:
            hits.append((len(nm), nm))
    if not hits:
        return ""
    hits.sort(reverse=True)
    return hits[0][1]


def add_entry(user, text, task=None, tags=None, d=None, section=RECORD_SECTION,
              tools=None):
    """追加一条。

    task=None → 自动猜（正文里出现任务名就挂上）
    task=""   → 明确不挂（写 [task::]）
    task="X"  → 指定
    section="步骤" 时写成 `- [ ] N. 文本`，其余区块写 `- HH:MM 文本`。
    tools 单独存为 `[tool::Python] [tool::FFmpeg]`，支持「用了什么」统计。
    """
    text = _clean_text(text)
    if not text:
        return {"ok": False, "msg": "内容是空的"}
    if section not in SECTIONS:
        return {"ok": False, "msg": "不支持的记录类型"}
    tags = _clean_words(tags, MAX_TAGS)
    tools = _clean_words(tools, MAX_TOOLS)
    if task is not None:
        task = _clean_words([task], 1)[0] if str(task).strip() else ""

    d = _as_date(d, strict=True)
    p = ensure_day(user, d)

    if section == STEP_SECTION:
        raw, body = tasks.split_fm(p.read_text(encoding="utf-8"))
        n = len(STEP_COUNT_RE.findall(body)) + 1
        line = "- [ ] %d. %s" % (n, text)
        if tags:
            line += " " + " ".join(("#" + t) if not t.startswith("#") else t for t in tags)
    else:
        if task is None:
            task = guess_task(user, text)
        line = "- %s %s" % (datetime.now().strftime("%H:%M"), text)
        if task:
            line += " [task::%s]" % task
        elif task == "":
            line += " [task::]"
        for t in tags:
            if not t.startswith("#"):
                t = "#" + t
            if t not in line:
                line += " " + t
        for tool in tools:
            line += " [tool::%s]" % tool

    raw, body = tasks.split_fm(p.read_text(encoding="utf-8"))
    if re.search(r"(?m)^##\s*%s\s*$" % re.escape(section), body):
        body = tasks._insert_under(body, section, line)
    else:
        body = body.rstrip() + "\n\n## %s\n\n%s\n" % (section, line)
    raw = tasks._fm_set(raw, "updated", _now_str())
    tasks._write_raw(p, raw, body)
    _reindex(user, p)
    return {"ok": True, "date": d.strftime("%Y-%m-%d"), "line": line,
            "rel": _rel(user, p), "task": task or ""}


def _rewrite_entries(user, d, fn):
    """按 fn(entries) -> entries 重写「记录」区，其他区块原样保留。

    不用逐行删除再插入：直接重建整个「记录」区，避免空行累积。
    """
    p = day_path(user, d)
    if not p.exists():
        return False
    raw, body = tasks.split_fm(p.read_text(encoding="utf-8"))
    day = parse_day(p)
    if day is None:
        return False
    entries = fn(list(day["entries"]))
    lines = []
    for e in entries:
        s = "- %s %s" % (e["time"], e["text"])
        if e.get("task"):
            s += " [task::%s]" % e["task"]
        elif e.get("task") == "":
            s += " [task::]"
        for t in (e.get("tags") or []):
            if not t.startswith("#"):
                t = "#" + t
            if t not in s:
                s += " " + t
        for tool in (e.get("tools") or []):
            s += " [tool::%s]" % tool
        lines.append(s)

    out, cur, done = [], None, False
    for ln in body.splitlines():
        m = HEADING_RE.match(ln)
        if m:
            cur = m.group(1).strip()
            out.append(ln)
            if cur == RECORD_SECTION and not done:
                out.append("")
                out.extend(lines)
                done = True
            continue
        if cur == RECORD_SECTION:
            continue          # 旧记录区内容丢掉（已重建）
        out.append(ln)
    raw = tasks._fm_set(raw, "updated", _now_str())
    tasks._write_raw(p, raw, "\n".join(out) + "\n")
    _reindex(user, p)
    return True


def delete_entry(user, d, index):
    """删第 index 条（0 起）。原文备份到 .trash/，不硬删。"""
    day = read_day(user, d)
    entries = day["entries"]
    if index < 0 or index >= len(entries):
        return {"ok": False, "msg": "没有第 %d 条" % (index + 1)}
    gone = entries[index]

    # 备份：整篇先抄一份进 .trash/
    try:
        p = day_path(user, d)
        trash = user_dir(user) / ".trash"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (trash / ("%s.before-del-%s.md" % (p.stem, stamp))).write_text(
            p.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        pass

    ok = _rewrite_entries(user, d, lambda es: [e for i, e in enumerate(es) if i != index])
    return {"ok": ok, "removed": gone}


def update_entry(user, d, index, text=None, task=None, tags=None, tools=None):
    """改第 index 条。None 表示不改对应字段。"""
    day = read_day(user, d)
    if index < 0 or index >= len(day["entries"]):
        return {"ok": False, "msg": "没有第 %d 条" % (index + 1)}

    def fn(es):
        e = dict(es[index])
        if text is not None:
            e["text"] = _clean_text(text)
        if task is not None:
            e["task"] = _clean_words([task], 1)[0] if str(task).strip() else ""
        if tags is not None:
            e["tags"] = _clean_words(tags, MAX_TAGS)
        if tools is not None:
            e["tools"] = _clean_words(tools, MAX_TOOLS)
        es[index] = e
        return es

    ok = _rewrite_entries(user, d, fn)
    return {"ok": ok}


def set_step_done(user, d, n, done=True):
    """勾掉当天步骤区第 n 步。只改日志文件，不动任何任务。"""
    p = day_path(user, d)
    if not p.exists():
        return {"ok": False, "msg": "当天没有日志"}
    raw, body = tasks.split_fm(p.read_text(encoding="utf-8"))
    hit = [False]
    new_body = []
    in_steps = False
    for ln in body.splitlines():
        m = HEADING_RE.match(ln)
        if m:
            in_steps = m.group(1).strip() == STEP_SECTION
            new_body.append(ln)
            continue
        if in_steps:
            sm = tasks.STEP_RE.match(ln)
            if sm and int(sm.group(2)) == int(n):
                hit[0] = True
                prefix = ln[:sm.start(1)]
                suffix = ln[sm.end(1):]
                new_body.append("%s%s%s" % (prefix, "x" if done else " ", suffix))
                continue
        new_body.append(ln)
    if not hit[0]:
        return {"ok": False, "msg": "没有第 %d 步" % n}
    raw = tasks._fm_set(raw, "updated", _now_str())
    tasks._write_raw(p, raw, "\n".join(new_body) + "\n")
    _reindex(user, p)
    return {"ok": True}


# ---------------- 聚合 ----------------

def list_days(user, limit=60, since=None, until=None):
    """倒序列出有内容的日志（空文件也算，说明那天开过）。"""
    base = user_dir(user) / JILU_DIR
    if not base.is_dir():
        return []
    since_d = _as_date(since) if since else None
    until_d = _as_date(until) if until else None
    out = []
    for p in sorted(base.rglob("*.md"), key=lambda x: x.name, reverse=True):
        # 排除 _汇总 / _待审 / 隐藏目录
        if any(part.startswith("_") or part.startswith(".") for part in p.parts[:-1]):
            continue
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", p.stem):
            continue
        d = _as_date(p.stem)
        if since_d and d < since_d:
            continue
        if until_d and d > until_d:
            continue
        item = parse_day(p, rel=_rel(user, p))
        if item:
            out.append(item)
        if limit and len(out) >= limit:
            break
    return out


def by_task(user, task_name, days=60):
    """某个任务相关的日志条目（跨天，倒序）。"""
    since = _date.today() - timedelta(days=days)
    out = []
    for day in list_days(user, since=since):
        for i, e in enumerate(day["entries"]):
            if e["task"] == task_name:
                out.append({**e, "date": day["date"], "index": i, "rel": day["rel"]})
    return out


def progress(user, days=14):
    """「正在做的事情 + 进度」：进行中任务 × 最近日志命中。

    返回三块：
    - tasks：status=doing 的任务，带 done/total、提及次数、最近几条日志
    - free_recent：没挂任务的最近记录（用户说「也可能不是某个任务的」）
    - days：近 N 天每天几条
    """
    since = _date.today() - timedelta(days=days)
    logs = list_days(user, since=since)

    by_name, free = {}, []
    for day in logs:
        for i, e in enumerate(day["entries"]):
            rec = {**e, "date": day["date"], "index": i, "rel": day["rel"]}
            if e["task"]:
                by_name.setdefault(e["task"], []).append(rec)
            else:
                free.append(rec)

    tasks_out = []
    for t in tasks.list_tasks(user):
        if t["status"] not in ("doing", "todo"):
            continue
        hits = by_name.get(t["name"], [])
        tasks_out.append({
            "slug": t["slug"], "name": t["name"], "status": t["status"],
            "done": t["done"], "total": t["total"],
            "mentions": len(hits),
            "last_date": hits[-1]["date"] if hits else "",
            "recent": hits[-5:][::-1],
        })
    tasks_out.sort(key=lambda x: (x["last_date"], x["mentions"]), reverse=True)

    return {
        "tasks": tasks_out,
        "free_recent": free[:20][::-1],
        "days": [{"date": d["date"], "count": len(d["entries"]),
                  "weekday": d["weekday"]} for d in logs],
        "range": days,
    }


def stats(user, days=30):
    """标签分布 + 任务分布 + 工具分布 + 每天条数。"""
    since = _date.today() - timedelta(days=days)
    logs = list_days(user, since=since)

    tag_cnt, task_cnt, tool_cnt, daily = {}, {}, {}, []
    total = 0
    for day in logs:
        n = len(day["entries"])
        total += n
        daily.append({"date": day["date"], "count": n, "weekday": day["weekday"]})
        for e in day["entries"]:
            for t in e.get("tags") or []:
                tag_cnt[t] = tag_cnt.get(t, 0) + 1
            for t in e.get("tools") or []:
                tool_cnt[t] = tool_cnt.get(t, 0) + 1
            key = e["task"] or "（未挂任务）"
            task_cnt[key] = task_cnt.get(key, 0) + 1

    return {
        "total": total,
        "days_with_log": len([d for d in daily if d["count"]]),
        "daily": daily,
        "tags": sorted(({"tag": k, "count": v} for k, v in tag_cnt.items()),
                       key=lambda x: -x["count"]),
        "tools": sorted(({"tool": k, "count": v} for k, v in tool_cnt.items()),
                        key=lambda x: -x["count"]),
        "tasks": sorted(({"name": k, "count": v} for k, v in task_cnt.items()),
                        key=lambda x: -x["count"]),
        "range": days,
    }


# ---------------- AI 总结 ----------------

def collect_range(user, start, end):
    """把一段日期的日志拼成归纳素材，格式对齐 digest._task_source 的风格。"""
    parts = []
    for day in list_days(user, since=start, until=end):
        seg = ["## %s %s" % (day["date"], day.get("weekday", ""))]
        if day["entries"]:
            for e in day["entries"]:
                tail = (" [任务：%s]" % e["task"]) if e["task"] else ""
                tags = (" " + " ".join("#" + t for t in e["tags"])) if e["tags"] else ""
                tools = (" " + " ".join("[工具：%s]" % t for t in e["tools"])) if e["tools"] else ""
                seg.append("- %s %s%s%s%s" % (e["time"], e["text"], tail, tags, tools))
        if day["steps"]:
            seg.append("")
            seg.append("### 步骤")
            seg += ["- [%s] %d. %s" % ("x" if s["done"] else " ", s["n"], s["text"])
                    for s in day["steps"]]
        for name in ("卡住", "明天"):
            if day["blocks"].get(name):
                seg.append("")
                seg.append("### %s" % name)
                # blocks 里存的已是 `- xxx` 整行，别再补 `- ` 前缀（实测踩过双破折号）
                seg += [x if x.startswith("- ") else ("- " + x) for x in day["blocks"][name]]
        if len(seg) > 1:
            parts.append("\n".join(seg))
    return "\n\n".join(parts)


def _period_title(start, end, mode):
    s, e = _as_date(start), _as_date(end)
    if mode == "monthly":
        return "%s 月度总结" % s.strftime("%Y-%m")
    # 周报：用「第 N 周」不如用日期区间直观
    if s == e:
        return "%s 日志总结" % s.strftime("%Y-%m-%d")
    return "%s 至 %s 总结" % (s.strftime("%m-%d"), e.strftime("%m-%d"))


def summarize(user, start, end, mode="weekly", title=""):
    """从日志生成周报/月报/教程/技能卡。

    mode=weekly|monthly → 落到 07-Daily-日志/_汇总/，直接可用（只是重新组织事实）
    mode=tutorial|skill → 落到 05-Skills-技能/_待审/，走现有审核闸门
    """
    start_d, end_d = _as_date(start), _as_date(end)
    if start_d > end_d:
        start_d, end_d = end_d, start_d

    src = collect_range(user, start_d, end_d)
    if len(src.strip()) < 40:
        return {"ok": False, "msg": "这段时间没有可归纳的记录（至少要有几条）"}

    import digest
    src_name = "%s ~ %s 日志" % (start_d.strftime("%Y-%m-%d"), end_d.strftime("%Y-%m-%d"))
    title = (title or "").strip() or _period_title(start_d, end_d, mode)

    try:
        if mode in ("tutorial", "skill"):
            md, aliases = digest._gen(title, src, "skill", src_name, user=user)
            p = digest._write_card(user, md, title, "skill", draft=True)
            return {"ok": True, "path": _rel(user, p), "draft": True,
                    "title": title, "aliases": aliases, "chars": len(src)}
        md, _aliases = digest._gen(title, src, "wiki", src_name, user=user)
    except Exception as e:
        return {"ok": False, "msg": "生成失败：%s: %s" % (type(e).__name__, str(e)[:160])}

    d = user_dir(user) / JILU_DIR / SUMMARY_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / ("%s.md" % digest._safe_name(title))
    i = 2
    while p.exists():
        p = d / ("%s-%d.md" % (digest._safe_name(title), i))
        i += 1
    p.write_text(md.rstrip() + "\n", encoding="utf-8")
    _reindex(user, p)
    return {"ok": True, "path": _rel(user, p), "draft": False,
            "title": title, "chars": len(src)}


def list_summaries(user):
    """已生成的周报/月报。"""
    d = user_dir(user) / JILU_DIR / SUMMARY_DIR
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            text = p.read_text(encoding="utf-8")
            raw, body = tasks.split_fm(text)
            fm = tasks.parse_fm(raw)
        except Exception:
            continue
        out.append({
            "name": p.stem,
            "rel": _rel(user, p),
            "title": tasks.clean(fm.get("title")) or p.stem,
            "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "chars": len(body),
        })
    return out


# ---------------- 给页面/命令用的组合视图 ----------------

def today_view(user):
    """日志页首屏：今天的记录 + 任务下拉候选 + 最近几天。"""
    today = _date.today()
    day = read_day(user, today)
    names = [t["name"] for t in tasks.list_tasks(user)]
    return {
        "date": day["date"],
        "weekday": day["weekday"],
        "entries": day["entries"],
        "steps": day["steps"],
        "blocks": day["blocks"],
        "rel": day["rel"],
        "task_names": names,
        "recent": [{"date": d["date"], "count": len(d["entries"]),
                    "weekday": d["weekday"]} for d in list_days(user, limit=7)],
    }


def week_range(d=None):
    """本周一 ~ 今天。"""
    d = _as_date(d)
    return d - timedelta(days=d.weekday()), d
