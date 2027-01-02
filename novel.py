# -*- coding: utf-8 -*-
"""小说创作（08-小说创作）：按书管理人物 / 世界观 / 剧情 / 大纲 / 章节。

设计边界（改这个模块前先读）：
- 文件即真相：所有数据都是 Markdown + frontmatter，落在 `08-小说创作/<书>/` 下，
  Obsidian 直接可见、可双链、可手改。不引入新数据库。
- 专用目录：`08-小说创作` 只由本模块写，`fileops.ALLOWED_TOP` 已排除它，
  自然语言「建目录/移动/改名」碰不到这里。
- RAG：人物/势力/地点/物品/剧情/大纲等「设定卡」正常进向量库（写章节时召回）；
  章节正文 `章节/` 不进（见 `rag.skip_file` 对 `08-小说创作` 的排除）。
- 路径安全：所有目标都相对 `user_dir(user)/08-小说创作`，书名/卡名/章节名一律
  走 `storage.slugify`，并 `resolve()` + `startswith(root)` 双保险，拒绝越界。
"""
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import storage
import tasks
from config import user_dir

# ---------------- 常量 ----------------

NOVEL_DIR = "08-小说创作"        # 与 config.CATEGORIES 对齐；改名前先改 config
DAILY_DIR = "每日打字"           # 08-小说创作/每日打字/YYYY-MM/YYYY-MM-DD.md，与书无关
DEFAULT_DAILY_GOAL = 3000        # 每日打字目标字数默认值（可调，存用户 state）

# 每本书内部的固定子目录（新建书时生成，Obsidian 可见）
BOOK_DIRS = ("设定", "人物", "势力", "地点", "物品",
             "剧情", "大纲", "章节")

# 卡类型 -> (子目录, frontmatter type 值)
KIND_DIR = {
    "character": ("人物", "character"),
    "faction": ("势力", "faction"),
    "place": ("地点", "place"),
    "item": ("物品", "item"),
    "plot": ("剧情", "plot"),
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
        if not (p / "书籍信息.md").is_file():
            continue
        fm, _ = _parse_fm(p / "书籍信息.md")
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
    story = d / "书籍信息.md"
    story.write_text(STORY_TMPL % {
        "title": name, "genre": genre.strip(), "summary": summary.strip(),
    }, encoding="utf-8")
    (d / "小说索引.md").write_text(INDEX_TMPL % {"title": name}, encoding="utf-8")
    return slug, ""


def current_book(user):
    st = storage.load_state(user)
    return st.get("novel_book") or ""


def switch_book(user, book):
    st = storage.load_state(user)
    st["novel_book"] = book
    storage.save_state(user, st)
    return book


# ---------------- 每日打字 ----------------
# 入口默认页：打开就是今天的打字文件，可直接打字、自动保存。
# 字数口径与每晚日志一致：正文字符数，不含 frontmatter 和空白。

def _today():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai")).date()
    except Exception:
        return date.today()


def count_words(text):
    """整份 Markdown 的字数：去掉 frontmatter，再去掉全部空白后数剩余字符。"""
    _, body = tasks.split_fm(text or "")
    return len(re.sub(r"\s+", "", body))


def _count_body(body):
    """编辑器正文（已不含 frontmatter）的字数，与 count_words 同口径。"""
    return len(re.sub(r"\s+", "", body or ""))


def _daily_goal(user):
    try:
        goal = int(storage.load_state(user).get("daily_goal") or 0)
    except Exception:
        goal = 0
    return goal if 100 <= goal <= 50000 else DEFAULT_DAILY_GOAL


def set_daily_goal(user, goal):
    try:
        goal = int(goal)
    except Exception:
        return None, "目标字数必须是数字"
    if not 100 <= goal <= 50000:
        return None, "目标字数要在 100–50000 之间"
    st = storage.load_state(user)
    st["daily_goal"] = goal
    storage.save_state(user, st)
    return goal, ""


def _parse_daily_date(date_str):
    if not (date_str or "").strip():
        return _today()
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except Exception:
        return None


def _daily_path(user, d):
    return novel_root(user) / DAILY_DIR / d.strftime("%Y-%m") / (d.isoformat() + ".md")


def _daily_fm(d):
    return ("title: %s 每日打字\ndate: %s\ntype: daily-typing\ntags: [每日打字]"
            % (d.isoformat(), d.isoformat()))


def _daily_words_on(user, d):
    p = _daily_path(user, d)
    if not p.is_file():
        return 0
    try:
        return count_words(p.read_text(encoding="utf-8"))
    except Exception:
        return 0


def daily_streak(user, today=None):
    """连续打字天数：按天往回数正文字数 > 0 的日子。
    今天还没写时从昨天起数（当天没结束不算断），写了就把今天算进去。"""
    today = today or _today()
    d = today if _daily_words_on(user, today) > 0 else today - timedelta(days=1)
    streak = 0
    while streak < 3650 and _daily_words_on(user, d) > 0:
        streak += 1
        d -= timedelta(days=1)
    return streak


def _daily_view(user, d, body):
    return {
        "date": d.isoformat(),
        "body": body,
        "words": _count_body(body),
        "goal": _daily_goal(user),
        "streak": daily_streak(user),
        "path": "%s/%s/%s/%s.md" % (NOVEL_DIR, DAILY_DIR,
                                     d.strftime("%Y-%m"), d.isoformat()),
    }


def get_daily(user, date_str=""):
    """取某天（默认今天）的打字正文；今天的文件不存在就建（空正文 + 文件头）。"""
    d = _parse_daily_date(date_str)
    if d is None:
        return None, "日期格式不对（YYYY-MM-DD）"
    if d > _today():
        return None, "不能提前打未来的字"
    p = _daily_path(user, d)
    if not p.is_file():
        if d != _today():
            return _daily_view(user, d, ""), ""
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\n%s\n---\n\n" % _daily_fm(d), encoding="utf-8")
        return _daily_view(user, d, ""), ""
    _, body = _parse_fm(p)
    return _daily_view(user, d, body.strip("\n")), ""


def save_daily(user, date_str, body):
    """保存某天正文，保留已有文件头（Obsidian 手改过也不丢）。"""
    d = _parse_daily_date(date_str)
    if d is None:
        return None, "日期格式不对（YYYY-MM-DD）"
    if d > _today():
        return None, "不能提前打未来的字"
    p = _daily_path(user, d)
    raw = ""
    if p.is_file():
        try:
            raw, _ = tasks.split_fm(p.read_text(encoding="utf-8"))
        except Exception:
            raw = ""
    if not raw:
        raw = _daily_fm(d)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = (body or "").rstrip()
    p.write_text("---\n%s\n---\n\n%s\n" % (raw, text) if text
                 else "---\n%s\n---\n\n" % raw, encoding="utf-8")
    return _daily_view(user, d, text), ""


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
    cdir = _book_subdir(user, book, "章节")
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
    cdir = _book_subdir(user, book, "章节")
    if not cdir:
        return None, "书不存在"
    try:
        volume = int(volume or 1)
    except Exception:
        volume = 1
    order = _next_order(user, book, volume)
    fn = "第%d卷第%03d章-%s.md" % (volume, order, _slug(title, 30))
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
    cdir = _book_subdir(user, book, "章节")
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

SETTINGS_FILES = ("世界观.md", "题材设定.md", "写作风格.md")


def _setting_text(user, book, name):
    """读 设定/ 下某个设定文件正文（不含 frontmatter），不存在返回空。"""
    sdir = _book_subdir(user, book, "设定")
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
    """返回这本书的设定快照（世界观/题材/风格 + 书籍信息.md 简介），供网页展示与 AI 上下文。"""
    d = _book_dir(user, book)
    out = {"title": book, "genre": "", "summary": "", "world": "", "genre_note": "", "style": ""}
    if d:
        fm, body = _parse_fm(d / "书籍信息.md")
        out.update({
            "title": fm.get("title") or book,
            "genre": fm.get("genre", ""),
            "summary": fm.get("summary", "") or body.strip()[:200],
        })
    out["world"] = _setting_text(user, book, "世界观.md")
    out["genre_note"] = _setting_text(user, book, "题材设定.md")
    out["style"] = _setting_text(user, book, "写作风格.md")
    return out


def save_setting(user, book, name, body):
    """写 设定/ 下某个设定文件（frontmatter 只保留 title/type）。"""
    if name not in SETTINGS_FILES:
        return None, "未知设定文件"
    sdir = _book_subdir(user, book, "设定")
    if not sdir:
        return None, "书不存在"
    sdir.mkdir(parents=True, exist_ok=True)
    title = {"世界观.md": "世界观", "题材设定.md": "题材设定",
             "写作风格.md": "写作风格"}[name]
    p = sdir / name
    p.write_text("---\ntitle: %s\ntype: setting\n---\n\n%s\n"
                 % (title, (body or "").strip()), encoding="utf-8")
    _reindex(user, p)
    return p.name, ""


# ---------------- AI 辅助（惰性接 LLM，失败不崩页面） ----------------

# ---------------- 可选模型（硅基流动） ----------------
# 2026-12-30 在服务器实测（同一句「深夜，旧书店」写作用例）：
#   V3.2  ~2s 短写 / ~6s 写 200 字，文笔最好；V4-Pro ~6s，带思考，最稳最强；
#   Qwen2.5-72B  ~1s 短写 / ~7s 长写，稳；V3  ~1.5s，老牌；
#   Qwen3.6-35B / GLM-5.3 / Qwen3.8-27B 思考太久（40~74s）没放进选项；V4-Flash / Kimi-K2.6 超时。
# id 是硅基流动的 model 名；label 给前端下拉显示。
NOVEL_MODELS = [
    ("deepseek-ai/DeepSeek-V4.1-Flash", "DeepSeek-V4.1-Flash · 最快（推荐）"),
    ("deepseek-ai/DeepSeek-V3.2", "DeepSeek-V3.2 · 文笔好"),
    ("deepseek-ai/DeepSeek-V4-Pro", "DeepSeek-V4-Pro · 最强（会思考，较慢）"),
    ("Qwen/Qwen2.5-72B-Instruct", "通义千问 2.5-72B · 快稳"),
    ("deepseek-ai/DeepSeek-V3", "DeepSeek-V3 · 老牌稳"),
]
DEFAULT_MODEL = NOVEL_MODELS[0][0]


def _pick_model(model):
    """白名单校验：不在列表里（或为空）就用默认，不信任前端传值。"""
    m = (model or "").strip()
    return m if any(m == row[0] for row in NOVEL_MODELS) else DEFAULT_MODEL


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


def gen_card(user, book, kind, hint, model=None):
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
    raw = _llm().chat_sf(prompt, max_tokens=600, model=_pick_model(model))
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

    # 情节点汇总（长期记忆核心）：AI 靠这一段记住前面所有章节发生了什么，
    # 比只喂前两章正文更能保证长线连贯（对齐 OpenWrite 的 novel-writer skill 机制）。
    sums = list_summaries(user, book)
    if sums:
        blocks.append(["已写情节点汇总", "\n".join(
            "- %s：%s" % (s["chapter"], s["text"]) for s in sums)])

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


def write_chapter(user, book, volume, order, instruction="", max_tokens=1500, model=None):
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
    raw = _llm().chat_sf(prompt, max_tokens=max_tokens, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "续写失败，稍后重试"
    new_body = (ch["body"] + "\n\n" + raw.strip()).strip()
    _, err = save_chapter(user, book, volume, order, new_body, status="drafting")
    if err:
        return None, err
    return new_body, ""


def check_consistency(user, book, model=None):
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
    raw = _llm().chat_sf(prompt, max_tokens=1200, model=_pick_model(model))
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

def polish(user, book, volume, order, max_tokens=1500, model=None):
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
    raw = _llm().chat_sf(prompt, max_tokens=max_tokens, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "润色失败，稍后重试"
    return _strip_fence(raw).strip(), ""


def _plot_path(user, book, name):
    cdir = _book_subdir(user, book, "剧情")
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


# ================= P0/P1：起名、情节摘要、抽卡、脑洞/简介 =================
# 统一走硅基流动（chat_sf），失败自动回落标准降级链。
# 这几个函数都定义在 novel.py 内部，可直接用上面的 _llm/_strip_fence/get_settings。

# ---- 起名工具（P0）----

NAME_KINDS = {
    "male": "男性名",
    "female": "女性名",
    "technique": "功法名称",
    "place": "地名",
    "sect": "门派名称",
    "weapon": "兵器名称",
    "artifact": "法宝名称",
    "physique": "体质名称",
}

_NAME_HINTS = {
    "male": "男子姓名，2-3 字，要有记忆点，符合题材气质",
    "female": "女子姓名，2-3 字，要清丽有辨识度，避免俗套",
    "technique": "功法/武技名称，3-6 字，要有力量感或意境",
    "place": "地名，2-5 字，要有画面感和世界感",
    "sect": "门派/势力名称，3-6 字，要有组织气派",
    "weapon": "兵器名称，2-5 字，要锋利有杀气",
    "artifact": "法宝/灵器名称，2-6 字，要神秘有来历感",
    "physique": "体质/血脉名称，3-6 字，要有稀有和力量感",
}


def _parse_name_list(raw):
    """从模型输出里抠名字列表：优先 JSON 数组，退化到按行/逗号切。"""
    import json
    t = _strip_fence(raw)
    m = re.search(r'\[[^\[\]]*\]', t, re.S)
    if m:
        try:
            arr = json.loads(m.group(0))
            if isinstance(arr, list):
                return [str(x) for x in arr if str(x).strip()]
        except Exception:
            pass
    parts = re.split(r'[\n,，、;；]+', t)
    out = []
    for p in parts:
        p = re.sub(r'^\s*[-*\d.、)）]+\s*', '', p).strip()
        p = p.strip('"\'`[]')
        if p and 1 <= len(p) <= 12 and not p.startswith('['):
            out.append(p)
    return out


def gen_names(user, book, kind, count=10, extra="", model=None):
    """起名：一次生成 count 个指定类型的名字。返回 (names:list, err)。"""
    if kind not in NAME_KINDS:
        return None, "未知名字类型"
    try:
        count = max(1, min(int(count or 10), 30))
    except Exception:
        count = 10
    extra = (extra or "").strip()

    # 带上本书题材/世界观，名字才贴合作品
    st = get_settings(user, book) if book else {}
    ctx = ""
    bits = []
    if st.get("genre"):
        bits.append("题材：%s" % st["genre"])
    if st.get("world"):
        bits.append("世界观：%s" % st["world"][:300])
    if bits:
        ctx = "作品背景：\n" + "\n".join(bits) + "\n\n"

    prompt = (
        "你是中文小说起名助手。请生成 %d 个「%s」。\n"
        "要求：%s。\n"
        "%s"
        "%s"
        "只输出 JSON 数组，不要解释、不要 Markdown 代码块，例如：[\"名字1\",\"名字2\"]\n"
        "注意：名字之间不要重复，不要加序号，不要加任何说明文字。"
        % (count, NAME_KINDS[kind], _NAME_HINTS[kind], ctx,
           ("额外要求：%s\n" % extra) if extra else "")
    )
    raw = _llm().chat_sf(prompt, max_tokens=800, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "生成失败，稍后重试"
    names = _parse_name_list(raw)
    if not names:
        return None, "生成结果解析失败"
    seen, out = set(), []
    for n in names:
        n = n.strip().strip('"\'、,，')
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out[:count], ""


# ---- 情节摘要层（P0，长期记忆的核心）----

SUMMARY_FILE = "_情节摘要.md"
SUMMARY_TMPL = """---
title: 情节摘要
type: summary
novel: %s
---

# 情节摘要（长期记忆）

> 每写完一章追加一条，写作时自动带上，让 AI 记住前面发生了什么。

"""


def _summary_path(user, book):
    d = _book_dir(user, book)
    return (d / SUMMARY_FILE) if d else None


def chapter_summary(user, book, volume, order, model=None):
    """用 AI 为本 chapter 生成一句话情节点摘要（不落盘）。返回 (text, err)。"""
    ch = get_chapter(user, book, volume, order)
    if not ch or not ch["body"].strip():
        return None, "章节没有正文"
    prompt = (
        "请用 1-2 句话概括下面这章的核心情节（谁做了什么、结果如何），"
        "只输出摘要本身，不要解释、不要加「本章」这类前缀。\n\n"
        "章节标题：%s\n正文：\n%s"
        % (ch["title"], ch["body"][:3000])
    )
    raw = _llm().chat_sf(prompt, max_tokens=300, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "摘要生成失败"
    return _strip_fence(raw).strip().replace("\n", " "), ""


def save_summary(user, book, volume, order, text):
    """把一条摘要写进 _情节摘要.md（同章重复写会覆盖）。"""
    p = _summary_path(user, book)
    if not p:
        return None, "书不存在"
    if not p.exists():
        p.write_text(SUMMARY_TMPL % (book or ""), encoding="utf-8")
    content = p.read_text(encoding="utf-8")
    tag = "第%d卷第%d章" % (volume, order)
    line = "- **%s**：%s" % (tag, (text or "").strip())
    # 已存在同章摘要 → 替换那一行
    pat = re.compile(r"^- \*\*%s\*\*：.*$" % re.escape(tag), re.M)
    if pat.search(content):
        content = pat.sub(line, content, count=1)
    else:
        content = content.rstrip() + "\n" + line + "\n"
    p.write_text(content, encoding="utf-8")
    _reindex(user, p)
    return p.name, ""


def list_summaries(user, book):
    """读回所有章节摘要（按写入顺序）。"""
    p = _summary_path(user, book)
    if not p or not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        m = re.match(r"^- \*\*(.+?)\*\*：(.*)$", line.strip())
        if m:
            out.append({"chapter": m.group(1), "text": m.group(2).strip()})
    return out


def gen_and_save_summary(user, book, volume, order, model=None):
    """一步到位：生成并保存本章摘要。"""
    text, err = chapter_summary(user, book, volume, order, model=model)
    if err:
        return None, err
    _, err2 = save_summary(user, book, volume, order, text)
    if err2:
        return None, err2
    return text, ""


# ---- 抽卡模式（P1）----

def draw_cards(user, book, prompt_text, count=3, max_tokens=1200, model=None):
    """抽卡：对同一个提示生成 count 个不同回复，供用户挑。

    靠 temperature 拉高多样性；逐个生成（不是并发），失败的不计入。
    返回 (cards:list[{text}], err)。
    """
    prompt_text = (prompt_text or "").strip()
    if not prompt_text:
        return None, "抽卡需要先输入要求"
    try:
        count = max(2, min(int(count or 3), 5))
    except Exception:
        count = 3

    st = get_settings(user, book) if book else {}
    ctx = ""
    bits = []
    if st.get("style"):
        bits.append("写作风格：%s" % st["style"])
    if st.get("world"):
        bits.append("世界观：%s" % st["world"][:400])
    if bits:
        ctx = "作品设定：\n" + "\n".join(bits) + "\n\n"

    cards = []
    client = _llm()
    for i in range(count):
        # temperature 逐次提高，拉开候选差异
        temp = 0.8 + i * 0.2
        try:
            out = client.chat_sf(ctx + prompt_text, max_tokens=max_tokens,
                                 model=_pick_model(model), temperature=temp)
        except Exception:
            out = None
        if out and not out.startswith("[模型调用失败]"):
            cards.append({"text": _strip_fence(out).strip(), "index": i + 1})
    if not cards:
        return None, "抽卡失败，稍后重试"
    return cards, ""


# ---- 脑洞生成器 / 简介生成器（P1）----

def gen_idea(user, book, gender="男频", genre="", trend="", model=None):
    """脑洞生成器：按男/女频 + 题材 + 市场趋势生成开书灵感。返回 (text, err)。"""
    prompt = (
        "你是网文选题策划。请为「%s」%s 生成 3 个有市场潜力的开书脑洞。\n"
        "%s"
        "每个脑洞包含：一句话核心创意、主角设定、核心冲突、差异化亮点。\n"
        "要求：有记忆点、能一句话说清、避开烂大街套路。只输出内容，不要解释。"
        % (gender or "男频", ("「%s」题材" % genre) if genre else "",
           ("当前市场趋势：%s\n" % trend) if trend else "")
    )
    raw = _llm().chat_sf(prompt, max_tokens=1200, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "生成失败，稍后重试"
    return _strip_fence(raw).strip(), ""


def gen_blurb(user, book, style_ref="", model=None):
    """简介生成器：根据本书资料生成简介，或仿写参考风格。返回 (text, err)。"""
    st = get_settings(user, book) if book else {}
    chars = list_cards(user, book, "character") if book else []
    plots = list_cards(user, book, "plot") if book else []
    sums = list_summaries(user, book) if book else []

    parts = []
    if st.get("title"):
        parts.append("书名：%s" % st["title"])
    if st.get("genre"):
        parts.append("题材：%s" % st["genre"])
    if st.get("summary"):
        parts.append("现有简介：%s" % st["summary"])
    if st.get("world"):
        parts.append("世界观：%s" % st["world"][:400])
    if chars:
        parts.append("主要人物：%s" % "、".join(c["title"] for c in chars[:8]))
    if plots:
        parts.append("剧情线：%s" % "、".join(p["title"] for p in plots[:8]))
    if sums:
        parts.append("已写情节：%s" % "；".join(s["text"] for s in sums[:5]))
    if not parts:
        return None, "还没有书籍资料，先去「设定」填一点再生成"

    prompt = (
        "你是网文简介写手。根据下面的作品资料，写一段吸引人的书籍简介（150-250 字）。\n"
        "要求：开头抓人、突出核心冲突和爽点、结尾留钩子，不要剧透结局。\n"
        "%s\n"
        "%s"
        "只输出简介正文，不要加标题、不要解释。"
        % ("\n".join(parts),
           ("参考风格（仿写）：%s\n" % style_ref) if style_ref else "")
    )
    raw = _llm().chat_sf(prompt, max_tokens=800, model=_pick_model(model))
    if not raw or raw.startswith("[模型调用失败]"):
        return None, "生成失败，稍后重试"
    return _strip_fence(raw).strip(), ""
