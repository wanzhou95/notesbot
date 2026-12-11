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

## 八、每次收工前自查

- [ ] `git status` 里每个改动文件都是我有意改的
- [ ] 没有整段删除别人的 import / 路由 / 常量项
- [ ] 已 `git fetch` 并确认没有落后远端
- [ ] 服务器上所有已知页面路由都还能访问（没变 404）
- [ ] 部署过的话：备份在 `/srv/backup/`，回滚命令已写进交付文档
- [ ] 交付文档写清楚：动了什么、没动什么、怎么回滚

---

*本文件由 2026-12-11 一次真实事故后补写：部署时抹掉了并行开发的小说功能。*
