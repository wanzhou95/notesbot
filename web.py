import os
import re
import secrets
import shutil
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import (FastAPI, Request, HTTPException, UploadFile, File, Form,
                     BackgroundTasks)
from fastapi.responses import (HTMLResponse, JSONResponse, FileResponse, Response,
                               RedirectResponse)

import config
import feishu
import storage
import rag
import users as users_mod
from config import ENV, NOTES_ROOT, DATA_DIR
from graph import build_graph, llm
from llm import load_model_settings, save_model_settings


@asynccontextmanager
async def _lifespan(_app):
    """启动阶段：把上次没跑完的视频任务标为失败，并清掉残留工作目录。

    这是唯一安全的窗口——此时还没有任何任务在跑，不会误伤活跃任务。
    启动期同步 IO（sqlite + 删目录）只有几十毫秒，不值得为它引入线程池。
    """
    try:
        import video
        video.recover_jobs()
    except Exception as e:
        print("[startup] 视频任务恢复失败: %s: %s" % (type(e).__name__, str(e)[:200]),
              file=sys.stderr, flush=True)
    yield


app = FastAPI(title="NotesBot-Web", lifespan=_lifespan)
GRAPH = build_graph()

SESSIONS = {}  # token -> {"user": ..., "exp": ...}
SESSION_FILE = DATA_DIR / "sessions.json"


def _load_sessions():
    global SESSIONS
    if SESSION_FILE.exists():
        try:
            import json
            SESSIONS = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
            now = time.time()
            SESSIONS = {k: v for k, v in SESSIONS.items() if v.get("exp", 0) > now}
        except Exception:
            SESSIONS = {}


def _save_sessions():
    try:
        import json
        SESSION_FILE.write_text(json.dumps(SESSIONS), encoding="utf-8")
    except Exception:
        pass


_load_sessions()

# ---- 鉴权 ----
# 首次启动：确保至少有一个账号（无则按 .env 自动建管理员并打印初始密码到日志）
_BOOT_MSG = users_mod.ensure_bootstrapped()
if _BOOT_MSG:
    print(_BOOT_MSG)


def check_login(request: Request):
    token = request.cookies.get("nb_token", "")
    s = SESSIONS.get(token)
    if not s or s["exp"] < time.time():
        return None
    return s["user"]


def make_session(user):
    token = secrets.token_hex(24)
    SESSIONS[token] = {"user": user, "exp": time.time() + 7 * 86400}
    _save_sessions()
    return token


# ---- 页面（从静态文件读取，避免 Python 字符串转义问题）----

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _html(filename: str):
    p = STATIC_DIR / filename
    if not p.exists():
        return "<h1>页面缺失</h1>"
    r = HTMLResponse(p.read_text(encoding="utf-8"))
    r.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return r


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/api/feishu/event")
def feishu_event(request: Request, body: dict, bg: BackgroundTasks):
    """飞书事件回调。**故意不加登录**——飞书服务器不会带 cookie。

    安全性靠两层：Verification Token 比对 + open_id 白名单（见 feishu.parse_event）。
    这个函数必须秒回：飞书 3 秒超时会重推，所以真正的处理丢进 BackgroundTasks
    （传同步函数，Starlette 会放进线程池，不堵事件循环）。
    """
    reply, job = feishu.parse_event(body, base_url=str(request.base_url))
    if job:
        bg.add_task(feishu.run_job, GRAPH, *job)
    return reply


# ===== 飞书网页应用免登录（把网页挂进飞书，点开直接进）=====

SSO_STATE_COOKIE = "nb_sso_state"
SSO_TRIED_COOKIE = "nb_sso_tried"   # 防止「失败了又自动跳授权」的死循环


def _sso_redirect_uri(request: Request) -> str:
    """SSO 回调地址。**必须与飞书后台「安全设置 → 重定向 URL」逐字符一致**，
    包括协议、域名、路径和末尾有没有斜杠。不一致就是「请求非法」。
    """
    fixed = feishu.cfg("FEISHU_REDIRECT_URI")
    if fixed:
        return fixed.rstrip("/")
    return str(request.base_url).rstrip("/") + "/api/feishu/sso/callback"


def _sso_page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """免登失败时的说明页。不用 login.html，因为这里要把 open_id 显示给用户照着绑。"""
    html = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>
body{font-family:-apple-system,"PingFang SC",sans-serif;background:#f7f7fa;margin:0;
padding:32px 20px;color:#1f2937;line-height:1.7}
.card{max-width:520px;margin:0 auto;background:#fff;border-radius:14px;padding:24px;
box-shadow:0 2px 12px rgba(0,0,0,.06)}
h1{font-size:18px;margin:0 0 12px}p{margin:8px 0;font-size:14px}
code{background:#f3f4f6;padding:2px 6px;border-radius:5px;font-size:13px;
word-break:break-all;display:inline-block}
.mut{color:#6b7280;font-size:13px}a{color:#6d5ae6}
</style></head><body><div class="card"><h1>%s</h1>%s</div></body></html>"""
    return HTMLResponse(html % (title, title, body), status_code=status)


def _is_feishu_ua(request: Request) -> bool:
    ua = request.headers.get("user-agent", "")
    return ("Lark" in ua) or ("Feishu" in ua)


@app.get("/api/feishu/sso/start")
def feishu_sso_start(request: Request):
    """跳去飞书授权。state 存 cookie，回调时比对，防伪造回调。"""
    if not feishu.configured():
        return _sso_page("飞书免登未配置", "<p>服务器缺 <code>FEISHU_APP_ID</code> / "
                                          "<code>FEISHU_APP_SECRET</code>。</p>", 500)
    state = secrets.token_hex(8)
    redirect_uri = _sso_redirect_uri(request)
    in_app = _is_feishu_ua(request)
    feishu.log("SSO 发起: in_app=%s redirect=%s" % (in_app, redirect_uri))
    url = feishu.authorize_url(redirect_uri, state, in_app=in_app)
    r = RedirectResponse(url)
    r.set_cookie(SSO_STATE_COOKIE, state, httponly=True, samesite="lax", max_age=600)
    return r


@app.get("/api/feishu/sso/callback")
def feishu_sso_callback(request: Request, code: str = "", state: str = ""):
    """飞书授权回来。code 换 open_id → 查绑定表 → 签发本站会话。

    失败一律**返回说明页**而不是再跳授权：否则「未绑定」的用户会被无限重定向。
    同时种一个短命 cookie，让首页不再自动跳转。
    """
    def fail(msg: str, status: int = 200):
        feishu.log("SSO 失败(%d): %s" % (status, msg.replace("\n", " ")[:200]))
        r = _sso_page("飞书免登失败", msg, status)
        r.set_cookie(SSO_TRIED_COOKIE, "1", httponly=True, samesite="lax", max_age=3600)
        r.delete_cookie(SSO_STATE_COOKIE)
        return r

    if not code:
        return fail("<p>回调里没有 <code>code</code>。可能是授权被取消，"
                    "或飞书后台「重定向 URL」填的地址与实际访问的不一致。</p>", 400)

    expect = request.cookies.get(SSO_STATE_COOKIE, "")
    if expect and state and not secrets.compare_digest(expect, state):
        return fail("<p><code>state</code> 校验不通过（可能是跨站伪造的授权回调），"
                    "已拒绝。</p>", 400)

    ok, data = feishu.exchange_code(code)
    if not ok:
        return fail("<p>换 open_id 失败：<code>%s</code></p>"
                    "<p class='mut'>code 有效期 5 分钟且只能用一次，重试请重新点一次应用。</p>"
                    % str(data.get("err"))[:300])

    open_id = str(data.get("open_id") or "")
    user = feishu.identity_of(open_id)
    if not user or user not in config.USERS:
        return fail(
            "<p>这个飞书账号还没绑定到本库账号。</p>"
            "<p>你的 open_id：</p><p><code>%s</code></p>"
            "<p class='mut'>把它发给管理员，用 "
            "<code>manage.py feishu-bind &lt;open_id&gt; &lt;账号&gt;</code> 绑好后重开应用即可。</p>"
            % open_id)

    token = make_session(user)
    feishu.log("SSO 成功: open_id=%s... -> %s" % (open_id[:12], user))
    r = RedirectResponse("/")
    r.set_cookie("nb_token", token, httponly=True, samesite="lax", max_age=7 * 86400)
    r.delete_cookie(SSO_STATE_COOKIE)
    r.delete_cookie(SSO_TRIED_COOKIE)
    return r


# ---- 公安联网备案图标 ----
# 官方要求「图标在前、备案号在右」。图标文件从公安备案平台下载后放进 static/，
# 支持 png / gif / jpg 任一格式；这里每个请求实时判断文件是否存在，替换图标不用重启。
BEIAN_ICONS = (("beian.png", "image/png"),
               ("beian.gif", "image/gif"),
               ("beian.jpg", "image/jpeg"))


@app.get("/beian-ico")
def beian_icon():
    for fn, media in BEIAN_ICONS:
        p = STATIC_DIR / fn
        if p.is_file():
            return FileResponse(str(p), media_type=media,
                                headers={"Cache-Control": "public, max-age=3600"})
    return Response(status_code=404)


@app.get("/")
def root(request: Request):
    if not check_login(request):
        # 在飞书客户端里打开时自动走免登，用户点开就直接进主页。
        # 加 nb_sso_tried 判断是为了防死循环：免登失败（未绑定等）后不再自动跳，
        # 否则会「首页 → 授权 → 回调失败 → 首页 → 授权 …」无限转。
        if (feishu.configured() and _is_feishu_ua(request)
                and not request.cookies.get(SSO_TRIED_COOKIE)):
            return RedirectResponse("/api/feishu/sso/start")
        return _html("login.html")
    return _html("index.html")


@app.post("/api/login")
def login(body: dict):
    config.reload_users()  # 动态感知 adduser 新增的账号（无需重启）
    user = body.get("user", "")
    pw = body.get("pass", "")
    # 必须走 config.USERS：reload_users() 会重新绑定模块属性，
    # 之前 from config import USERS 拿的是旧字典，新账号要重启才能登录。
    if user not in config.USERS:
        return JSONResponse({"ok": False, "err": "用户名或密码错误"})
    if users_mod.verify(user, pw):
        token = make_session(user)
        r = JSONResponse({"ok": True, "user": user})
        r.set_cookie("nb_token", token, httponly=True, samesite="lax", max_age=7 * 86400)
        return r
    return JSONResponse({"ok": False, "err": "用户名或密码错误"})


@app.get("/api/me")
def me(request: Request):
    u = check_login(request)
    if not u:
        return JSONResponse({"user": None})
    return {"user": u}


def require(request: Request):
    u = check_login(request)
    if not u:
        raise HTTPException(401, "未登录")
    return u


@app.post("/api/msg")
def msg(request: Request, body: dict):
    u = require(request)
    text = body.get("text", "").strip()
    if not text:
        return {"reply": ""}
    state = {"user": u, "channel": "web", "text": text,
             "intent": "", "cmd": "", "arg": "", "project": "", "reply": ""}
    out = GRAPH.invoke(state)
    return {"reply": out.get("reply", "")}


@app.get("/api/search")
def search(request: Request, q: str = ""):
    u = require(request)
    if not q.strip():
        return {"hits": []}
    # 关键词 + 语义两条路都走，合并去重：
    # 关键词命中的放前面（字面命中 > 语义命中，比如「ai学习」能命中「AI学习路径」的视频速览标题），
    # 语义结果兜底补足数量。视频字幕目录不进向量库，但关键词仍能扫到它的标题。
    kw = storage.search(u, q, limit=10)
    sem = rag.search(u, q, limit=10)
    seen, items = set(), []
    for h in kw:
        if h["path"] not in seen:
            items.append(h)
            seen.add(h["path"])
    for h in sem:
        if h["path"] not in seen:
            items.append({"path": h["path"], "snippet": h["text"][:200]})
            seen.add(h["path"])
    return {"hits": items[:10]}


@app.post("/api/reindex")
def reindex(request: Request):
    u = require(request)
    n = rag.reindex_user(u)
    return {"ok": True, "chunks": n}


MEDIA_TYPES = {"docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               "pdf": "application/pdf"}


@app.get("/api/export")
def export_api(request: Request, slug: str = "", fmt: str = "docx"):
    u = require(request)
    if fmt not in MEDIA_TYPES:
        raise HTTPException(400, "格式只支持 docx / pdf")
    import tasks
    t = tasks.read_task(u, slug)
    if not t:
        raise HTTPException(404, "任务不存在")
    if not t.get("version"):
        raise HTTPException(400, "该任务还没有行动攻略")
    import export as export_mod
    try:
        out = export_mod.export(u, slug, fmt)
    except FileNotFoundError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, "导出失败：%s" % e)
    from urllib.parse import quote
    filename = quote("%s-行动攻略.%s" % (t["name"], fmt))
    return FileResponse(str(out), media_type=MEDIA_TYPES[fmt],
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''%s" % filename})


@app.get("/api/recent")
def recent(request: Request):
    u = require(request)
    root = storage.user_dir(u)
    files = []
    for p in sorted(root.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        if ".git" in p.parts or "_index" in p.parts or ".stversions" in p.parts or ".obsidian" in p.parts or ".trash" in p.parts:
            continue
        # 首页「最近」不该被每天更新的日志刷屏（日志有自己的 /jilu 页）
        if "07-Daily-日志" in p.parts:
            continue
        if p.name in ("_project.md", "欢迎.md"):
            continue
        import datetime
        m = datetime.datetime.fromtimestamp(p.stat().st_mtime)
        body = ""
        try:
            body = " ".join(storage.strip_frontmatter(p.read_text(encoding="utf-8")).split())
        except Exception:
            pass
        files.append({"name": p.name, "mtime": m.strftime("%m-%d %H:%M"),
                      "rel": str(p.relative_to(root)).replace("\\", "/"),
                      "snippet": body[:90]})
        if len(files) >= 20:
            break
    return {"files": files}


@app.get("/api/note")
def note(request: Request, path: str = ""):
    """读取单篇笔记全文（仅限当前用户库内的 .md）。"""
    u = require(request)
    root = storage.user_dir(u).resolve()
    if not path.strip():
        raise HTTPException(400, "缺少 path")
    p = (root / path).resolve()
    if not str(p).startswith(str(root)) or p.suffix.lower() != ".md" or not p.is_file():
        raise HTTPException(404, "笔记不存在")
    text = p.read_text(encoding="utf-8")
    import datetime
    m = datetime.datetime.fromtimestamp(p.stat().st_mtime)
    body = storage.strip_frontmatter(text)
    body = storage.strip_md_fence(body)
    return {"path": path, "name": p.name, "content": body,
            "mtime": m.strftime("%Y-%m-%d %H:%M")}


# ---- 使用说明（首页折叠区）------------------------------------------------
# 只读固定白名单文件名，绝不接受前端传路径，避免目录穿越。
# 找不到时按「自己的库 → 公共手册 → 服务代码自带」回退，保证每个账号都能打开。
# (文件名, 网页显示名)，顺序即默认优先级；速查版在前
HELP_DOCS = (("使用手册.md", "速查"), ("使用手册详细.md", "详细"), ("使用说明.md", "系统说明"))
HELP_FALLBACK_USER = "wanzhou"   # 公共手册所在账号（家里其他人也能看到）

# 网页上要展示的是 Obsidian 里持续维护的手册，改文件即生效，不用重新部署。


def _help_candidates(user):
    """三级候选根目录：自己的库 → 公共手册 → 服务代码自带。"""
    roots = []
    try:
        roots.append((config.user_dir(user), "自己的库"))
    except Exception:
        pass
    try:
        meta = (config.USERS or {}).get(HELP_FALLBACK_USER)
        if meta:
            roots.append((config.NOTES_ROOT / meta.get("dir", HELP_FALLBACK_USER), "公共手册"))
    except Exception:
        pass
    roots.append((STATIC_DIR.parent, "系统自带"))
    return roots


def _help_files(user):
    """列出当前账号能读到的说明文件（跨级去重，按 HELP_DOCS 顺序）。

    只要用户库/公共手册里有文档，就不再把服务代码自带的「系统说明」兜底进来，
    避免无谓地多一个 tab；两个来源都没有时才退回系统说明。
    """
    primary, fallback = [], []
    seen = set()
    for root, label in _help_candidates(user):
        bucket = fallback if label == "系统自带" else primary
        for fn, disp in HELP_DOCS:
            p = root / fn
            try:
                key = str(p.resolve())
            except Exception:
                continue
            if key in seen:
                continue
            seen.add(key)
            if p.is_file():
                bucket.append({"file": fn, "label": disp, "path": p, "source": label})
    return primary or fallback


def _pick_help(files, doc=None):
    """按 doc（文件名或显示名）选一份；为空选默认第一份；找不到返回 None。"""
    if not files:
        return None
    if doc:
        for f in files:
            if f["file"] == doc or f["label"] == doc:
                return f
        return None
    return files[0]


def _help_meta(text):
    """只取 frontmatter 里用于展示的三个字段，其余（tags 等）忽略。"""
    out = {}
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        return out
    for ln in m.group(1).splitlines():
        if ":" not in ln or ln.startswith((" ", "\t", "-")):
            continue
        k, v = ln.split(":", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _help_slug(value, separator):
    """标题锚点保留中文，让 Obsidian 的 [[#标题]] 能对应到页内 id。"""
    s = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", (value or "").strip().lower())
    s = re.sub(r"[\s%s]+" % separator, separator, s).strip(separator)
    return s or "sec"


def _help_sanitize(html):
    """手册虽是自己写的，但经网页渲染仍按不可信输入处理：去脚本、事件属性、js 协议。"""
    html = re.sub(r"(?is)<(script|style|iframe|object|embed|link|meta)\b[^>]*>.*?</\1\s*>", "", html)
    html = re.sub(r"(?i)<(script|style|iframe|object|embed|link|meta)\b[^>]*/?>", "", html)
    html = re.sub(r'(?i)\son[a-z0-9_-]+\s*=\s*(?:"[^"]*"|[^\s>]+)', "", html)
    html = re.sub(r"(?i)javascript\s*:", "", html)
    return html


def _render_help(text):
    """Markdown → (清洗后的 HTML, 扁平章节列表)。"""
    body = storage.strip_frontmatter(text)

    # Obsidian 双链：[[#章节]] 转成页内锚点，[[文件|别名]] 退化成纯文字，避免坏链接
    def _wiki(m):
        raw = m.group(1).strip()
        if raw.startswith("#"):
            t = raw.lstrip("#").strip()
            return "[%s](#%s)" % (t, _help_slug(t, "-"))
        return raw.split("|")[-1].split("/")[-1].strip()
    body = re.sub(r"\[\[([^\]]+)\]\]", _wiki, body)

    try:
        import markdown
    except ImportError:
        # 部署环境万一缺库：降级成纯文本，别让整个首页报错
        import html as _html
        return "<pre>" + _html.escape(body) + "</pre>", []

    md = markdown.Markdown(
        extensions=["tables", "fenced_code", "sane_lists", "toc"],
        extension_configs={"toc": {"slugify": _help_slug}})
    html = _help_sanitize(md.convert(body))

    heads = []
    def _flat(tokens):
        for t in tokens or []:
            heads.append({"level": t.get("level", 2), "id": t.get("id", ""),
                          "text": t.get("name", "")})
            _flat(t.get("children", []))
    _flat(getattr(md, "toc_tokens", []))
    return html, heads


@app.get("/api/help")
def help_doc(request: Request, doc: str = ""):
    """首页「使用说明」折叠区数据源：读 Markdown 手册渲染成 HTML，支持多份文档切换。"""
    u = require(request)
    files = _help_files(u)
    f = _pick_help(files, doc)
    if not f:
        return {"error": "没找到使用说明文件", "html": "", "headings": [], "docs": []}
    p, label = f["path"], f["source"]
    try:
        text = p.read_text(encoding="utf-8")
    except Exception as e:
        return {"error": "说明文件读取失败：%s" % e, "html": "", "headings": [],
                "docs": [{"file": x["file"], "label": x["label"]} for x in files]}
    meta = _help_meta(text)
    html, heads = _render_help(text)
    import datetime
    mt = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return {
        "title": meta.get("title") or "使用说明",
        "version": meta.get("version", ""),
        "updated": meta.get("updated", ""),
        "source": "%s · %s" % (label, p.name),
        "mtime": mt,
        "html": html,
        "headings": heads,
        "docs": [{"file": x["file"], "label": x["label"]} for x in files],
        "current": f["file"],
    }


# ---- 附件上传与整理 ----

@app.post("/api/upload")
def upload_api(request: Request, body: dict):
    """上传图片/文件：base64 存到用户库 _assets，返回相对路径与类型。"""
    u = require(request)
    name = (body.get("name") or "file").strip()
    data_b64 = body.get("data") or ""
    if not data_b64:
        raise HTTPException(400, "缺少文件内容")
    import upload as upload_mod
    try:
        raw = upload_mod.decode_upload(data_b64)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not raw:
        raise HTTPException(400, "文件为空")
    kind = "image" if upload_mod.is_image(name) else "file"
    rel = storage.save_asset(u, name, raw)
    return {"ok": True, "name": name, "path": rel, "kind": kind}


@app.post("/api/process")
def process_api(request: Request, body: dict):
    """对已上传附件执行动作：
    - 文件 + action=organize：提取文本 → AI 归类 → 存笔记
    - 图片 + action=ocr：识别图片文字 → 归类 → 存笔记
    """
    u = require(request)
    rel = (body.get("path") or "").strip()
    action = (body.get("action") or "").strip()
    p = storage.asset_path(u, rel)
    if not p:
        raise HTTPException(404, "附件不存在")
    import upload as upload_mod
    try:
        data = p.read_bytes()
        if upload_mod.is_image(p.name):
            if action == "ocr":
                text = upload_mod.ocr_image(u, data)
                text = (text or "").strip()
                if not text or text in ("（无文字）", "(无文字)"):
                    return {"ok": True, "action": "ocr", "note": None, "text": "", "msg": "图片里没识别到文字"}
                cat, nrel = upload_mod.categorize_and_write(u, text, source="ocr")
                return {"ok": True, "action": "ocr", "category": cat, "note": nrel, "text": text[:800]}
            # 默认：图片已在上传时保存
            return {"ok": True, "action": "save", "msg": "图片已存入图库：%s" % rel}
        # 文件
        if action == "organize":
            # HTML：不抽文字、不建笔记，原始字节在上传时已存进 _assets，这里只回执
            if upload_mod.is_raw(p.name):
                return {"ok": True, "action": "save", "path": rel,
                        "msg": "HTML 已原样保存（未做文字提取）"}
            cat, nrel, dup = upload_mod.organize(u, p.name, data)
            return {"ok": True, "action": "organize", "category": cat,
                    "note": nrel, "dedup": dup}
        text = upload_mod.extract_text(p.name, data)
        return {"ok": True, "action": "extract", "text": text[:2000]}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, "处理失败：%s" % e)


@app.get("/api/asset/{rel:path}")
def asset_view(request: Request, rel: str, download: int = 0):
    """打开上传的原始附件（html/pdf/图片等）。

    只允许访问 `_assets/` 目录；html/pdf/图片内联返回，手机浏览器点链接即可直接渲染
    （html 里的 JS 交互、localStorage 进度都能正常用）。`?download=1` 强制按附件下载，
    用于把原文件存到本地后转发。其余类型默认按附件下载。
    """
    u = require(request)
    rel = rel.lstrip("/")
    if not rel.startswith("_assets/"):
        raise HTTPException(403, "仅支持访问附件目录")
    p = storage.asset_path(u, rel)
    if not p:
        raise HTTPException(404, "附件不存在")
    import mimetypes
    from urllib.parse import quote
    ct, _ = mimetypes.guess_type(str(p))
    ct = ct or "application/octet-stream"
    inline = p.suffix.lower() in (".html", ".htm", ".png", ".jpg", ".jpeg",
                                  ".gif", ".webp", ".svg", ".pdf")
    if download:
        inline = False
    disp = "inline" if inline else "attachment"
    return FileResponse(str(p), media_type=ct, headers={
        "Content-Disposition": "%s; filename*=UTF-8''%s" % (disp, quote(p.name)),
        "X-Content-Type-Options": "nosniff",
    })


@app.get("/api/projects")
def projects(request: Request):
    u = require(request)
    st = storage.load_state(u)
    return {"list": storage.list_projects(u), "active": st.get("active")}


# ---- 任务体系（文件为唯一真相，Obsidian 勾完这里就能看到）----

def _task_node(t, kids):
    import tasks
    d = {
        "slug": t["slug"], "name": t["name"], "status": t["status"],
        "done": t["done"], "total": t["total"],
        "parent": t["parent"], "related": t["related"],
        "version": t["version"], "updated": t["updated"],
        "path": t["path"], "steps": t["steps"], "mtime": t["mtime"],
    }
    d["children"] = [_task_node(c, kids)
                     for c in sorted(kids.get(t["name"], []), key=lambda x: x["mtime"], reverse=True)]
    return d


@app.get("/api/tasks")
def api_tasks(request: Request):
    u = require(request)
    import tasks
    st = storage.load_state(u)
    ts = tasks.list_tasks(u)
    by_name = {t["name"]: t for t in ts}
    kids, roots = {}, []
    for t in ts:
        p = t.get("parent")
        if p and p in by_name and p != t["name"]:
            kids.setdefault(p, []).append(t)
        else:
            roots.append(t)
    groups = {}
    for key in ("todo", "doing", "done"):
        groups[key] = [_task_node(t, kids) for t in
                       sorted([x for x in roots if x["status"] == key],
                              key=lambda x: x["mtime"], reverse=True)]
    return {"groups": groups, "stats": tasks.stats(u, ts), "active": st.get("active"),
            "orphans": tasks.list_orphan_notes(u)}


@app.post("/api/task/adopt")
def api_task_adopt(request: Request, body: dict):
    """把 01-Projects-任务 根目录的散笔记转成一个正式任务。"""
    u = require(request)
    import tasks
    filename = (body.get("path") or "").strip()
    name = (body.get("name") or "").strip() or None
    if not filename:
        raise HTTPException(400, "缺少 path")
    slug, err = tasks.adopt_note(u, filename, name)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "slug": slug}


@app.post("/api/task/new")
def api_task_new(request: Request, body: dict):
    u = require(request)
    import tasks
    name = (body.get("name") or "").strip()
    status = body.get("status") or "todo"
    if status not in ("todo", "doing"):
        status = "todo"
    parent = (body.get("parent") or "").strip() or None
    slug, new = tasks.create_task(u, name, status=status, parent=parent)
    if not slug:
        return JSONResponse({"ok": False, "err": "任务名不能为空"})
    if status == "doing":
        st = storage.load_state(u)
        st["active"] = slug
        storage.save_state(u, st)
    return {"ok": True, "slug": slug, "new": new}


@app.post("/api/task/step")
def api_task_step(request: Request, body: dict):
    u = require(request)
    import tasks
    slug = (body.get("slug") or "").strip()
    try:
        n = int(body.get("n") or 0)
    except Exception:
        n = 0
    if not slug or n <= 0:
        raise HTTPException(400, "参数不全")
    ok = tasks.set_step_done(u, slug, n, bool(body.get("done", True)))
    return {"ok": ok}


@app.post("/api/task/status")
def api_task_status(request: Request, body: dict):
    u = require(request)
    import tasks
    slug = (body.get("slug") or "").strip()
    status = (body.get("status") or "").strip()
    if status not in ("todo", "doing", "done"):
        raise HTTPException(400, "状态不合法")
    ok = tasks.set_status(u, slug, status)
    if ok:
        st = storage.load_state(u)
        if status == "done" and st.get("active") == slug:
            st["active"] = None
            storage.save_state(u, st)
        elif status == "doing":
            st["active"] = slug
            storage.save_state(u, st)
    return {"ok": ok}


@app.get("/api/task/search")
def api_task_search(request: Request, q: str = ""):
    """模糊搜任务，给「切换项目」输入框做候选下拉。

    支持不完整名字、别名（slug 里的日期前缀去掉后也能搜）；空查询返回全部任务，
    方便直接点选。进行中的排前面（最可能是想切回去的那个）。
    """
    u = require(request)
    import tasks
    ql = (q or "").strip().lower()
    out = []
    for t in tasks.list_tasks(u):
        hay = (t["name"] + " " + t["slug"].split("/")[-1]).lower()
        if ql and ql not in hay:
            continue
        out.append({
            "slug": t["slug"], "name": t["name"], "status": t["status"],
            "done": t["done"], "total": t["total"],
            "parent": t.get("parent") or "",
        })
    rank = {"doing": 0, "todo": 1, "done": 2}
    # 名字完全对上（忽略大小写）的候选永远排第一：搜「提示词」时不该让「ai提示词」占首位，
    # 前端回车会取第一条，排错就是记错项目
    out.sort(key=lambda x: (0 if x["name"].lower() == ql else 1,
                            rank.get(x["status"], 3), x["name"]))
    return {"list": out[:20], "q": q}


@app.post("/api/task/switch")
def api_task_switch(request: Request, body: dict):
    """把某个任务设为「当前任务」（网页任务页的「切到」按钮）。"""
    u = require(request)
    import tasks
    slug = (body.get("slug") or "").strip()
    t = tasks.read_task(u, slug) if slug else None
    if not t:
        raise HTTPException(404, "任务不存在")
    st = storage.load_state(u)
    st["active"] = slug
    storage.save_state(u, st)
    return {"ok": True, "name": t.get("name", slug)}


@app.post("/api/task/link")
def api_task_link(request: Request, body: dict):
    """设置上级 / 添加相关任务。"""
    u = require(request)
    import tasks
    slug = (body.get("slug") or "").strip()
    parent = (body.get("parent") or "").strip()
    related = [x for x in (body.get("related") or []) if x]
    if not slug:
        raise HTTPException(400, "缺少 slug")
    if parent:
        tasks.set_parent(u, slug, parent)
    if related:
        tasks.add_related(u, slug, related)
    return {"ok": True}


@app.post("/api/digest")
def api_digest(request: Request, body: dict):
    """手动触发一轮归纳（定时任务同一套逻辑）。"""
    u = require(request)
    import digest
    try:
        return digest.run(u, dry_run=bool(body.get("dry_run")))
    except Exception as e:
        return JSONResponse({"ok": False, "err": str(e)})


@app.get("/api/review/pending")
def api_review_pending(request: Request):
    """待审草稿列表（网页「技能」页顶部区块）。"""
    u = require(request)
    import review
    items = review.pending(u)
    return {"list": [{
        "name": c["name"], "rel": c["rel"], "title": c["title"],
        "kind": c["kind"], "when": c["when"], "steps": c["steps"],
        "aliases": c["aliases"], "folder": c["folder"],
    } for c in items], "count": len(items)}


@app.get("/api/review/feedback")
def api_review_feedback(request: Request):
    """反馈台账（只读展示，改请去 Obsidian 直接编辑表格）。"""
    u = require(request)
    import review
    return {"list": review.load_feedback(u)}


@app.post("/api/review/act")
def api_review_act(request: Request, body: dict):
    """执行审核动作：approve / reject / revise / redo。"""
    u = require(request)
    import review
    name = (body.get("name") or "").strip()
    action = (body.get("action") or "").strip()
    if action not in ("approve", "reject", "revise", "redo"):
        raise HTTPException(400, "未知动作")
    if not name:
        raise HTTPException(400, "缺少草稿名")
    res = review.act(u, name, action, opinion=(body.get("opinion") or "").strip(),
                     scope_hint=(body.get("scope") or "").strip())
    return res


@app.get("/api/skills")
def api_skills(request: Request):
    """技能卡列表：给网页「技能」页渲染，也保留旧的 list 字段兼容。"""
    u = require(request)
    import skills
    cards = skills.list_cards(u)
    return {
        "list": ["%s/%s" % (c["rel"].split("/")[0], c["stem"]) for c in cards],
        "cards": [{
            "rel": c["rel"], "title": c["title"], "kind": c["kind"],
            "aliases": c["aliases"], "when": c["when"],
            "steps": len(c["steps"]), "checks": len(c["checks"]),
        } for c in cards],
    }


@app.post("/api/skill/use")
def api_skill_use(request: Request, body: dict):
    """网页「用它」：把技能卡步骤导成任务骨架。"""
    u = require(request)
    import skills
    import tasks
    res = skills.use_card(u, (body.get("title") or "").strip())
    if not res.get("ok"):
        return JSONResponse({"ok": False, "err": res.get("err", "没找到技能卡")})
    card = res["card"]
    if not res.get("slug"):
        return {"ok": True, "slug": None, "title": card["title"],
                "reply": "《%s》是知识页，没有可执行步骤。" % card["title"]}
    t = tasks.read_task(u, res["slug"]) or {}
    return {"ok": True, "slug": res["slug"], "title": card["title"],
            "added": res["added"], "steps": [s["text"] for s in t.get("steps", [])]}


@app.get("/api/ctx")
def ctx(request: Request):
    u = require(request)
    st = storage.load_state(u)
    active = st.get("active")
    name = parent = None
    if active:
        import tasks
        t = tasks.read_task(u, active)
        name = t["name"] if t else active
        if t and t.get("parent"):
            parent = t["parent"]
        elif active and "/" in active:      # frontmatter 没写 parent，就从 slug 的父段取名
            p = tasks.read_task(u, active.rsplit("/", 1)[0])
            parent = p["name"] if p else active.rsplit("/", 1)[0]
    # label：带上级路径的完整显示名。库里有多个同名/近名项目时，光看名字分不清记到哪。
    label = ("%s / %s" % (parent, name)) if (parent and name) else name
    return {"active": name, "slug": active, "parent": parent, "label": label}


@app.get("/api/videos")
def api_videos(request: Request):
    """已生成的视频速览（这些笔记不进向量检索）。"""
    u = require(request)
    import video
    return {"list": video.list_notes(u), "dir": video.VIDEO_DIR,
            "series": video.list_series(u),      # 已有系列目录，前端下拉用
            "max_minutes": video.MAX_MINUTES}


@app.post("/api/video/url")
def api_video_url(request: Request, body: dict):
    u = require(request)
    import video
    url = (body.get("url") or "").strip()
    series = (body.get("series") or "").strip()
    if not video.is_url(url):
        raise HTTPException(400, "请粘贴完整的视频链接（http/https 开头）")
    if not video.ffmpeg_exe():
        raise HTTPException(500, "服务器缺少 ffmpeg，无法转写")
    old = video.find_by_source(u, url)
    if old:
        return {"ok": True, "done": True, "note": old["rel"], "title": old["title"],
                "msg": "这个链接已经总结过了"}
    jid = video.start_job(u, url=url, series=series, title_hint=url)
    return {"ok": True, "id": jid}


@app.get("/api/video/jobs")
def api_video_jobs(request: Request):
    """当前用户的任务队列（含排队位置），前端「处理中」区块用。"""
    u = require(request)
    import video
    return {"jobs": video.list_jobs(u), "concurrency": video.MAX_CONCURRENT}


VIDEO_MAX_BYTES = 2 * 1024 * 1024 * 1024      # 2GB


@app.post("/api/video/upload")
def api_video_upload(request: Request, file: UploadFile = File(...), series: str = Form("")):
    """本地视频/音频上传：流式落盘（不走 base64，大文件才扛得住）。"""
    u = require(request)
    import video
    name = os.path.basename(file.filename or "video.mp4")
    if not video.is_media(name):
        raise HTTPException(400, "只支持视频/音频文件（mp4/mkv/mov/flv/webm/mp3/m4a/wav…）")
    jid = video.create_job(u, name, series=(series or "").strip())
    work = video.job_workdir(jid)
    work.mkdir(parents=True, exist_ok=True)
    dst = work / ("src." + video.media_ext(name))
    total = 0
    try:
        with open(dst, "wb") as out:
            while True:
                chunk = file.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > VIDEO_MAX_BYTES:
                    raise HTTPException(413, "文件超过 2GB，先压缩一下再传")
                out.write(chunk)
        if total < 1024:
            raise HTTPException(400, "文件是空的")
    except HTTPException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    video.launch(jid, file_path=dst)
    return {"ok": True, "id": jid, "size": total}


@app.get("/api/video/status")
def api_video_status(request: Request, id: str = ""):
    require(request)
    import video
    j = video.get_job(id)
    if not j:
        raise HTTPException(404, "任务不存在或已过期（服务重启过？）")
    return j


@app.get("/api/video-cookies")
def get_video_cookies(request: Request):
    """Cookie 配置状态（不返回明文）。"""
    require(request)
    import video
    return {
        "bili_set": video.BILI_COOKIE_FILE.exists(),
        "ytdlp_set": video.COOKIE_FILE.exists(),
        "douyin_ready": (video.DOUYIN_YDLP_DIR / "yt_dlp").is_dir(),
    }


@app.post("/api/video-cookies")
def set_video_cookies(request: Request, body: dict):
    """保存 B 站 / 通用平台 Cookie，落盘即生效（仅管理员）。"""
    u = require(request)
    if config.load_users().get(u, {}).get("role") != "admin":
        return JSONResponse({"ok": False, "err": "只有管理员可以修改"})
    import video
    bili = (body.get("bili") or "").strip()
    ytdlp = (body.get("ytdlp") or "").strip()
    if bili:
        video.BILI_COOKIE_FILE.write_text(bili.replace("\n", "").strip(), encoding="utf-8")
    elif video.BILI_COOKIE_FILE.exists():
        video.BILI_COOKIE_FILE.unlink()
    if ytdlp:
        video.COOKIE_FILE.write_text(ytdlp.strip() + "\n", encoding="utf-8")
    elif video.COOKIE_FILE.exists():
        video.COOKIE_FILE.unlink()
    return {"ok": True}


@app.get("/api/persona/list")
def api_persona_list(request: Request):
    """可选人格（= 视频系列目录）及索引状态，给问AI 页的选择器用。"""
    u = require(request)
    try:
        import persona as persona_mod
        return {"items": persona_mod.list_series(u)}
    except Exception as e:
        return {"items": [], "error": str(e)[:120]}


@app.post("/api/ask")
def ask(request: Request, body: dict):
    u = require(request)
    q = (body.get("question") or "").strip()
    if not q:
        return {"reply": ""}
    history = body.get("history") or []

    # 人格模式：先走独立人格库（模拟某个作者回答）。语料没覆盖时不硬编，
    # 落到下面的通用链路，并在回答前明确告知「这个人没讲过」。
    persona_name = (body.get("persona") or "").strip()
    fallback_note = ""
    if persona_name:
        try:
            import persona as persona_mod
            r = persona_mod.ask(u, persona_name, q, history=history)
        except Exception:
            r = {"handled": False}
        if r.get("handled"):
            return {"reply": r["answer"], "mode": "persona", "persona": persona_name,
                    "level": r.get("level", 0), "sources": r.get("sources", [])}
        fallback_note = "（这个问题 %s 的视频里没讲过，以下是通用回答）\n\n" % persona_name

    msgs = []
    # A 向召回：问 AI 时也带上库里已沉淀的技能卡（这是「自己的经验」而不是通用知识）
    import skills
    card_ctx = skills.context_block(u, q, limit=2)
    if card_ctx:
        msgs.append({"role": "system",
                     "content": card_ctx + "\n\n以上资料里有技能卡时，优先按卡里的步骤回答，"
                                           "并注明「按《卡名》」；卡里没写的别硬编。"})
    for m in history[-10:]:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content})
    msgs.append({"role": "user", "content": q})
    # 增强模型白名单（付费旗舰，勾选才用；顺序即优先级）
    PREMIUM = ("glm-5.3", "glm-5.2", "glm-5.3-flash", "glm-5")
    s = load_model_settings()  # 设置页关掉的增强模型也一并拦截
    premium = [m for m in (body.get("models") or []) if m in PREMIUM and s["premium"].get(m, True)]
    ans = llm.chat_messages(msgs, tier="main", max_tokens=1500, models=premium)
    return {"reply": fallback_note + ans, "mode": "general",
            "persona": persona_name or ""}


@app.post("/api/save-page")
def api_save_page(request: Request, body: dict):
    """把一次问答存成知识页草稿（06-Wiki-定义/_待审/），带来源可回溯。"""
    u = require(request)
    q = (body.get("question") or "").strip()
    ans = (body.get("answer") or "").strip()
    if not q or not ans:
        raise HTTPException(400, "问题和答案不能为空")
    title = (body.get("title") or "").strip()
    sources = [str(s) for s in (body.get("sources") or []) if str(s).strip()]
    import digest
    import storage
    path = digest.save_qa_page(u, q, ans, sources, title)
    rel = str(path.relative_to(storage.user_dir(u))).replace("\\", "/")
    return {"ok": True, "path": rel,
            "msg": "已存为知识页草稿，去「技能」页待审区通过后转正。"}


# ===== 模型开关（设置页）=====
PREMIUM_MODELS = {  # 展示名：给前端渲染开关列表
    "glm-5.3-flash": ("GLM-5.3-Flash", "推荐·近免费（0.4/1.4元每百万tokens 五折）"),
    "glm-5.3": ("GLM-5.3", "旗舰（8/28元每百万tokens）"),
    "glm-5.2": ("GLM-5.2", "旗舰（8/28元每百万tokens）"),
    "glm-5": ("GLM-5", "上代旗舰·便宜（4/18元每百万tokens）"),
}


@app.get("/api/model-settings")
def get_model_settings(request: Request):
    require(request)
    s = load_model_settings()
    # premium 里没记录的模型默认开
    premium = {k: bool(s["premium"].get(k, True)) for k in PREMIUM_MODELS}
    return {"deepseek": s["deepseek"], "premium": premium, "models": PREMIUM_MODELS,
            "digest_ds": s["digest_ds"], "digest_glm53": s["digest_glm53"]}


@app.post("/api/model-settings")
def set_model_settings(request: Request, body: dict):
    u = require(request)
    if config.load_users().get(u, {}).get("role") != "admin":
        return JSONResponse({"ok": False, "err": "只有管理员可以修改模型设置"})
    s = {
        "deepseek": bool(body.get("deepseek", True)),
        "premium": {k: bool(v) for k, v in (body.get("premium") or {}).items() if k in PREMIUM_MODELS},
        "digest_ds": bool(body.get("digest_ds", True)),
        "digest_glm53": bool(body.get("digest_glm53", True)),
    }
    save_model_settings(s)
    return {"ok": True}


# ================= 每日日志（jilu）=================

import jilu
import tasks


@app.get("/jilu")
def jilu_page(request: Request):
    if not check_login(request):
        return RedirectResponse("/")
    return _html("jilu.html")


def _jilu_date(value, name="date"):
    try:
        return jilu._as_date(value, strict=True)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/jilu/today")
def jilu_today(request: Request):
    u = require(request)
    return jilu.today_view(u)


@app.get("/api/jilu/day")
def jilu_day(request: Request, date: str = ""):
    u = require(request)
    d = _jilu_date(date) if date else None
    day = jilu.read_day(u, d)
    return {"date": day["date"], "weekday": day["weekday"], "entries": day["entries"],
            "steps": day["steps"], "blocks": day["blocks"], "rel": day["rel"],
            "task_names": [t["name"] for t in tasks.list_tasks(u)]}


@app.get("/api/jilu/recent")
def jilu_recent(request: Request, days: int = 14):
    u = require(request)
    days = max(1, min(int(days or 14), 90))
    from datetime import date as _date, timedelta
    logs = jilu.list_days(u, since=_date.today() - timedelta(days=days))
    return {"days": [{"date": d["date"], "count": len(d["entries"]),
                      "weekday": d["weekday"]} for d in logs]}


@app.get("/api/jilu/progress")
def jilu_progress(request: Request, days: int = 14):
    u = require(request)
    days = max(1, min(int(days or 14), 90))
    return jilu.progress(u, days=days)


@app.get("/api/jilu/stats")
def jilu_stats(request: Request, days: int = 30):
    u = require(request)
    days = max(1, min(int(days or 30), 365))
    return jilu.stats(u, days=days)


@app.get("/api/jilu/summaries")
def jilu_summaries(request: Request):
    u = require(request)
    return {"list": jilu.list_summaries(u)}


@app.post("/api/jilu/add")
def jilu_add(request: Request, body: dict):
    u = require(request)
    text = body.get("text") or ""
    task = body.get("task")
    tags = body.get("tags")
    tools = body.get("tools")
    section = body.get("section") or "记录"
    d = _jilu_date(body.get("date")) if body.get("date") else None
    return jilu.add_entry(u, text, task=task, tags=tags, tools=tools, d=d, section=section)


@app.post("/api/jilu/del")
def jilu_del(request: Request, body: dict):
    u = require(request)
    d = _jilu_date(body.get("date"))
    # index=0 不能被 `or -1` 吞掉
    try:
        index = int(body["index"]) if body.get("index") is not None else -1
    except Exception:
        index = -1
    return jilu.delete_entry(u, d, index)


@app.post("/api/jilu/edit")
def jilu_edit(request: Request, body: dict):
    u = require(request)
    d = _jilu_date(body.get("date"))
    try:
        index = int(body["index"]) if body.get("index") is not None else -1
    except Exception:
        index = -1
    return jilu.update_entry(u, d, index,
                             text=body.get("text"),
                             task=body.get("task"),
                             tags=body.get("tags"),
                             tools=body.get("tools"))


@app.post("/api/jilu/step")
def jilu_step(request: Request, body: dict):
    u = require(request)
    d = _jilu_date(body.get("date"))
    try:
        n = int(body.get("n") or 0)
    except Exception:
        n = 0
    return jilu.set_step_done(u, d, n, bool(body.get("done", True)))


@app.post("/api/jilu/summarize")
def jilu_summarize(request: Request, body: dict):
    u = require(request)
    start = _jilu_date(body.get("start"), "start")
    end = _jilu_date(body.get("end"), "end")
    mode = (body.get("mode") or "weekly").strip()
    if mode not in ("weekly", "monthly", "tutorial", "skill"):
        raise HTTPException(400, "mode 不合法")
    return jilu.summarize(u, start, end, mode=mode, title=(body.get("title") or "").strip())


# ---- 待办清单（跨天持久，不绑日期）----

@app.get("/api/jilu/todo")
def jilu_todo_list(request: Request):
    u = require(request)
    return jilu.read_todo(u)


@app.post("/api/jilu/todo/add")
def jilu_todo_add(request: Request, body: dict):
    u = require(request)
    return jilu.add_todo(u,
                         body.get("text") or "",
                         due=body.get("due") or "",
                         task=body.get("task"),
                         tags=body.get("tags"))


@app.post("/api/jilu/todo/done")
def jilu_todo_done(request: Request, body: dict):
    u = require(request)
    # 注意：不能用 `body.get("index") or -1`，index=0 会被 falsy 吞成 -1
    try:
        index = int(body["index"]) if body.get("index") is not None else -1
    except Exception:
        index = -1
    return jilu.set_todo_done(u, index,
                              done=bool(body.get("done", True)),
                              from_done=bool(body.get("from_done", False)))


@app.post("/api/jilu/todo/del")
def jilu_todo_del(request: Request, body: dict):
    u = require(request)
    try:
        index = int(body["index"]) if body.get("index") is not None else -1
    except Exception:
        index = -1
    return jilu.delete_todo(u, index, done=bool(body.get("from_done", False)))


# ================= 小说创作（novel）=================

import novel


@app.get("/novel")
def novel_page(request: Request):
    if not check_login(request):
        return RedirectResponse("/")
    return _html("novel.html")


@app.get("/api/novel/daily")
def novel_daily(request: Request):
    u = require(request)
    out, err = novel.get_daily(u, request.query_params.get("date") or "")
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "daily": out}


@app.post("/api/novel/daily/save")
def novel_daily_save(request: Request, body: dict):
    u = require(request)
    out, err = novel.save_daily(u, body.get("date") or "", body.get("body") or "")
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "daily": out}


@app.post("/api/novel/daily/goal")
def novel_daily_goal(request: Request, body: dict):
    u = require(request)
    goal, err = novel.set_daily_goal(u, body.get("goal"))
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "goal": goal}


@app.get("/api/novel/books")
def novel_books(request: Request):
    u = require(request)
    return {"list": novel.list_books(u), "current": novel.current_book(u),
            "kinds": list(novel.KIND_DIR.keys()),
            "models": [{"id": i, "label": l} for i, l in novel.NOVEL_MODELS],
            "default_model": novel.DEFAULT_MODEL}


@app.post("/api/novel/book/new")
def novel_book_new(request: Request, body: dict):
    u = require(request)
    name = (body.get("name") or "").strip()
    genre = (body.get("genre") or "").strip()
    summary = (body.get("summary") or "").strip()
    slug, err = novel.create_book(u, name, genre, summary)
    if err:
        return JSONResponse({"ok": False, "err": err})
    novel.switch_book(u, slug)
    return {"ok": True, "book": slug}


@app.post("/api/novel/book/switch")
def novel_book_switch(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip()
    if not novel._book_dir(u, book):
        return JSONResponse({"ok": False, "err": "书不存在"})
    return {"ok": True, "book": novel.switch_book(u, book)}


@app.get("/api/novel/cards")
def novel_cards(request: Request, kind: str = "character"):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"list": novel.list_cards(u, book, kind), "book": book}


@app.post("/api/novel/card/new")
def novel_card_new(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    kind = (body.get("kind") or "character").strip()
    rel, err = novel.create_card(u, book, kind, body)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "path": rel}


@app.get("/api/novel/chapters")
def novel_chapters(request: Request):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"list": novel.list_chapters(u, book), "book": book}


@app.post("/api/novel/chapter/new")
def novel_chapter_new(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    title = (body.get("title") or "").strip()
    volume = body.get("volume") or 1
    body_text = body.get("body") or ""
    out, err = novel.create_chapter(u, book, title, volume, body_text)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "chapter": out}


@app.get("/api/novel/chapter")
def novel_chapter_get(request: Request, volume: int = 1, order: int = 1):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    ch = novel.get_chapter(u, book, volume, order)
    if not ch:
        return JSONResponse({"ok": False, "err": "章节不存在"})
    return {"ok": True, "chapter": ch, "book": book}


@app.post("/api/novel/chapter/save")
def novel_chapter_save(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    try:
        volume = int(body.get("volume") or 1)
        order = int(body.get("order") or 1)
    except Exception:
        raise HTTPException(400, "volume/order 必须是数字")
    out, err = novel.save_chapter(u, book, volume, order,
                                  body.get("body") or "",
                                  status=(body.get("status") or "").strip())
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "file": out}


@app.get("/api/novel/settings")
def novel_settings(request: Request):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"settings": novel.get_settings(u, book), "book": book}


@app.post("/api/novel/settings/save")
def novel_settings_save(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    name = (body.get("name") or "").strip()
    out, err = novel.save_setting(u, book, name, body.get("body") or "")
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "file": out}


@app.post("/api/novel/card/gen")
def novel_card_gen(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    kind = (body.get("kind") or "character").strip()
    hint = (body.get("hint") or "").strip()
    model = (body.get("model") or "").strip()
    d, err = novel.gen_card(u, book, kind, hint, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "card": d, "book": book}


@app.post("/api/novel/chapter/write")
def novel_chapter_write(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    try:
        volume = int(body.get("volume") or 1)
        order = int(body.get("order") or 1)
    except Exception:
        raise HTTPException(400, "volume/order 必须是数字")
    instruction = (body.get("instruction") or "").strip()
    model = (body.get("model") or "").strip()
    out, err = novel.write_chapter(u, book, volume, order, instruction, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "body": out}


@app.get("/api/novel/chapter/context")
def novel_chapter_context(request: Request, volume: int = 1, order: int = 1):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    ctx = novel.chapter_context(u, book, volume, order)
    return {"context": ctx, "book": book}


@app.post("/api/novel/check")
def novel_check(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    model = (body.get("model") or "").strip()
    report, err = novel.check_consistency(u, book, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "report": report}


@app.get("/api/novel/graph")
def novel_graph(request: Request):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"graph": novel.relations_graph(u, book), "book": book}


@app.post("/api/novel/chapter/polish")
def novel_polish(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    try:
        volume = int(body.get("volume") or 1)
        order = int(body.get("order") or 1)
    except Exception:
        raise HTTPException(400, "volume/order 必须是数字")
    model = (body.get("model") or "").strip()
    out, err = novel.polish(u, book, volume, order, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "body": out}


@app.get("/api/novel/foreshadows")
def novel_foreshadows(request: Request, status: str = ""):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"list": novel.list_foreshadows(u, book, status or None), "book": book}


@app.post("/api/novel/foreshadow/set")
def novel_foreshadow_set(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    name = (body.get("name") or "").strip()
    closed = bool(body.get("closed", True))
    msg, err = novel.set_foreshadow(u, book, name, closed)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "msg": msg}


# ---- P0/P1：起名、情节摘要、抽卡、脑洞/简介 ----

@app.get("/api/novel/name/kinds")
def novel_name_kinds(request: Request):
    require(request)
    return {"kinds": novel.NAME_KINDS}


@app.post("/api/novel/name/gen")
def novel_name_gen(request: Request, body: dict):
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    kind = (body.get("kind") or "male").strip()
    try:
        count = int(body.get("count") or 10)
    except Exception:
        count = 10
    extra = (body.get("extra") or "").strip()
    model = (body.get("model") or "").strip()
    names, err = novel.gen_names(u, book, kind, count, extra, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "names": names, "kind": kind}


@app.get("/api/novel/summaries")
def novel_summaries(request: Request):
    u = require(request)
    book = (request.query_params.get("book") or "").strip() or novel.current_book(u)
    return {"list": novel.list_summaries(u, book), "book": book}


@app.post("/api/novel/chapter/summary")
def novel_chapter_summary(request: Request, body: dict):
    """生成并保存本章情节点摘要（长期记忆）。"""
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    try:
        volume = int(body.get("volume") or 1)
        order = int(body.get("order") or 1)
    except Exception:
        raise HTTPException(400, "volume/order 必须是数字")
    model = (body.get("model") or "").strip()
    text, err = novel.gen_and_save_summary(u, book, volume, order, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "summary": text}


@app.post("/api/novel/draw")
def novel_draw(request: Request, body: dict):
    """抽卡模式：同一提示生成多个候选回复。"""
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    prompt_text = (body.get("prompt") or "").strip()
    try:
        count = int(body.get("count") or 3)
    except Exception:
        count = 3
    try:
        max_tokens = int(body.get("max_tokens") or 1200)
    except Exception:
        max_tokens = 1200
    model = (body.get("model") or "").strip()
    cards, err = novel.draw_cards(u, book, prompt_text, count, max_tokens, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "cards": cards}


@app.post("/api/novel/idea")
def novel_idea(request: Request, body: dict):
    """脑洞生成器。"""
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    gender = (body.get("gender") or "男频").strip()
    genre = (body.get("genre") or "").strip()
    trend = (body.get("trend") or "").strip()
    model = (body.get("model") or "").strip()
    text, err = novel.gen_idea(u, book, gender, genre, trend, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "text": text}


@app.post("/api/novel/blurb")
def novel_blurb(request: Request, body: dict):
    """简介生成器。"""
    u = require(request)
    book = (body.get("book") or "").strip() or novel.current_book(u)
    style_ref = (body.get("style_ref") or "").strip()
    model = (body.get("model") or "").strip()
    text, err = novel.gen_blurb(u, book, style_ref, model=model)
    if err:
        return JSONResponse({"ok": False, "err": err})
    return {"ok": True, "text": text}
