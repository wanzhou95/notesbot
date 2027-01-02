# AGENTS.md — 本仓库的工作契约

> 给在本仓库工作的 AI / Agent / 人：动手前先读这份。它定义**必须做**和**绝对不要做**的事。
> 违反这里任何一条，都可能让用户已经跑起来的功能失效。

---

## 零、最先读这一条：可能有人在同时改这个仓库

**这个仓库经常被多个会话同时修改**（一个窗口改小说、一个窗口改日志、一个窗口修 bug）。

由此推出三条硬规则：

1. **不许假设「本地文件 = 全部改动」**。别人可能已经在服务器上部署、在别的分支上提交。
2. **改动前先看服务器现状**，不要只看本地。
3. **提交前必须校验「没把别人的东西弄丢」**（见第三节，有强制检查清单）。

---

## 一、动手前的必查清单（每次开始都要跑）

```bash
# 1. 本地状态：有哪些未提交改动、和远端差多少
git status -sb
git log --oneline -5
git log --oneline -5 origin/main

# 2. 本地所有分支（含远端）
git branch -a

# 3. 服务器上实际是什么状态（关键！不能只看本地）
#    把 <SERVER_HOST> 换成你的服务器地址（别把真实 IP 写进仓库）
ssh "$SERVER_HOST" "systemctl is-active notesbot.service; \
  ls -1 /srv/app/notesbot/app/*.py | xargs -n1 basename | tr '\n' ' '; \
  sudo -n -u notesbot git -C /srv/app/notesbot/app log --oneline -3; \
  sudo -n -u notesbot git -C /srv/app/notesbot/app status --porcelain"
```

**如果服务器上的文件和本地不一致，先搞清楚为什么**，不要直接覆盖。

---

## 二、部署规则：只装你改的，不装你以为的

### 2.1 部署前必做

| # | 检查 | 为什么 |
|---|---|---|
| 1 | `ls /srv/app/notesbot/app/*.py` | 服务器上可能有本地没有的模块（如别人新增的 `novel.py`） |
| 2 | 看服务器上那些模块被谁 import | 如果你传的 `web.py` 缺了对应 import，**已上线功能会 404** |
| 3 | 备份 `/srv/backup/app-before-<功能>-<时间>.tar.gz` | 出问题能回滚 |
| 4 | 确认视频队列为空 | `video.list_jobs` 四账号无 `done=False` |

### 2.2 部署方式：按文件粒度，不要整目录覆盖

**错**：拿本地快照生成一份"干净版"整套覆盖 → 会把别人的功能抹掉。

**对**：
- 只 `install` 你**确实改过**的文件
- 传 `web.py` 这类"入口文件"之前，先 diff 服务器版和本地版，确认**没有删掉别人的路由**
- 如果必须传入口文件，**保留别人的 import 和路由段**

### 2.3 部署后必验

```bash
# 服务活着
curl -s http://127.0.0.1:18080/health          # {"ok":true}
systemctl is-active notesbot.service

# 所有已知页面的路由都还在（不能 404）
for p in / /jilu /novel /api/tasks /api/jilu/todo /api/novel/books; do
  echo "$p -> $(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080$p)"
done

# 无异常日志
sudo journalctl -u notesbot.service --since "-3 min" | grep -icE "traceback|error"
```

**任何一条从"非 404"变成"404" = 你把功能弄断了，立刻回滚。**

### 2.4 标准部署 8 步（完整链路，别跳步）

2.1~2.3 是检查点，下面是把一次改动送上线的完整顺序。**每步都有校验，失败就停在原地（修好或回滚），不要往下走。**
`$SERVER_HOST` 换成服务器地址；`<文件>` 换成本次改的文件。

```bash
# ① 本地语法校验
python -m py_compile <改过的.py>
#    改前端：抽 <script> 跑 node --check；把 static/index.html 的 <span class="ver"> +1

# ② 唯一临时目录 + scp + 双向 MD5（一次取时间戳，别取两次）
TS=$(date +%Y%m%d-%H%M%S); D=/tmp/nb-$TS
ssh "$SERVER_HOST" "mkdir -p $D && echo $D"      # 记下打印出的 D
scp -q <文件> "$SERVER_HOST:$D/<文件>"
md5sum <文件>; ssh "$SERVER_HOST" "md5sum $D/<文件>"   # 两边必须一字不差
```

> 为什么必须唯一临时目录：`/tmp` 有同名旧文件时 `scp` 会静默失败、`install` 装到旧文件上。
> 为什么 `D` 只取一次时间戳：scp 和 install 各取一次会落到两个不同目录。

```bash
# ③ 重启闸门：有视频任务在跑 → 只 install 不 restart，等队列空了再重启
ssh "$SERVER_HOST" "sudo ls /srv/app/notesbot/data/video_work/ | head; \
  ps -ef | grep -cE '[f]fmpeg|[y]t-dlp'; \
  sudo find /srv/app/notesbot/data/video_work -type f -newermt '-40 seconds' | wc -l"

# ④ 备份 + 单文件 install（属主必须是 notesbot，不能用 root 属主文件覆盖）
ssh "$SERVER_HOST" "D=$D
  sudo cp -a /srv/app/notesbot/app/<文件> /srv/app/notesbot/app/<文件>.bak.\$(date +%Y%m%d%H%M)
  sudo install -o notesbot -g notesbot -m 644 \$D/<文件> /srv/app/notesbot/app/<文件>
  md5sum /srv/app/notesbot/app/<文件>"

# ⑤ 重启 + 探活（不重启 = 进程里跑的旧代码，等于没部署）
ssh "$SERVER_HOST" "sudo systemctl restart notesbot; sleep 6
  systemctl is-active notesbot
  curl -s -o /dev/null -w 'health %{http_code}\n' http://127.0.0.1:18080/health"
#    再按 2.3 验所有页面不 404、journalctl 无 traceback
```

**⑥ 隔离验证、⑦ 手册、⑧ 提交推送与日志** 见 2.5 / 2.6。

### 2.5 隔离环境验证（真实链路，不许碰真实库）

改了运行时 py / 前端（不只是文档或脚本）就必须做。用**临时账号 + 临时 NOTES_ROOT/NOTESBOT_DATA + 18099 端口**，跑完删干净。

```bash
ISO=/tmp/iso-$(date +%Y%m%d)
ssh "$SERVER_HOST" "sudo mkdir -p $ISO/notes $ISO/data && sudo chown -R notesbot:notesbot $ISO
  # 两个必须：抖音下载器软链 + 复制生产的模型设置（否则默认开 DeepSeek，会卡在生成速览）
  sudo ln -sfn /srv/app/notesbot/data/douyin-ytdlp $ISO/data/douyin-ytdlp
  sudo cp /srv/app/notesbot/data/model_settings.json $ISO/data/
  # 临时账号
  sudo -u notesbot env NOTES_ROOT=$ISO/notes NOTESBOT_DATA=$ISO/data \
    PYTHONPATH=/srv/app/notesbot:/srv/app/notesbot/app \
    /srv/app/notesbot/venv/bin/python -c 'import users; users.create_user(\"isotest\",\"user\",\"Test123456\")'
  # 起隔离实例（带内存兜底）
  sudo systemd-run --unit=isotest --uid=notesbot -p WorkingDirectory=/srv/app/notesbot -p MemoryMax=1G \
    --setenv=NOTES_ROOT=$ISO/notes --setenv=NOTESBOT_DATA=$ISO/data \
    --setenv=PYTHONPATH=/srv/app/notesbot:/srv/app/notesbot/app \
    /srv/app/notesbot/venv/bin/uvicorn app.web:app --host 127.0.0.1 --port 18099 --workers 1"
```

用 HTTP 走一遍真实链路（登录 → 主操作 → 轮询到完成），然后收尾并复核基线：

```bash
ssh "$SERVER_HOST" "sudo systemctl stop isotest; sudo systemctl reset-failed isotest
  sudo rm -rf $ISO
  sudo md5sum /srv/app/notesbot/data/users.json /srv/app/notesbot/data/web_users.json  # 与基线一致
  sudo ls /srv/notes   # 必须仍只有 other wanzhou xuyingsi"
```

### 2.6 收尾三件事（手册 / 双分支推送 / 日志）

1. **手册**：改 `..\知识库\使用手册详细.md` 的对应章节 + `version` + `updated` + 更新日志表（Obsidian 库经 Syncthing 到服务器，有几秒延迟）
2. **提交与推送（每次都做，默认含 push）**

```bash
# 本地（只 add 本次文件，不要 -A）
git add <本次文件> && git commit -m "..." && git push origin main

# 服务器（独立仓库，分支 server；只 add 本次文件）
ssh "$SERVER_HOST" "cd /srv/app/notesbot/app && sudo -u notesbot git add <本次文件> \
  && sudo -u notesbot git commit -m '...（与 main <短哈希> 同源）' \
  && sudo -u notesbot git push origin server"
```

- 不推只有三种情况：只读不改、验证没过、用户明说先别推；`push` 遇到网络重置就重试到成功
- 服务器与本地是**两套独立 git**：上传靠 scp+install，git 只留痕。`git pull` 不能当部署用（服务器工作区常有多窗口的未提交改动），服务器 commit 也不要 `git add -A`
- 不 `git push --force`，不在服务器乱 `git checkout`

3. **日志**：追加到本会话工作区 `.workbuddy\memory\YYYY-MM-DD.md`（append-only），写清根因 / 改动 / 测试结果 / commit 号

---

## 三、提交前强制检查（防止把别人开发弄没）

**这一节对应 2026-12-11 出过的真实事故：一次提交把小说功能抹掉了。**

### 提交前逐条核对，全部通过才能 `git add`

#### ① 有没有别人的改动混在里面？

```bash
git status --short          # 看全部改动文件
git diff --stat             # 看改动规模
```

**逐个文件问自己：这个改动是我做的吗？**
- 不是我的 → **不要 add 它**
- 不确定 → 看 `git diff <file>`，看内容判断

#### ② 有没有把别人已提交的功能删掉？

```bash
# 你的分支和远端差什么
git log --oneline origin/main..HEAD      # 我多出来的提交
git log --oneline HEAD..origin/main      # 远端有我没有的（别人刚推的）

# 关键：本次改动有没有整段删除
git diff | grep '^-' | grep -vE '^---' | head -50
```

**看到成片的删除行（尤其 `@app.get/@app.post` 路由、`import xxx`、`XXX_DIR = ` 常量），立刻停下来查清楚。**

#### ③ 常量与目录是否被别人扩展过？

```bash
grep -n "CATEGORIES" config.py
grep -rn "ALLOWED_TOP\|SKIP_DIRS\|SCAN_DIRS\|SKIP_DIR_NAMES" *.py
```

别人可能加了新目录（`08-小说创作`），你如果按旧值覆盖，会把那个目录从白名单里删掉。

#### ④ 先合并再提交，不要覆盖

```bash
git fetch origin
git log --oneline HEAD..origin/main    # 有东西 → 先 rebase/merge
git rebase origin/main                 # 或 git merge origin/main
```

**不要用 `git push --force`**。不要用 `git checkout <file>` 覆盖别人刚改的文件。

#### ⑤ 提交信息写清楚"只动了什么"

```
feat: 日志待办清单（仅 jilu.py / web.py 待办路由 / graph.py 待办命令）
```

在 body 里列清楚动了哪些文件、哪些**故意没动**。

---

## 四、提交范围约定

| 分支 | 放什么 | 不放什么 |
|---|---|---|
| `main` | 全部源码 + `scripts/` + `deploy/` + 文档 | 密钥、`.env`、数据库、用户数据 |
| `server` | **只放运行所需**（服务实际 import 的那些 py + static） | `scripts/`、`deploy/`、本地工具 |

**不要把 `scripts/` 推到 `server` 分支**。

---

## 五、绝对不要做的事

| # | 禁止 | 后果 |
|---|---|---|
| 1 | `git push --force` 到 `main` / `server` | 直接抹掉别人的提交 |
| 2 | 用本地快照整套覆盖 `/srv/app` | 抹掉别人已部署的功能 |
| 3 | 传 `web.py` 时删掉别人的 `import` / 路由 | 已上线页面 404 |
| 4 | 按旧快照覆盖 `config.CATEGORIES` | 别人的目录从白名单消失 |
| 5 | `rm -rf` 任何用户库目录 | 用户数据丢失（一律 `shutil.move` 到 `.trash/`） |
| 6 | 把 `.env`、`users.json`、密钥写进代码或文档 | 泄露 |
| 7 | 在没备份的情况下做结构改动 | 无法回滚 |
| 8 | 改 `.py` 后不重启就声称"已生效" | 假汇报 |

---

## 六、改代码的具体约束

### 6.1 `config.CATEGORIES` 是目录名唯一源头

加/改目录名，必须同步：

```
tasks.PROJECTS
skills.SKILL_DIR / WIKI_DIR / CARD_DIRS
digest.SKILL_DIR / WIKI_DIR / SKIP_DIRS
video.VIDEO_DIR
index.SCAN_DIRS
lint.SCAN_DIRS
review.CARD_DIRS
fileops.ALLOWED_TOP
upload.py 的分类兜底
rag.SKIP_DIR_NAMES（按需）
```

### 6.2 改目录名必须同时迁移三处数据

- `_index/归纳台账.md` 第 4 列（`review._ledger_key_for` 靠它反查）
- `_index/整理台账.md` 第 4 列（`upload.load_ledger` 靠它去重）
- 向量库相对路径（必须 `rag.reindex_user` 重建，否则搜索静默返回空）

### 6.3 `node_qa` 的提问顺序不许打乱

```
技能卡 → 任务实时状态 → 全库目录导航 → RAG → 回答带来源
```

### 6.4 日志（`07-Daily-日志`）与任务（`01-Projects-任务`）的边界

- 日志只写 `<年-月>/<日期>.md` 和 `_待办.md`，**不建任务目录、不改任务状态**
- `[task::名字]` 是单向只读引用
- 日志不进 `digest` 自动归纳、不进 `index` / `lint` 扫描，但**要能被 RAG 搜到**

### 6.5 删除一律进 `.trash/`

`.trash/` 已被 `.stignore` 排除，不会同步。不硬删。

---

## 七、发现冲突时的处理顺序

1. **先停手**，不要继续写代码
2. 判断：这是我改的，还是别人改的？
3. 别人的 → 保留；需要改它 → 先问用户
4. 我改的和别人改的碰在一起（同一文件同一段）→ **合并**，两边都要在
5. 合并不了 → 报告用户，列出冲突点，不要自己选一个覆盖另一个

---

## 八、用户只说「发布」时的动作

当用户发「发布」（或「发一下」「帮我发布」）且没有其它说明时，理解为：
**把本地所有未提交的改动提交 → 推送 GitHub → 按第二节 SOP 部署到服务器**。

首选执行（已脚本化，等价于 2.4~2.6）：

```bash
python scripts/publish.py -m "<按本次改动写清提交信息>"
python scripts/publish.py -m "..." --dry-run   # 先干跑看计划，不动任何东西
```

脚本依次做：列改动 → 拒绝敏感文件/跳过临时文件 → preflight（只放行 import 扩行误报）→ commit → push origin main → 只部署本地与服务器有差异的 `*.py` / `static/*` → 备份 `/srv/backup/app-before-publish-<ts>.tar.gz` → 唯一临时目录 + 双向 MD5 → install → 有 `.py` 变化才重启 → health / 已知路由 / 日志检查（失败自动回滚）→ server 分支只 add 本次文件并 push。

- 服务器地址从本地 `.publish.json`（已 gitignore）或环境变量 `NOTESBOT_HOST` / `--host` 读，**不要把 IP 写进仓库**。
- 仅本地临时文件会被跳过（`_smoke_`、`*.tmp`、`*.bak`、`~`、`*.orig`、`*.swp`）。
- 有视频任务在跑时脚本会中止部署（先等队列空）；确认安全才用 `--force`。
- 脚本失败或不在时，退回第二节 2.4~2.6 手动做；收尾照旧把结果追加到工作区 `.workbuddy\memory\YYYY-MM-DD.md`。

---

## 九、每次收工前自查

- [ ] `git status` 里每个改动文件都是我有意改的
- [ ] 没有整段删除别人的 import / 路由 / 常量项
- [ ] 已 `git fetch` 并确认没有落后远端
- [ ] 服务器上所有已知页面路由都还能访问（没变 404）
- [ ] 部署过的话：备份在 `/srv/backup/`，回滚命令已写进交付文档
- [ ] 部署过的话：已按 2.4~2.6 走完 —— 双向 MD5、重启 + health、隔离验证已清理、本地 `push origin main`、服务器已 commit + `push origin server`、手册与日志已更新
- [ ] 交付文档写清楚：动了什么、没动什么、怎么回滚

---

*本文件由 2026-12-11 一次真实事故后补写：部署时抹掉了并行开发的小说功能。*
