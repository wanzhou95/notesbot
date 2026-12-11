# -*- coding: utf-8 -*-
"""小说创作（08-小说创作）：按书管理人物 / 世界观 / 剧情 / 大纲 / 章节。

设计边界（改这个模块前先读）：
- 文件即真相：所有数据都是 Markdown + frontmatter，落在 `08-小说创作/<书>/` 下，
  Obsidian 直接可见、可双链、可手改。不引入新数据库。
- 专用目录：`08-小说创作` 只由本模块写，`fileops.ALLOWED_TOP` 已排除它，
  自然语言「建目录/移动/改名」碰不到这里。
- RAG：人物/势力/地点/物品/剧情/大纲等「设定卡」正常进向量库（写章节时召回）；
  章节正文 `chapters/` 不进（见 `rag.skip_file` 对 `08-小说创作` 的排除）。
- 路径安全：所有目标都相对 `user_dir(user)/08-小说创作`，书名/卡名/章节名一律
  走 `storage.slugify`，并 `resolve()` + `startswith(root)` 双保险，拒绝越界。
"""
import re
from datetime import datetime
from pathlib import Path

import storage
import tasks
from config import user_dir

# ---------------- 常量 ----------------

NOVEL_DIR = "08-小说创作"        # 与 config.CATEGORIES 对齐；改名前先改 config

# 每本书内部的固定子目录（新建书时生成，Obsidian 可见）
BOOK_DIRS = ("settings", "characters", "factions", "places", "items",
             "plots", "outlines", "chapters")

# 卡类型 -> (子目录, frontmatter type 值)
KIND_DIR = {
    "character": ("characters", "character"),
    "faction": ("factions", "faction"),
    "place": ("places", "place"),
    "item": ("items", "item"),
    "plot": ("plots", "plot"),
}

CARD_STATUSES = ("active", "archived", "dead")          # 人物状态
CHAPTER_STATUSES = ("outline", "drafting", "done", "revised")
BOOK_STATUSES = ("ongoing", "finished", "paused")

STORY_TMPL = """---
title: %(title)s
type: book
genre: %(genre)s
status: ongoing
summary: %(summary)s
---

# %(title)s

> 题材：%(genre)s

%(summary)s
"""

INDEX_TMPL = """# %(title)s · 小说索引

> 本文件由小说功能自动生成，进度与一致性检查记录写在这里，手改不会丢。

## 当前进度

（写章节后更新）

## 一致性检查记录

（跑一致性检查后追加）
"""


# ---------------- 工具 ----------------

def novel_root(user):
    return user_dir(user) / NOVEL_DIR


def _slug(s, maxlen=40):
    return storage.slugify(s or "", maxlen) or "untitled"


def _as_list(v):
    """把 frontmatter 里的 `[a, b]` / `a, b` 解析成 list。"""
    if isinstance(v, list):
        return v
    out = re.findall(r"[^\s,\[\]\"'`]+", v or "")
    return [x for x in out if x and x != "-"]


def _parse_fm(path):
    """读文件的 (frontmatter dict, 正文)。"""
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return {}, ""
    raw, body = tasks.split_fm(text)
    return tasks.parse_fm(raw), body


def _reindex(user, path):
    """写卡后更新向量索引（惰性，失败不影响写入）。章节正文被 skip，无需调。"""
    try:
        from rag import index_file
        index_file(user, str(path.relative_to(user_dir(user))))
    except Exception:
        pass


def _book_dir(user, book):
    """按名字（或 slug）定位书目录，找不到返回 None。"""
    root = novel_root(user)
    if not book or not root.is_dir():
        return None
    target = _slug(book)
    for p in root.iterdir():
        if p.is_dir() and (p.name == book or _slug(p.name) == target):
            return p
    return None


def _book_subdir(user, book, sub):
    d = _book_dir(user, book)
    if not d:
        return None
    return d / sub


# ---------------- 书 ----------------

def list_books(user):
    root = novel_root(user)
    if not root.is_dir():
        return []
    out = []
    for p in sorted(root.iterdir()):
        if not p.is_dir() or p.name.startswith((".", "_")):
            continue
        if not (p / "story.md").is_file():
            continue
        fm, _ = _parse_fm(p / "story.md")
        out.append({
            "name": p.name,
            "title": fm.get("title") or p.name,
            "genre": fm.get("genre", ""),
            "status": fm.get("status", ""),
            "summary": fm.get("summary", ""),
        })
    return out


def create_book(user, name, genre="", summary=""):
    name = (name or "").strip()
    if not name:
        return None, "书名不能为空"
    root = novel_root(user)
    root.mkdir(parents=True, exist_ok=True)
    slug = _slug(name)
    d = root / slug
    if d.exists():
        return None, "已存在同名书"
    for sub in BOOK_DIRS:
        (d / sub).mkdir(parents=True, exist_ok=True)
    story = d / "story.md"
    story.write_text(STORY_TMPL % {
        "title": name, "genre": genre.strip(), "summary": summary.strip(),
    }, encoding="utf-8")
    (d / "_novel_index.md").write_text(INDEX_TMPL % {"title": name}, encoding="utf-8")
    return slug, ""


def current_book(user):
    st = storage.load_state(user)
    return st.get("novel_book") or ""


def switch_book(user, book):
    st = storage.load_state(user)
    st["novel_book"] = book
    storage.save_state(user, st)
    return book


# ---------------- 卡（人物/势力/地点/物品/剧情） ----------------

_CARD_FIELDS = {
    "character": ("camp", "desire", "traits", "power", "faction", "related"),
    "faction": ("ideal", "leader", "place", "related"),
    "place": ("desc", "faction", "related"),
    "item": ("desc", "owner", "related"),
    "plot": ("kind", "foreshadow_status", "related"),
}

# 卡 frontmatter 的展示名（中文），供前端渲染表头
_CARD_LABELS = {
    "character": {
        "camp": "身份/阵营", "desire": "核心欲望", "traits": "性格特征",
        "power": "境界/实力", "faction": "所属势力", "related": "关联人物",
    },
    "faction": {
        "ideal": "理念/目标", "leader": "核心人物", "place": "地理位置", "related": "关联",
    },
    "place": {"desc": "描述", "faction": "所属势力", "related": "关联"},
    "item": {"desc": "描述", "owner": "归属", "related": "关联"},
    "plot": {"kind": "类型", "foreshadow_status": "伏笔状态", "related": "关联"},
}


def _card_view(path, fm, kind):
    """把卡文件转成前端用的结构化 dict。"""
    fields = _CARD_FIELDS.get(kind, ())
    view = {"name": path.stem, "kind": kind}
    for f in fields:
        v = fm.get(f, "")
        if f == "traits" or f == "related":
            v = _as_list(v)
        view[f] = v
    view["title"] = fm.get("title") or path.stem
    view["status"] = fm.get("status", "")
    view["summary"] = fm.get("summary", "")
    return view


def list_cards(user, book, kind):
    if kind not in KIND_DIR:
        return []
    sub, _ = KIND_DIR[kind]
    cdir = _book_subdir(user, book, sub)
    if not cdir or not cdir.is_dir():
        return []
    out = []
    for p in sorted(cdir.glob("*.md")):
        if p.name.startswith("_"):
            continue
        fm, _ = _parse_fm(p)
        if fm.get("type") != KIND_DIR[kind][1]:
            continue
        out.append(_card_view(p, fm, kind))
    return out


def create_card(user, book, kind, fields):
    if kind not in KIND_DIR:
        return None, "未知卡片类型"
    sub, _type = KIND_DIR[kind]
    cdir = _book_subdir(user, book, sub)
    if not cdir:
        return None, "书不存在"
    name = (fields.get("title") or fields.get("name") or "").strip()
    if not name:
        return None, "名字不能为空"
    slug = _slug(name)
    p = cdir / ("%s.md" % slug)
    if p.exists():
        return None, "已存在同名卡"
    cdir.mkdir(parents=True, exist_ok=True)

    lines = ["---", "title: %s" % name, "type: %s" % _type,
             "novel: %s" % (book or ""), "status: active"]
    for f in _CARD_FIELDS[kind]:
        val = fields.get(f)
        if val is None or val == "":
            continue
        if isinstance(val, list):
            if f == "related":
                lines.append("related: %s" % ", ".join("[[%s]]" % x for x in val))
            else:
                lines.append("%s: [%s]" % (f, ", ".join(val)))
        else:
            lines.append("%s: %s" % (f, val))
    body = (fields.get("body") or fields.get("summary") or "").strip()
    lines.append("---")
    lines.append("")
    if body:
        lines.append("# %s" % name)
        lines.append("")
        lines.append(body)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _reindex(user, p)
    return str(p.relative_to(user_dir(user))).replace("\\", "/"), ""


# ---------------- 章节 ----------------

def list_chapters(user, book):
    cdir = _book_subdir(user, book, "chapters")
    if not cdir or not cdir.is_dir():
        return []
    out = []
    for p in sorted(cdir.glob("*.md")):
        if p.name.startswith("_"):
            continue
        fm, _ = _parse_fm(p)
        if fm.get("type") != "chapter":
            continue
        try:
            volume = int(fm.get("volume", 1) or 1)
            order = int(fm.get("order", 0) or 0)
        except Exception:
            volume, order = 1, 0
        out.append({
            "file": p.name,
            "title": fm.get("title") or p.stem,
            "volume": volume,
            "order": order,
            "status": fm.get("status", "drafting"),
            "summary": fm.get("summary", ""),
            "characters": _as_list(fm.get("characters", "")),
            "places": _as_list(fm.get("places", "")),
        })
    out.sort(key=lambda x: (x["volume"], x["order"]))
    return out


def _next_order(user, book, volume):
    chs = list_chapters(user, book)
    same = [c for c in chs if c["volume"] == volume]
    return (max(c["order"] for c in same) + 1) if same else 1


def create_chapter(user, book, title, volume=1, body=""):
    title = (title or "").strip()
    if not title:
        return None, "章节标题不能为空"
    cdir = _book_subdir(user, book, "chapters")
    if not cdir:
        return None, "书不存在"
    try:
        volume = int(volume or 1)
    except Exception:
        volume = 1
    order = _next_order(user, book, volume)
    fn = "vol-%d-ch-%03d-%s.md" % (volume, order, _slug(title, 30))
    p = cdir / fn
    fm = "\n".join([
        "---",
        "title: %s" % title,
        "type: chapter",
        "novel: %s" % (book or ""),
        "volume: %d" % volume,
        "order: %d" % order,
        "status: drafting",
        "---",
        "",
    ])
    p.write_text(fm + body.strip() + "\n", encoding="utf-8")
    return {"file": p.name, "volume": volume, "order": order}, ""


def _find_chapter(user, book, volume, order):
    cdir = _book_subdir(user, book, "chapters")
    if not cdir:
        return None
    try:
        volume, order = int(volume), int(order)
    except Exception:
        return None
    for p in cdir.glob("*.md"):
        fm, _ = _parse_fm(p)
        if fm.get("type") != "chapter":
            continue
        try:
            v, o = int(fm.get("volume", 1) or 1), int(fm.get("order", 0) or 0)
        except Exception:
            continue
        if v == volume and o == order:
            return p
    return None


def get_chapter(user, book, volume, order):
    p = _find_chapter(user, book, volume, order)
    if not p:
        return None
    fm, body = _parse_fm(p)
    return {
        "file": p.name,
        "title": fm.get("title") or p.stem,
        "volume": int(fm.get("volume", 1) or 1),
        "order": int(fm.get("order", 0) or 0),
        "status": fm.get("status", "drafting"),
        "summary": fm.get("summary", ""),
        "characters": _as_list(fm.get("characters", "")),
        "places": _as_list(fm.get("places", "")),
        "body": body.strip(),
    }


def save_chapter(user, book, volume, order, body, status=None):
    p = _find_chapter(user, book, volume, order)
    if not p:
        return None, "章节不存在"
    raw, _ = tasks.split_fm(p.read_text(encoding="utf-8"))
    if status and status in CHAPTER_STATUSES:
        raw = tasks._fm_set(raw, "status", status)
    p.write_text("---\n%s\n---\n\n%s\n" % (raw, (body or "").strip()), encoding="utf-8")
    return p.name, ""


# ---------------- 设定 / 世界观 ----------------

SETTINGS_FILES = ("world-setting.md", "genre-setting.md", "writing-style.md")


def _setting_text(user, book, name):
    """读 settings/ 下某个设定文件正文（不含 frontmatter），不存在返回空。"""
    sdir = _book_subdir(user, book, "settings")
    if not sdir:
        return ""
    p = sdir / name
    if not p.is_file():
        return ""
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        return ""
    _, body = tasks.split_fm(text)
    return body.strip()


def get_settings(user, book):
    """返回这本书的设定快照（世界观/题材/风格 + story.md 简介），供网页展示与 AI 上下文。"""
    d = _book_dir(user, book)
    out = {"title": book, "genre": "", "summary": "", "world": "", "genre_note": "", "style": ""}
    if d:
        fm, body = _parse_fm(d / "story.md")
        out.update({
            "title": fm.get("title") or book,
            "genre": fm.get("genre", ""),
            "summary": fm.get("summary", "") or body.strip()[:200],
        })
    out["world"] = _setting_text(user, book, "world-setting.md")
    out["genre_note"] = _setting_text(user, book, "genre-setting.md")
    out["style"] = _setting_text(user, book, "writing-style.md")
    return out


def save_setting(user, book, name, body):
    """写 settings/ 下某个设定文件（frontmatter 只保留 title/type）。"""
    if name not in SETTINGS_FILES:
        return None, "未知设定文件"
    sdir = _book_subdir(user, book, "settings")
    if not sdir:
        return None, "书不存在"
    sdir.mkdir(parents=True, exist_ok=True)
    title = {"world-setting.md": "世界观", "genre-setting.md": "题材设定",
             "writing-style.md": "写作风格"}[name]
    p = sdir / name
    p.write_text("---\ntitle: %s\ntype: setting\n---\n\n%s\n"
                 % (title, (body or "").strip()), encoding="utf-8")
    _reindex(user, p)
    return p.name, ""


# ---------------- AI 辅助（惰性接 LLM，失败不崩页面） ----------------

def _llm():
    """惰性创建 LLM 客户端，避免 import 本模块就强依赖 httpx / 密钥。"""
    from llm import LLMRouter
    return LLMRouter()


def _strip_fence(text):
    """剥掉 LLM 输出误带的 ```json / ```markdown 围栏。"""
    t = (text or "").strip()
    m = re.match(r"^```(?:json|markdown|md)?\s*\n(.*)\n```\s*$", t, re.S)
    if m:
        t = m.group(1).strip()
        return _strip_fence(t)
    return t


def _card_full_text(user, book, kind, name):
    """读某张卡的 (frontmatter dict, 正文)。name 支持标题或文件名 stem。"""
    if kind not in KIND_DIR:
        return {}, ""
    sub, _ = KIND_DIR[kind]
    cdir = _book_subdir(user, book, sub)
    if not cdir:
        return {}, ""
    target = _slug(name)
    for p in cdir.glob("*.md"):
        if p.stem == target:
            return _parse_fm(p)
    for p in cdir.glob("*.md"):
        fm, body = _parse_fm(p)
        if fm.get("title") == name:
            return fm, body
    return {}, ""


def gen_card(user, book, kind, hint):
    """给一句话设定，让 LLM 按 frontmatter 结构补全一张卡，返回结构化字段（不落盘）。"""
    if kind not in KIND_DIR:
        return None, "未知卡片类型"
    if not (hint or "").strip():
        return None, "给一句话设定才能生成"
    fields = _CARD_FIELDS[kind]
    labels = _CARD_LABELS[kind]
    prompt = (
        "你是小说设定助手。根据用户一句话，生成一张「%s」卡，只输出 JSON，不要解释、不要 Markdown 代码块。\n"
        "字段：title(名字，必填)、status(固定 active)，以及：%s\n"
        "其中 traits/related 是数组，其余是字符串；拿不准的字段填空字符串。\n\n"
        "用户一句话：%s"
        % (KIND_DIR[kind][1],
           "、".join("%s(%s)" % (f, labels.get(f, f)) for f in fields),
           hint.strip()[:400])
    )
    raw = _llm().chat_messages(
        [{"role": "user", "content": prompt}],
        tier="router", max_tokens=600, models=["glm-4.7-flash"])
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "生成失败，稍后重试"
    raw = _strip_fence(raw)
    m = re.search(r"\{[^{}]*\}", raw, re.S)
    if not m:
        return None, "生成结果解析失败"
    try:
        import json
        d = json.loads(m.group(0))
    except Exception:
        return None, "生成结果解析失败"
    if not isinstance(d, dict) or not d.get("title"):
        return None, "生成结果缺名字"
    return d, ""


def _open_foreshadows(user, book):
    """未回收的伏笔卡（kind=foreshadow 且 foreshadow_status=open）。"""
    out = []
    for c in list_cards(user, book, "plot"):
        if c.get("kind") == "foreshadow" and c.get("foreshadow_status") != "closed":
            out.append(c)
    return out


def chapter_context(user, book, volume, order, limit_chars=6000):
    """组装写章节要带上的上下文：设定 → 风格 → 关联人物 → 前文 → 伏笔 → 世界规则。

    返回结构：{blocks: [标题, 内容], text: 拼接后纯文本}。
    """
    ch = get_chapter(user, book, volume, order)
    blocks = []
    st = get_settings(user, book)
    if st["genre"]:
        blocks.append(["题材", st["genre"]])
    if st["style"]:
        blocks.append(["写作风格", st["style"]])
    if st["world"]:
        blocks.append(["世界观", st["world"]])

    if ch:
        chars = ch.get("characters") or []
        for name in chars[:4]:
            fm, body = _card_full_text(user, book, "character", name)
            if fm:
                blocks.append(["人物·%s" % name, body.strip() or fm.get("summary", "")])

    if ch:
        prev = []
        for o in range(max(1, order - 2), order):
            pc = get_chapter(user, book, volume, o)
            if pc and pc["body"]:
                prev.append("第%d章《%s》：%s" % (o, pc["title"], pc["body"][:300]))
        if prev:
            blocks.append(["前文", "\n".join(prev)])

    fs = _open_foreshadows(user, book)
    if fs:
        blocks.append(["未回收伏笔", "\n".join("- %s：%s" % (f["title"], f.get("summary", "")) for f in fs)])

    text = "\n\n".join("【%s】\n%s" % (t, c) for t, c in blocks)
    if len(text) > limit_chars:
        text = text[:limit_chars]
    return {"blocks": blocks, "text": text}


def write_chapter(user, book, volume, order, instruction="", max_tokens=1500):
    """AI 续写/写正文：带上 chapter_context 召回，追加到本章正文后。返回追加后的全文。"""
    ch = get_chapter(user, book, volume, order)
    if not ch:
        return None, "章节不存在"
    ctx = chapter_context(user, book, volume, order)
    prompt = (
        "你是小说作者，续写下面的章节。严格保持既有文风、人设与世界观，不要写崩设定。\n\n"
        + (("本章要求：%s\n\n" % instruction.strip()) if instruction.strip() else "")
        + "已知设定与上下文：\n%s\n\n"
        "本章标题：%s\n已有正文：\n%s\n\n"
        "请接着写下一段（自然衔接，不重复已有内容，500~800 字）："
        % (ctx["text"] or "（无）", ch["title"], (ch["body"] or "（空）")[-1500:])
    )
    raw = _llm().chat_messages(
        [{"role": "user", "content": prompt}],
        tier="router", max_tokens=max_tokens, models=["glm-4.7-flash"])
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "续写失败，稍后重试"
    new_body = (ch["body"] + "\n\n" + raw.strip()).strip()
    _, err = save_chapter(user, book, volume, order, new_body, status="drafting")
    if err:
        return None, err
    return new_body, ""


def check_consistency(user, book):
    """五维一致性检查：时间线/人物关系/世界观/伏笔/能力等级。只出报告，不改正文。"""
    chs = list_chapters(user, book)
    if not chs:
        return None, "还没有章节"
    chars = list_cards(user, book, "character")
    plots = list_cards(user, book, "plot")
    st = get_settings(user, book)

    char_sum = "\n".join("- %s（%s，%s，%s）" % (
        c["title"], c.get("camp", ""), c.get("desire", ""), c.get("power", "")) for c in chars)
    plot_sum = "\n".join("- %s（%s，伏笔%s）" % (
        c["title"], c.get("kind", ""), c.get("foreshadow_status", "")) for c in plots)
    ch_sum = "\n".join("- 第%d卷%d章《%s》：%s" % (
        c["volume"], c["order"], c["title"], (c.get("summary") or "")) for c in chs[:20])

    prompt = (
        "你是小说一致性审校。对这本书做五维检查：时间线、人物关系、世界观、伏笔回收、能力等级。\n"
        "世界观：%s\n人物卡：\n%s\n剧情卡：\n%s\n章节清单（前20章）：\n%s\n\n"
        "只输出检查结论，按五个维度分节（## 时间线 / ## 人物关系 / ## 世界观 / ## 伏笔 / ## 能力等级），"
        "每节列出「发现的问题」；没问题的维度写「暂未发现」。不要编造，只依据给的材料。"
        % (st["world"] or "（无）", char_sum or "（无）", plot_sum or "（无）", ch_sum)
    )
    raw = _llm().chat_messages(
        [{"role": "user", "content": prompt}],
        tier="router", max_tokens=1200, models=["glm-4.7-flash"])
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "检查失败，稍后重试"
    return _strip_fence(raw).strip(), ""


def relations_graph(user, book):
    """扫人物卡的 related / faction，生成关系网节点与边（供前端画图）。"""
    chars = list_cards(user, book, "character")
    names = {c["title"] for c in chars}
    nodes = [{"id": c["title"], "camp": c.get("camp", ""),
              "faction": c.get("faction", "")} for c in chars]
    edges = []
    seen = set()
    for c in chars:
        for r in (c.get("related") or []):
            r = r.strip()
            if not r or r == c["title"]:
                continue
            key = tuple(sorted([c["title"], r]))
            if key in seen:
                continue
            seen.add(key)
            edges.append({"source": c["title"], "target": r,
                          "exists": r in names})
        if c.get("faction"):
            key = ("@faction", c["faction"], c["title"])
            if key not in seen:
                seen.add(key)
                edges.append({"source": c["faction"], "target": c["title"],
                              "type": "faction", "exists": True})
    return {"nodes": nodes, "edges": edges}


# ---------------- M3：去 AI 味 + 伏笔回收 ----------------

def polish(user, book, volume, order, max_tokens=1500):
    """对某章正文做去 AI 味润色：清翻译腔/过度总结/对话同质化。返回润色后全文（不落盘，交用户定夺）。"""
    ch = get_chapter(user, book, volume, order)
    if not ch or not ch["body"].strip():
        return None, "章节没有正文可润色"
    st = get_settings(user, book)
    prompt = (
        "你是小说文字编辑。对下面正文做「去 AI 味」润色，保持原意、原文风、原篇幅，"
        "不要扩写、不要加新情节。重点清除：\n"
        "1. 翻译腔（欧化长句、被动句堆砌）\n"
        "2. 过度总结/说教（「总而言之」「这一刻他明白了」这类）\n"
        "3. 对话同质化（所有角色一个腔调）\n"
        "4. 陈词滥调的比喻（「仿佛在诉说」类）\n\n"
        + (("写作风格：%s\n\n" % st["style"]) if st["style"] else "")
        + "正文：\n%s\n\n直接输出润色后的全文，不要解释。" % ch["body"]
    )
    raw = _llm().chat_messages(
        [{"role": "user", "content": prompt}],
        tier="router", max_tokens=max_tokens, models=["glm-4.7-flash"])
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "润色失败，稍后重试"
    return _strip_fence(raw).strip(), ""


def _plot_path(user, book, name):
    cdir = _book_subdir(user, book, "plots")
    if not cdir:
        return None
    target = _slug(name)
    for p in cdir.glob("*.md"):
        if p.stem == target:
            return p
    return None


def set_foreshadow(user, book, name, closed=True):
    """回收/重开伏笔卡：foreshadow_status open <-> closed。"""
    p = _plot_path(user, book, name)
    if not p:
        return None, "剧情卡不存在"
    fm, _ = _parse_fm(p)
    if fm.get("kind") != "foreshadow":
        return None, "这不是伏笔卡（kind 不是 foreshadow）"
    raw, body = tasks.split_fm(p.read_text(encoding="utf-8"))
    raw = tasks._fm_set(raw, "foreshadow_status", "closed" if closed else "open")
    p.write_text("---\n%s\n---\n\n%s\n" % (raw, body.strip()), encoding="utf-8")
    _reindex(user, p)
    return ("已回收" if closed else "已重开") + "伏笔《%s》" % name, ""


def list_foreshadows(user, book, status=None):
    """列伏笔卡，可按状态过滤（open/closed）。"""
    out = []
    for c in list_cards(user, book, "plot"):
        if c.get("kind") != "foreshadow":
            continue
        if status and c.get("foreshadow_status") != status:
            continue
        out.append(c)
    return out
