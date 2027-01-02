#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键发布：用户只说「发布」时跑这个脚本。

流程（对齐 AGENTS.md 第二节 SOP）：
  1. 检查本地未提交改动（拒绝敏感文件 / 临时文件单独拦下）
  2. 跑 preflight.py（仅放行「import 扩行」这一种已知误报）
  3. git add + commit（有改动时）
  4. git push origin main
  5. 比对本地 vs 服务器运行文件（*.py + static/*），只部署有差异的
  6. 备份 → 唯一临时目录 → scp → 双向 MD5 → install
  7. 有 .py 变化才重启；health / 路由 / 日志检查；失败自动回滚
  8. 服务器 server 分支只 add 本次文件并提交、push

用法：
    python scripts/publish.py -m "feat: xxx"
    python scripts/publish.py -m "..." --dry-run     # 只检查，不动任何东西
    python scripts/publish.py -m "..." --no-deploy   # 只 commit + push
    python scripts/publish.py -m "..." --host HOST   # 指定服务器

服务器地址：--host > 环境变量 NOTESBOT_HOST > 仓库根 .publish.json（本地文件，不入库）
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = "/srv/app/notesbot/app"
VENV_PY = "/srv/app/notesbot/venv/bin/python"
BACKUP_DIR = "/srv/backup"
BASE = "http://127.0.0.1:18080"
ROUTES = ["/", "/jilu", "/novel", "/api/tasks", "/api/jilu/todo", "/api/novel/books"]
SENSITIVE_NAMES = {"users.json", "web_users.json", "sensitive-patterns.txt", ".publish.json"}
TEMP_RE = re.compile(r"(_smoke_|\.tmp$|\.bak|~$|\.orig$|\.swp$)")


def run(cmd, cwd=None, check=False, timeout=300, env_extra=None):
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    if env_extra:
        env.update(env_extra)
    p = subprocess.run(cmd, cwd=str(cwd or ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout, env=env)
    if check and p.returncode != 0:
        raise RuntimeError("命令失败(%s): %s\n%s\n%s"
                           % (p.returncode, " ".join(cmd), p.stdout.strip(), p.stderr.strip()))
    return p


def git(args, check=False, timeout=120):
    return run(["git"] + args, cwd=ROOT, check=check, timeout=timeout)


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def say(msg=""):
    print(msg, flush=True)


def die(msg, code=1):
    say("✗ " + msg)
    sys.exit(code)


# ---------------- 1. 本地改动 ----------------

def is_sensitive(p):
    p2 = p.replace("\\", "/")
    base = p2.rsplit("/", 1)[-1]
    if base in SENSITIVE_NAMES:
        return True
    if base == ".env" or (base.startswith(".env.") and base != ".env.example"):
        return True
    if base.endswith((".key", ".pem", ".db", ".sqlite", ".sqlite3", ".p12", ".pfx")):
        return True
    if p2.startswith(("private/", "extras/")) or "/private/" in p2:
        return True
    return False


def worktree_changes():
    out = git(["status", "--porcelain", "-uall"]).stdout
    paths, temps = [], []
    for ln in out.splitlines():
        if not ln.strip():
            continue
        code, raw = ln[:2], ln[3:].strip()
        path = raw.split(" -> ", 1)[-1].strip('"')
        if is_sensitive(path):
            die("工作区出现敏感文件：%s —— 拒绝提交，请检查 .gitignore 或删除它" % path)
        if code == "??" and TEMP_RE.search(path):
            temps.append(path)
            continue
        paths.append(path)
    return sorted(set(paths)), temps


def check_remote_sync():
    git(["fetch", "origin", "--quiet"])
    behind = [l for l in git(["log", "--oneline", "HEAD..origin/main"]).stdout.splitlines() if l.strip()]
    if behind:
        die("本地落后 origin/main %d 个提交，先合并再发布：\n      %s"
            % (len(behind), "\n      ".join(behind[:5])))
    ahead = [l for l in git(["log", "--oneline", "origin/main..HEAD"]).stdout.splitlines() if l.strip()]
    return ahead


# ---------------- 2. preflight（放行 import 扩行误报） ----------------

IMPORT_FROM_RE = re.compile(r"^from\s+(\S+)\s+import\s+(.+)$")
IMPORT_RE = re.compile(r"^import\s+(.+)$")


def _names(part):
    part = part.strip().strip("()")
    out = set()
    for token in part.split(","):
        token = token.strip()
        if not token:
            continue
        out.add(token.split(" as ")[0].strip())
    return out


def _import_covered(old_line, added_lines):
    old_line = old_line.strip()
    m = IMPORT_FROM_RE.match(old_line)
    if m:
        mod, names = m.group(1), _names(m.group(2))
        for ln in added_lines:
            m2 = IMPORT_FROM_RE.match(ln.strip())
            if m2 and m2.group(1) == mod and names <= _names(m2.group(2)):
                return True
        return False
    m = IMPORT_RE.match(old_line)
    if m:
        names = _names(m.group(1))
        for ln in added_lines:
            m2 = IMPORT_RE.match(ln.strip())
            if m2 and names <= _names(m2.group(1)):
                return True
        return False
    return False


def run_preflight():
    p = run([sys.executable, "scripts/preflight.py"], cwd=ROOT)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode == 0:
        return True, out
    diff = git(["diff", "--unified=0", "HEAD"]).stdout
    added = [l[1:].strip() for l in diff.splitlines()
             if l.startswith("+") and not l.startswith("+++")]
    unexplained = []
    for ln in out.splitlines():
        s = ln.strip()
        if not s.startswith("STOP"):
            continue
        m = re.search(r"\[(from import|import 语句)\]\s+(.+)$", s)
        if m and _import_covered(m.group(2), added):
            continue
        unexplained.append(s)
    # 非 STOP 的阻塞项（如落后远端）也要算
    for ln in out.splitlines():
        s = ln.strip()
        if ("落后" in s or "删掉了目录" in s) and s not in unexplained:
            unexplained.append(s)
    if unexplained:
        return False, out + "\n未解释的阻塞项：\n  " + "\n  ".join(unexplained[:8])
    return True, out + "\n(preflight 仅报 import 扩行误报，已确认新增行是超集，放行)"


# ---------------- 3/4. commit + push ----------------

def push_branch(branch, tries=3):
    last = ""
    for i in range(tries):
        p = git(["push", "origin", branch])
        last = (p.stdout or "") + (p.stderr or "")
        if p.returncode == 0:
            return True, last
        time.sleep(2)
    return False, last


# ---------------- 服务器交互 ----------------

def ssh_run(host, cmd, input_text=None, timeout=240):
    return subprocess.run(["ssh", "-o", "ConnectTimeout=10", host, cmd],
                          input=input_text, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def scp_put(host, local, remote):
    return subprocess.run(["scp", "-q", str(local), "%s:%s" % (host, remote)],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=240)


def clear_noise(text):
    bad = ("WARNING: connection", "vulnerable to", "may need to be upgraded",
           "store now, decrypt later")
    return "\n".join(l for l in (text or "").splitlines() if not any(b in l for b in bad))


def resolve_host(args):
    if args.host:
        return args.host
    if os.environ.get("NOTESBOT_HOST"):
        return os.environ["NOTESBOT_HOST"]
    cfg = ROOT / ".publish.json"
    if cfg.is_file():
        try:
            return (json.loads(cfg.read_text(encoding="utf-8")) or {}).get("host", "")
        except Exception:
            pass
    return ""


def candidate_files():
    tracked = git(["ls-files"]).stdout.splitlines()
    return [f for f in tracked if (f.endswith(".py") and "/" not in f) or f.startswith("static/")]


def server_state(host, candidates):
    cmd = ("cd %s && md5sum %s 2>&1; echo '---FILES---'; "
           "(ls -1 *.py 2>/dev/null; ls -1 static/* 2>/dev/null)"
           % (APP_DIR, " ".join(shlex.quote(f) for f in candidates)))
    p = ssh_run(host, cmd)
    if p.returncode != 0 and "---FILES---" not in (p.stdout or ""):
        die("连接服务器失败：%s\n%s" % ((p.stderr or "").strip()[:200], (p.stdout or "").strip()[:200]))
    md5s, files, in_files = {}, [], False
    for ln in (p.stdout or "").splitlines():
        ln = ln.strip()
        if ln == "---FILES---":
            in_files = True
            continue
        if in_files:
            if ln:
                files.append(ln)
            continue
        m = re.match(r"([0-9a-f]{32})\s+\*?(.+)$", ln)
        if m:
            md5s[m.group(2).strip()] = m.group(1)
    return md5s, files


def video_queue_busy(host):
    code = (
        "import sys, os\n"
        "sys.path.insert(0, '/srv/app/notesbot/app'); os.chdir('/srv/app/notesbot/app')\n"
        "import video, config\n"
        "t = 0\n"
        "for u in list(getattr(config, 'USERS', {}).keys()):\n"
        "    try:\n"
        "        js = video.list_jobs(u)\n"
        "        t += len([j for j in js if not j.get('done') and not j.get('err')])\n"
        "    except Exception:\n"
        "        pass\n"
        "print(t)\n"
    )
    p = ssh_run(host, "sudo -u notesbot %s -c %s" % (VENV_PY, shlex.quote(code)))
    for ln in reversed((p.stdout or "").splitlines()):
        if ln.strip().isdigit():
            return int(ln.strip())
    return 0


def check_changed_syntax(changed):
    for f in changed:
        p = ROOT / f
        if f.endswith(".py"):
            try:
                compile(p.read_text(encoding="utf-8"), f, "exec")
            except SyntaxError as e:
                die("语法错误 %s：%s" % (f, e))
        elif f.endswith(".html"):
            text = p.read_text(encoding="utf-8")
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", text, re.S)
            if not scripts:
                continue
            tmp = Path(tempfile.gettempdir()) / "nb_publish_check.js"
            tmp.write_text("\n;\n".join(scripts), encoding="utf-8")
            try:
                r = run(["node", "--check", str(tmp)], cwd=ROOT)
                if r.returncode != 0:
                    die("前端脚本语法错误 %s：\n%s" % (f, (r.stderr or r.stdout or "")[:400]))
            except FileNotFoundError:
                say("  (本机没有 node，跳过前端脚本语法检查)")
            finally:
                try:
                    tmp.unlink()
                except Exception:
                    pass


def deploy(host, msg, changed, backup_tag):
    ts = backup_tag
    say("\n== 部署到 %s ==" % host)
    py_changed = [f for f in changed if f.endswith(".py")]

    # 语法
    check_changed_syntax(changed)

    # 视频队列
    busy = video_queue_busy(host)
    if busy and not FORCE:
        die("服务器有 %d 个视频任务在跑，先等队列空再发布（或加 --force 强行继续）" % busy, 3)

    # 备份
    r = ssh_run(host, "sudo mkdir -p %s && sudo tar -czf %s/app-before-publish-%s.tar.gz "
                      "-C /srv/app/notesbot --exclude=app/.git app && echo BK_OK"
                % (BACKUP_DIR, BACKUP_DIR, ts))
    if "BK_OK" not in (r.stdout or ""):
        die("服务器备份失败：%s" % clear_noise((r.stderr or r.stdout or ""))[:300])
    backup = "%s/app-before-publish-%s.tar.gz" % (BACKUP_DIR, ts)
    say("备份：%s" % backup)

    # 上传 → 校验 → 安装
    tmpd = "/tmp/nbpub-%s" % ts
    dirs = sorted({str(Path(f).parent) for f in changed} - {"."})
    mkdir_cmd = "mkdir -p %s %s" % (tmpd, " ".join(shlex.quote(tmpd + "/" + d) for d in dirs))
    r = ssh_run(host, mkdir_cmd)
    if r.returncode != 0:
        die("创建临时目录失败：%s" % (r.stderr or "")[:200])
    for f in changed:
        p = scp_put(host, ROOT / f, tmpd + "/" + f)
        if p.returncode != 0:
            die("上传失败 %s：%s" % (f, (p.stderr or p.stdout or "")[:200]))
    r = ssh_run(host, "cd %s && md5sum %s" % (tmpd, " ".join(shlex.quote(f) for f in changed)))
    remote_md5 = {}
    for ln in (r.stdout or "").splitlines():
        m = re.match(r"([0-9a-f]{32})\s+\*?(.+)$", ln.strip())
        if m:
            remote_md5[m.group(2).strip()] = m.group(1)
    for f in changed:
        if md5_file(ROOT / f) != remote_md5.get(f):
            die("MD5 校验不一致：%s —— 中止，未安装任何文件" % f)
    say("MD5 双向校验通过（%d 个文件）" % len(changed))

    install_cmd = ("cd %s && for f in %s; do sudo install -d -o notesbot -g notesbot \"$(dirname \"$f\")\"; "
                   "sudo install -o notesbot -g notesbot -m 644 \"%s/$f\" \"%s/$f\" || exit 1; done && echo INSTALL_OK"
                   % (APP_DIR, " ".join(shlex.quote(f) for f in changed), tmpd, APP_DIR))
    r = ssh_run(host, install_cmd)
    if "INSTALL_OK" not in (r.stdout or ""):
        die("安装失败：%s" % clear_noise((r.stderr or r.stdout or ""))[:300])
    say("已安装：%s" % ", ".join(changed))

    # 重启（仅 .py 变化）+ 健康检查
    if py_changed:
        r = ssh_run(host, "sudo systemctl restart notesbot.service && "
                          "for i in $(seq 1 15); do sleep 1; "
                          "c=$(curl -s -o /dev/null -w '%%{http_code}' %s/health || true); "
                          "[ \"$c\" = \"200\" ] && break; done; echo HEALTH=$c; systemctl is-active notesbot.service"
                    % BASE)
        say(clear_noise(r.stdout or r.stderr or "").strip())
        if "HEALTH=200" not in (r.stdout or ""):
            _rollback(host, backup)
            die("重启后 health 未通过，已自动回滚", 4)
    else:
        say("只有静态文件变化，不需要重启")

    # 路由不能被弄成 404 / 5xx
    r = ssh_run(host, "for p in %s; do printf '%%s ' \"$p\"; curl -s -o /dev/null -w '%%{http_code}\\n' --max-time 6 %s$p; done"
                % (" ".join(ROUTES), BASE))
    bad = []
    for ln in (r.stdout or "").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[1].isdigit() and (parts[1] in ("404", "500", "502", "503")):
            bad.append(ln.strip())
    if bad:
        _rollback(host, backup)
        die("路由异常（%s），已自动回滚" % "; ".join(bad), 4)
    say("路由检查：%d 个已知页面均正常" % len(ROUTES))

    # 日志
    r = ssh_run(host, "sudo journalctl -u notesbot.service --since '2 min ago' --no-pager "
                      "| grep -ciE 'traceback|error' || true")
    nerr = 0
    for ln in reversed((r.stdout or "").splitlines()):
        if ln.strip().isdigit():
            nerr = int(ln.strip())
            break
    if nerr > 0:
        r2 = ssh_run(host, "sudo journalctl -u notesbot.service --since '2 min ago' --no-pager "
                           "| grep -iE 'traceback|error' | tail -8")
        say("日志告警（%d 行）：\n%s" % (nerr, clear_noise(r2.stdout or "").strip()))
        if not FORCE:
            _rollback(host, backup)
            die("服务日志出现异常，已自动回滚（确认无害后可用 --force 跳过）", 4)
    else:
        say("日志检查：0 条 error/traceback")

    # 清理临时目录
    ssh_run(host, "rm -rf %s" % shlex.quote(tmpd))

    # 服务器 server 分支提交
    short = git(["rev-parse", "--short", "HEAD"]).stdout.strip()
    cmsg = "%s（main %s）" % (msg.splitlines()[0][:120], short)
    files_arg = " ".join(shlex.quote(f) for f in changed)
    r = ssh_run(host, "cd %s && sudo -u notesbot git add -- %s && "
                      "if sudo -u notesbot git diff --cached --quiet; then echo NOTHING_TO_COMMIT; "
                      "else sudo -u notesbot git commit -m %s >/dev/null && echo COMMITTED; fi"
                % (APP_DIR, files_arg, shlex.quote(cmsg)))
    if "COMMITTED" in (r.stdout or ""):
        say("server 分支已提交：%s" % cmsg)
        ok = False
        for _ in range(3):
            rp = ssh_run(host, "cd %s && sudo -u notesbot git push origin server 2>&1 | tail -2" % APP_DIR)
            if rp.returncode == 0:
                ok = True
                break
            time.sleep(2)
        say("server 分支推送：%s" % ("成功" if ok else "失败（已提交，稍后手动 git push origin server）"))
        if not ok:
            return 5
    elif "NOTHING_TO_COMMIT" in (r.stdout or ""):
        say("server 分支无需提交（服务器文件与已有提交一致）")
    else:
        say("server 分支提交告警：%s" % clear_noise((r.stderr or r.stdout or ""))[:300])
        return 5
    return 0


def _rollback(host, backup):
    say("正在回滚：%s" % backup)
    r = ssh_run(host, "sudo tar -xzf %s -C /srv/app/notesbot && sudo systemctl restart notesbot.service && "
                      "sleep 3 && curl -s -o /dev/null -w 'HEALTH=%%{http_code}\\n' %s/health"
                % (backup, BASE), timeout=300)
    say(clear_noise(r.stdout or r.stderr or "").strip())


# ---------------- 主流程 ----------------

def main():
    global FORCE
    ap = argparse.ArgumentParser(description="一键发布：提交本地改动 → 推送 → 部署")
    ap.add_argument("-m", "--message", default="", help="提交信息（建议传，会同步给 server 分支）")
    ap.add_argument("--host", default="", help="服务器地址")
    ap.add_argument("--dry-run", action="store_true", help="只检查并打印计划，不做任何改动")
    ap.add_argument("--no-deploy", action="store_true", help="只提交和推送 GitHub，不部署")
    ap.add_argument("--force", action="store_true", help="跳过视频队列 / 日志告警等软检查")
    args = ap.parse_args()
    FORCE = args.force

    if shutil_which_git() is None:
        die("找不到 git")

    say("== 1. 本地改动 ==")
    ahead = check_remote_sync()
    paths, temps = worktree_changes()
    for t in temps:
        say("  跳过临时文件（不会提交）：%s" % t)
    if paths:
        say("  待提交 %d 个文件：" % len(paths))
        for p in paths[:30]:
            say("    " + p)
        if len(paths) > 30:
            say("    …还有 %d 个" % (len(paths) - 30))
    elif ahead:
        say("  工作区干净，但有 %d 个未推送的本地提交" % len(ahead))
    else:
        say("  工作区干净且与 origin/main 一致，没有需要发布的内容")
        return 0

    say("\n== 2. preflight ==")
    ok, out = run_preflight()
    last = [l for l in out.splitlines() if l.strip()]
    if not ok:
        say(out)
        die("preflight 未通过，停止发布")
    say("  通过" + ("（含 import 扩行放行）" if "放行" in out else ""))

    msg = args.message.strip()
    if not msg:
        names = ", ".join(Path(p).name for p in paths[:4]) + ("…" if len(paths) > 4 else "")
        msg = ("chore: 发布本地改动（%s）" % names) if paths else "chore: 发布已有本地提交"

    host = ""
    if not args.no_deploy:
        host = resolve_host(args)
        if not host:
            die("没找到服务器地址：用 --host、NOTESBOT_HOST 或仓库根 .publish.json 指定")

    if args.dry_run:
        say("\n== [dry-run] 计划 ==")
        if paths:
            say("  将提交：git add %s && git commit -m %s" % (" ".join(paths[:5]), json.dumps(msg, ensure_ascii=False)))
        else:
            say("  无新改动，直接推送已有提交")
        say("  将推送：origin main")
        if not args.no_deploy:
            cands = candidate_files()
            srv_md5, srv_files = server_state(host, cands)
            changed = [f for f in cands if md5_file(ROOT / f) != srv_md5.get(f)]
            extra = [f for f in srv_files if f not in set(cands)]
            say("  服务器：%s" % host)
            say("  将部署 %d 个文件：%s" % (len(changed), ", ".join(changed) or "（无，服务器已最新）"))
            if extra:
                say("  服务器上有本地没有的文件（不会动）：%s" % ", ".join(extra))
            if changed:
                say("  视频队列进行中：%d" % video_queue_busy(host))
        say("  (dry-run 结束，未做任何修改)")
        return 0

    # 3+4. commit / push
    say("\n== 3. 提交并推送 ==")
    if paths:
        git(["add", "--"] + paths, check=True)
        r = git(["commit", "-m", msg])
        if r.returncode != 0:
            die("git commit 失败：%s" % ((r.stdout or "") + (r.stderr or ""))[:300])
        say("  已提交：%s" % git(["log", "--oneline", "-1"]).stdout.strip())
    ok, pout = push_branch("main")
    if not ok:
        die("git push origin main 失败：%s" % pout.strip()[:300])
    say("  已推送 origin/main")
    short = git(["rev-parse", "--short", "HEAD"]).stdout.strip()

    # 5~8. 部署
    if args.no_deploy:
        say("\n== 完成（--no-deploy：只提交和推送，不部署）==")
        return 0

    cands = candidate_files()
    srv_md5, srv_files = server_state(host, cands)
    changed = [f for f in cands if md5_file(ROOT / f) != srv_md5.get(f)]
    extra = [f for f in srv_files if f not in set(cands)]
    if extra:
        say("\n提示：服务器上有本地没有的文件（保持原样）：%s" % ", ".join(extra))
    if not changed:
        say("\n== 服务器代码与本地一致，无需部署 ==")
        say("完成：main=%s（已推送）" % short)
        return 0
    rc = deploy(host, msg, changed, time.strftime("%Y%m%d-%H%M%S"))
    if rc == 0:
        say("\n== 完成：main=%s 已推送，服务器已部署 %d 个文件 ==" % (short, len(changed)))
    return rc


def shutil_which_git():
    import shutil
    return shutil.which("git")


FORCE = False
if __name__ == "__main__":
    sys.exit(main())
