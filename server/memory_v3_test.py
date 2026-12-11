#!/usr/bin/env python3
"""v3.x 双层记忆验收（v3.3 重建版）。

覆盖：旧库迁移 / trigram 检索 / 指纹门禁与标签路由 / 分桶预算 / promote /
作用域 / resume 信封 / 标签治理 / --tag / 全局回退 / 覆写回显 / init /
全局懒建与内核防漂移 / 工作区归并 / 备份 / 损坏降级 / 畸形 git /
废弃边界 / gitignore 边界 / init 当轮激活与危险目录拦截。

用法：
    python memory_v3_test.py
退出码 0 = 全部通过。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"
ROOT = Path(tempfile.gettempdir()) / f"ws-v3-{os.getpid()}-{time.time_ns() % 10 ** 9}"
ROOT.mkdir(parents=True, exist_ok=True)
FAILS: list[str] = []

OLD_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE tasks(
    id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'todo', owner_session TEXT,
    locked_files TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL);
CREATE TABLE decisions(
    key TEXT PRIMARY KEY, value TEXT, rationale TEXT, updated_by TEXT,
    updated_at TEXT, version INTEGER DEFAULT 1, pinned INTEGER DEFAULT 1);
CREATE TABLE events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
    task_id TEXT, summary TEXT NOT NULL, files_changed TEXT, created_at TEXT NOT NULL);
"""


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  → ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILS.append(f"{name}: {detail}")


def new_dir(name: str) -> Path:
    p = ROOT / name
    p.mkdir(parents=True, exist_ok=True)
    return p


class Runner:
    def __init__(self, name: str, *, global_db: Path | None = None):
        self.ws = new_dir(name)
        (self.ws / ".agent").mkdir(parents=True, exist_ok=True)
        self.db = self.ws / ".agent" / "state.db"
        self.global_db = global_db or (ROOT / f"home-{name}" / ".agent" / "global.db")
        self.home = self.global_db.parent.parent
        self.home.mkdir(parents=True, exist_ok=True)
        self.env = dict(
            os.environ,
            AGENT_STATE_DB=str(self.db),
            AGENT_GLOBAL_DB=str(self.global_db),
            USERPROFILE=str(self.home),
            PYTHONIOENCODING="utf-8",
        )
        for key in ("AGENT_SESSION_ID", "AGENT_NO_GLOBAL"):
            self.env.pop(key, None)

    def run(self, *args: str):
        p = subprocess.run(
            [sys.executable, str(SERVER), "--cli", *args],
            capture_output=True, cwd=str(self.ws), env=self.env, timeout=120,
        )
        out = p.stdout.decode("utf-8", "replace").strip()
        try:
            obj = json.loads(out) if out else None
        except json.JSONDecodeError:
            obj = None
        return p.returncode, obj, out, p.stderr.decode("utf-8", "replace").strip()

    def sql(self, q: str, args: tuple = ()):
        con = sqlite3.connect(str(self.db), timeout=5.0)
        try:
            return con.execute(q, args).fetchall()
        finally:
            con.close()

    def global_sql(self, q: str, args: tuple = ()):
        con = sqlite3.connect(str(self.global_db), timeout=5.0)
        try:
            return con.execute(q, args).fetchall()
        finally:
            con.close()


class Shell:
    """不预设 AGENT_STATE_DB：用于验证 cwd 归并、家目录边界和危险目录拦截。"""

    def __init__(self, cwd: Path, home: Path):
        self.cwd = Path(cwd)
        self.home = Path(home)
        self.env = dict(
            os.environ,
            USERPROFILE=str(self.home),
            AGENT_GLOBAL_DB=str(self.home / ".agent" / "global.db"),
            PYTHONIOENCODING="utf-8",
        )
        for key in ("AGENT_STATE_DB", "STATE_DB", "AGENT_SESSION_ID",
                    "AGENT_NO_GLOBAL", "AGENT_TASK_MD"):
            self.env.pop(key, None)

    def run(self, *args: str):
        p = subprocess.run(
            [sys.executable, str(SERVER), "--cli", *args],
            capture_output=True, cwd=str(self.cwd), env=self.env, timeout=120,
        )
        out = p.stdout.decode("utf-8", "replace").strip()
        try:
            obj = json.loads(out) if out else None
        except json.JSONDecodeError:
            obj = None
        return p.returncode, obj, out, p.stderr.decode("utf-8", "replace").strip()


def dump_size(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_migration() -> None:
    print("\n[A] 旧库无损迁移（tags + trigram）")
    r = Runner("migrate")
    r.db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(r.db))
    con.executescript(OLD_SCHEMA)
    con.execute(
        "INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
        "VALUES('s-old','t-old','旧版 ONNX 导出验证','[]','2026-01-01T00:00:00Z')")
    con.execute(
        "INSERT INTO decisions(key,value,rationale,updated_by,updated_at,version,pinned) "
        "VALUES('old.k','老决策值29','旧理由','s-old','2026-01-01T00:00:00Z',2,1)")
    con.commit()
    con.close()

    code, res, *_ = r.run("resume")
    check("旧库 resume 成功", code == 0 and res.get("ok") is True, str(res)[:160])
    check("旧事件可被 trigram 检索",
          code == 0 and any("ONNX" in e.get("summary", "") for e in res["state"]["events"]),
          str(res["state"]["events"])[:160])
    code, sr, *_ = r.run("search", "老决策")
    check("旧决策迁移后带 tags 且可检索",
          code == 0 and any(d.get("key") == "old.k" for d in sr.get("decisions", [])),
          str(sr.get("decisions"))[:160])
    cols = r.sql("PRAGMA table_info(decisions)")
    check("decisions.tags 已补齐", any(c[1] == "tags" for c in cols))
    check("events_fts 已建立",
          r.sql("SELECT name FROM sqlite_master WHERE name='events_fts'") != [])


def test_search() -> None:
    print("\n[B] trigram / LIKE / 全局回退")
    r = Runner("search")
    r.run("init", "--local-only")
    code, d, *_ = r.run("decide", "--key", "model.zh", "--value", "中文决策值29",
                        "--session", "s-a")
    check("中文决策写入", code == 0 and d.get("ok") is True)
    code, ev, *_ = r.run("event", "--task-id", "t1",
                         "--session", "s-a", "--summary", "trigram 子串检索验证")
    check("中文事件写入", code == 0 and ev.get("ok") is True)
    code, s1, *_ = r.run("search", "中文决策")
    check("中文 FTS 命中", s1.get("mode") == "fts" and s1["counts"]["decisions"] >= 1,
          str(s1.get("mode")))
    code, s2, *_ = r.run("search", "子串检索")
    check("事件中文子串命中", any("子串检索" in e["summary"] for e in s2.get("events", [])),
          str(s2.get("events"))[:160])
    code, s3, *_ = r.run("search", "中文")
    check("2 字关键词退化 LIKE 仍命中",
          s3.get("mode") == "like" and s3["counts"]["decisions"] >= 1, str(s3.get("mode")))
    code, miss, *_ = r.run("search", "完全不存在的词xyz")
    check("无命中返回空结果", miss.get("counts", {}).get("decisions") == 0)

    g = Runner("search-global")
    g.run("init", "--local-only")
    g.run("decide", "--global", "--key", "global.only", "--value", "全局独有值",
          "--session", "s-g", "--tags", "general")
    code, fb, *_ = g.run("search", "全局独有值")
    check("局部 0 命中回退全局",
          any(d.get("key") == "global.only" for d in fb.get("decisions", [])),
          str(fb.get("decisions"))[:160])


def test_gates_and_routing() -> None:
    print("\n[C] 工程指纹门禁 + 标签路由")
    home = new_dir("gate-home")
    setup = new_dir("gate-home/setup")
    g = Shell(setup, home)
    g.run("init", "--local-only")
    g.run("decide", "--global", "--key", "rule.general", "--value", "通用规矩",
          "--tags", "general", "--session", "s-g")
    g.run("decide", "--global", "--key", "rule.python", "--value", "Python 规矩",
          "--tags", "python", "--session", "s-g")
    g.run("decide", "--global", "--key", "rule.node", "--value", "Node 规矩",
          "--tags", "node", "--session", "s-g")

    pure = new_dir("gate-pure")
    code, res, *_ = Shell(pure, home).run("resume", "--no-create-local")
    keys = [d["key"] for d in (res.get("global") or {}).get("decisions", [])]
    check("纯空目录只加载 general", code == 0 and "rule.general" in keys, str(keys))
    check("纯空目录不加载 python/node", "rule.python" not in keys and "rule.node" not in keys,
          str(keys))

    py = new_dir("gate-python")
    (py / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    code, res2, *_ = Shell(py, home).run("resume")
    keys2 = [d["key"] for d in (res2.get("global") or {}).get("decisions", [])]
    check("Python 工程加载 python + general",
          "rule.python" in keys2 and "rule.general" in keys2, str(keys2))
    check("Python 工程不加载 node", "rule.node" not in keys2, str(keys2))
    check("detected_tags 含 python", "python" in res2["tags"]["detected"],
          str(res2.get("tags")))

    ng = new_dir("gate-no-global")
    (ng / ".agent").mkdir(parents=True, exist_ok=True)
    (ng / ".agent" / "no-global").write_text("", encoding="utf-8")
    code, res3, *_ = Shell(ng, home).run("resume")
    check("no-global 时全局段为空", code == 0 and res3.get("global") is None,
          str(res3.get("global"))[:120])


def test_budget() -> None:
    print("\n[D] 512 + 1536 分桶预算")
    r = Runner("budget")
    r.run("init")
    r.run("decide", "--global", "--key", "g.rule", "--value", "全局规则",
          "--session", "s-b", "--tags", "general")
    for i in range(18):
        r.run("decide", "--key", f"hot.{i}", "--value", "本地热决策" + "长" * 40,
              "--session", "s-b")
    code, res, *_ = r.run("resume")
    budget = res.get("budget") or {}
    check("预算上限 2048", budget.get("limit") == 2048, str(budget))
    check("有全局时局部分桶 ≤1536", budget.get("local_bytes", 9999) <= 1536,
          str(budget.get("local_bytes")))
    check("全局分桶 ≤512", budget.get("global_bytes", 9999) <= 512,
          str(budget.get("global_bytes")))
    check("总字节 ≤2048", budget.get("total_bytes", 9999) <= 2048,
          str(budget.get("total_bytes")))
    check("budget 行格式稳定", str(res.get("budget_line", "")).startswith("budget: "),
          str(res.get("budget_line")))
    check("state 内嵌体积 <2048", dump_size(res["state"]) < 2048,
          str(dump_size(res["state"])))


def test_promote() -> None:
    print("\n[E] promote 脱敏升格")
    r = Runner("promote")
    r.run("init", "--local-only")
    SECRET = "sk-abcdefghijklmnop1234"
    code, ev, *_ = r.run("event", "--task-id", "p1",
                         "--session", "s-p", "--summary", f"正常事件 {SECRET}")
    check("本地事件写入", code == 0 and ev.get("ok") is True)
    eid = ev["event_id"]
    code, pr, *_ = r.run("promote", "--type", "event", "--id", str(eid))
    check("事件升格成功", code == 0 and pr.get("ok") is True, str(pr)[:160])
    rows = r.global_sql("SELECT summary FROM events")
    check("升格后敏感串被脱敏",
          rows and SECRET not in rows[0][0], str(rows)[:160])

    r.run("decide", "--key", "promo.k", "--value", "可升格决策", "--session", "s-p",
          "--tags", "python,node")
    code, pd, *_ = r.run("promote", "--type", "decide", "--id", "promo.k")
    check("决策升格成功", code == 0 and pd.get("ok") is True)
    drows = r.global_sql("SELECT value, pinned FROM decisions WHERE key='promo.k'")
    check("升格决策默认冷（pinned=0）", drows and drows[0][1] == 0, str(drows))
    r.run("promote", "--type", "decide", "--id", "promo.k", "--pin")
    (r.ws / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    code, gr, *_ = r.run("resume", "--ensure-global")
    check("升格规则进入全局段",
          any(d["key"] == "promo.k" for d in (gr.get("global") or {}).get("decisions", [])),
          str((gr.get("global") or {}).get("decisions"))[:160])


def test_scope_guard() -> None:
    print("\n[F] 作用域边界 + 全局内核")
    r = Runner("scope")
    r.run("init")
    for cmd in (("claim", "--task-id", "g1", "--title", "x", "--session", "s-x"),
                ("complete", "--task-id", "g1", "--session", "s-x")):
        code, obj, *_ = r.run(*cmd, "--global")
        check(f"{cmd[0]} --global 被拒", code == 2 and obj.get("ok") is False,
              f"{code} {str(obj)[:120]}")
    code, dec, *_ = r.run("decide", "--global", "--key", "env.kernel", "--value", "全局库可用",
                          "--session", "s-x", "--tags", "general")
    check("decide --global 成功", code == 0 and dec.get("ok") is True)
    kernel = r.home / ".agent" / "server.py"
    check("全局内核已部署 3.3.0",
          kernel.exists() and 'SERVER_VERSION = "3.3.0"' in kernel.read_text(encoding="utf-8")[:512])


def test_envelope() -> None:
    print("\n[G] resume 信封 / 空态存根")
    r = Runner("envelope")
    r.run("init", "--local-only")
    code, res, *_ = r.run("resume")
    check("空库 managed_empty", res.get("managed_empty") is True, str(res)[:160])
    check("空库 stub_line 单行且 ≤120 B",
          str(res.get("stub_line", "")).startswith("managed_empty:")
          and len(res["stub_line"].encode("utf-8")) <= 120, str(res.get("stub_line")))
    check("空库 local_empty", res.get("local_empty") is True)

    fresh = new_dir("envelope-fresh")
    home = new_dir("envelope-home")
    code, ro, *_ = Shell(fresh, home).run("resume", "--no-create-local")
    check("未纳管严格只读", code == 0 and ro.get("local_empty") is True
          and ro.get("managed_empty") is False and not (fresh / ".agent").exists(),
          str(ro)[:160])
    code, ro2, *_ = Shell(fresh, home).run("resume", "--ensure-global", "--no-create-local")
    check("ensure-global 懒建全局库", (home / ".agent" / "global.db").exists())
    check("未纳管+全局有规则仍 0 本地建库",
          not (fresh / ".agent" / "state.db").exists())


def test_tag_governance() -> None:
    print("\n[H] 标签治理")
    r = Runner("tags")
    r.run("init", "--local-only")
    code, ok, *_ = r.run("decide", "--key", "tag8", "--value", "八标签",
                         "--session", "s-t", "--tags", "node,pnpm,python,windows,dsh,"
                         "claude-code,codex,cursor")
    check("8 个用户标签可写", code == 0 and ok.get("ok") is True, str(ok)[:160])
    code, bad, *_ = r.run("decide", "--key", "tag9", "--value", "九标签",
                          "--session", "s-t", "--tags", "node,pnpm,python,windows,dsh,"
                          "claude-code,codex,cursor,general")
    check("第 9 个用户标签被上限截断（保留 8 个）",
          code == 0 and len(bad.get("decision", {}).get("tags", [])) == 8,
          str(bad.get("decision", {}).get("tags")))
    code, unk, *_ = r.run("event", "--session", "s-t",
                          "--summary", "未知标签事件", "--tags", "made-up-tag")
    check("未知标签返回 warnings",
          code == 0 and any("unknown" in str(w) for w in (unk.get("warnings") or [])),
          str(unk.get("warnings")))


def test_init_local() -> None:
    print("\n[I] init 预建 / TASK.md 延迟 / gitignore / 危险目录")
    r = Runner("init-local")
    (r.ws / ".git").mkdir()
    code, res, *_ = r.run("init")
    check("init 首次 already_exists=false", code == 0 and res.get("already_exists") is False)
    check("init 不生成 TASK.md", not (r.ws / "TASK.md").exists())
    gi = r.ws / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.exists() else ""
    check(".gitignore 含 .agent/ 与 TASK.md",
          ".agent/" in text.splitlines() and "TASK.md" in text.splitlines(), text)
    code, again, *_ = r.run("init")
    check("init 幂等 already_exists=true", code == 0 and again.get("already_exists") is True)
    code, local, *_ = r.run("init", "--local-only")
    check("--local-only 不建全局库", local.get("global_auto_init") is False,
          str(local)[:120])

    r2 = Runner("init-activate")
    code, act, *_ = r2.run("init", "--harness", "dsh")
    check("init --harness 当轮签发 dsh: session",
          code == 0 and str(act.get("session_id", "")).startswith("dsh:"), str(act)[:160])
    check("无 s.cmd 时 cli_prefix 用内核绝对路径",
          "server.py" in str(act.get("cli_prefix", "")) and "--cli" in str(act.get("cli_prefix", "")),
          str(act.get("cli_prefix")))
    code, dec, *_ = r2.run("decide", "--key", "activate.k", "--value", "当轮生效",
                           "--session", act["session_id"])
    check("当轮 session 直接 decide 成功", code == 0 and dec.get("ok") is True)
    check("首次写入生成 TASK.md", (r2.ws / "TASK.md").exists())

    r3 = Runner("init-s-cmd")
    (r3.ws / "s.cmd").write_text("@echo off\r\n", encoding="utf-8")
    code, sc, *_ = r3.run("init", "--harness", "dsh")
    check("有 s.cmd 时 cli_prefix= .\\s.cmd",
          code == 0 and sc.get("cli_prefix") == ".\\s.cmd", str(sc.get("cli_prefix")))

    home = new_dir("unsafe-home")
    code, hu, *_ = Shell(home, home).run("init")
    check("家目录 init 拒绝 exit 2",
          code == 2 and hu.get("error") == "refuse_unsafe_root"
          and not (home / ".agent").exists(), str(hu)[:200])
    disk_root = Path(os.path.abspath(os.sep))
    code, dr, *_ = Shell(disk_root, home).run("init")
    check("磁盘根 init 拒绝 exit 2",
          code == 2 and dr.get("error") == "refuse_unsafe_root", str(dr)[:200])


def test_kernel_guard() -> None:
    print("\n[J] 全局内核版本防漂移 + 自愈")
    home = new_dir("kernel-home")
    ws = new_dir("kernel-ws")
    sh = Shell(ws, home)
    sh.run("init")
    kernel = home / ".agent" / "server.py"
    check("init 部署 3.3.0 内核",
          kernel.exists() and 'SERVER_VERSION = "3.3.0"' in kernel.read_text(encoding="utf-8")[:512])
    kernel.write_text('#!/usr/bin/env python3\nSERVER_VERSION = "3.0.0"\n', encoding="utf-8")
    sh.run("init")
    head = kernel.read_text(encoding="utf-8")[:512]
    check("旧版内核被 ensure_global 升级",
          'SERVER_VERSION = "3.3.0"' in head, head[:120])
    kernel.write_text('#!/usr/bin/env python3\nSERVER_VERSION = "4.0.0"\n', encoding="utf-8")
    sh.run("init")
    check("高版本内核不被降级",
          'SERVER_VERSION = "4.0.0"' in kernel.read_text(encoding="utf-8")[:512])
    kernel.write_bytes(b"not a python script")
    sh.run("init")
    check("损坏内核被重写修复",
          'SERVER_VERSION = "3.3.0"' in kernel.read_text(encoding="utf-8")[:512])


def test_workspace_merge() -> None:
    print("\n[K] 祖先 / git / worktree 归并")
    home = new_dir("merge-home")
    root = new_dir("merge-root")
    top = root / "repo"
    top.mkdir(parents=True, exist_ok=True)
    (top / ".agent").mkdir(parents=True, exist_ok=True)
    Shell(top, home).run("init", "--local-only")
    sub = top / "pkg" / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    code, res, *_ = Shell(sub, home).run("init")
    check("祖先库已存在时幂等复用",
          code == 0 and res.get("already_exists") is True
          and Path(res["workspace_root"]).resolve() == top.resolve(), str(res)[:200])
    code, here, *_ = Shell(sub, home).run("init", "--here")
    check("--here 独立建库",
          code == 0 and Path(here["workspace_root"]).resolve() == sub.resolve()
          and (sub / ".agent" / "state.db").exists())
    code, rr, *_ = Shell(sub, home).run("resume")
    check("resume 归并到本地新建库", Path(rr["workspace_root"]).resolve() == sub.resolve(),
          str(rr.get("workspace_root")))

    wt = root / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    gitdir = top / ".git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True, exist_ok=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    code, wr, *_ = Shell(wt, home).run("resume")
    check("Worktree 归并到主仓", Path(wr["workspace_root"]).resolve() == top.resolve(),
          str(wr.get("workspace_root")))
    check("Worktree resolved_from=worktree", wr.get("resolved_from") == "worktree",
          str(wr.get("resolved_from")))

    bad = root / "bad"
    bad.mkdir(parents=True, exist_ok=True)
    (bad / ".git").write_text("not a gitdir pointer\n", encoding="utf-8")
    code, br, *_ = Shell(bad, home).run("resume")
    check("畸形 .git 回退 start_dir", Path(br["workspace_root"]).resolve() == bad.resolve(),
          str(br.get("workspace_root")))

    hsub = home / "random" / "sub"
    hsub.mkdir(parents=True, exist_ok=True)
    code, hr, *_ = Shell(hsub, home).run("resume", "--no-create-local")
    check("家目录内普通子目录不作为工作区根",
          Path(hr["workspace_root"]).resolve() == hsub.resolve(), str(hr.get("workspace_root")))


def test_backup() -> None:
    print("\n[L] 热备份 + 负向")
    r = Runner("backup")
    r.run("init", "--local-only")
    r.run("decide", "--key", "backup.k", "--value", "备份前", "--session", "s-b")
    code, b, *_ = r.run("backup")
    check("backup 成功且 integrity=ok",
          code == 0 and b.get("ok") is True and b.get("integrity") == "ok", str(b)[:200])
    check("默认落在 backups 目录", "backups" in str(b.get("backup_path", "")),
          str(b.get("backup_path")))
    code, b2, *_ = r.run("backup", "--out", str(r.ws / "explicit-backup.db"))
    check("显式 --out 成功", code == 0 and b2.get("ok") is True)
    code, miss, *_ = r.run("backup", "--global")
    check("全局库缺失时 exit 3 且不写脏文件",
          code == 3 and miss.get("reason") == "not_found"
          and not (r.home / ".agent" / "backups").exists(), str(miss)[:160])
    r.global_db.parent.mkdir(parents=True, exist_ok=True)
    r.global_db.write_bytes(b"not a sqlite db")
    code, corrupt, *_ = r.run("backup", "--global")
    check("损坏源库 backup 拒绝且零残留",
          code == 3 and corrupt.get("reason") == "source_corrupt"
          and not (r.home / ".agent" / "backups").exists(), str(corrupt)[:160])


def test_corrupt_recovery() -> None:
    print("\n[M] 损坏全局库 / 内核降级")
    r = Runner("corrupt")
    r.run("init")
    r.run("decide", "--key", "u.task", "--value", "局部仍可用", "--session", "s-u")
    r.global_db.parent.mkdir(parents=True, exist_ok=True)
    r.global_db.write_bytes(b"not a sqlite database at all")
    code, res, *_ = r.run("resume")
    check("全局库损坏时 resume 仍 exit 0", code == 0 and res.get("ok") is True)
    check("warnings 标注 global_db_corrupt",
          "global_db_corrupt" in (res.get("warnings") or []), str(res.get("warnings")))
    check("局部快照照常返回",
          any(d["key"] == "u.task" for d in res["state"]["decisions"]),
          str(res["state"]["decisions"])[:160])
    code, sr, *_ = r.run("search", "不存在的关键词xyz")
    check("search 遇损坏不崩且标注",
          code == 0 and "global_db_corrupt" in (sr.get("meta", {}).get("warnings") or []),
          str(sr.get("meta")))
    code, init2, *_ = r.run("init")
    check("损坏全局库时 init 仍 exit 0 且标注原因",
          code == 0 and init2.get("global_init_skipped") is True
          and init2.get("reason") == "global_db_corrupt", str(init2)[:200])


def test_deprecate() -> None:
    print("\n[N] deprecate 边界")
    r = Runner("deprecate")
    r.run("init", "--local-only")
    r.run("decide", "--key", "dep.k", "--value", "将废弃值29", "--session", "s-d",
          "--tags", "node,pnpm,python,windows,dsh,claude-code,codex,cursor")
    code, dep, *_ = r.run("deprecate", "--type", "decide", "--id", "dep.k")
    check("废弃成功且 pinned=0",
          code == 0 and dep.get("pinned") == 0 and dep.get("deprecated") is True)
    check("系统标签豁免 8 个上限（共 9 个）",
          len(dep.get("tags", [])) == 9 and "deprecated" in dep["tags"], str(dep.get("tags")))
    code, s1, *_ = r.run("search", "将废弃值")
    check("默认检索排除废弃决策", s1["counts"]["decisions"] == 0
          and s1["counts"]["history"] == 0, str(s1["counts"]))
    code, s2, *_ = r.run("search", "将废弃值", "--include-deprecated")
    check("--include-deprecated 可审计",
          s2["counts"]["decisions"] >= 1, str(s2["counts"]))
    code, dep2, *_ = r.run("deprecate", "--type", "decide", "--id", "dep.k")
    check("重复废弃幂等", code == 0 and dep2.get("deprecated") is True)
    code, nf, *_ = r.run("deprecate", "--type", "decide", "--id", "missing.key")
    check("不存在目标 exit 3", code == 3 and nf.get("ok") is False, str(nf)[:160])


def test_gitignore_edges() -> None:
    print("\n[O] .gitignore 编码 / 只读边界")
    r = Runner("gitignore-nl")
    gi = r.ws / ".gitignore"
    gi.write_text("dist/", encoding="utf-8")  # 无末尾换行
    code, obj, *_ = r.run("init")
    lines = gi.read_text(encoding="utf-8").splitlines()
    check("无尾换行也能正确追加", code == 0 and ".agent/" in lines and "TASK.md" in lines,
          repr(lines))

    r2 = Runner("gitignore-bom")
    (r2.ws / ".gitignore").write_text("\ufeff.agent/\n", encoding="utf-8")
    r2.run("init")
    text = (r2.ws / ".gitignore").read_text(encoding="utf-8")
    check("BOM 文件不重复追加", text.count(".agent/") == 1, repr(text))

    r3 = Runner("gitignore-ro")
    gi3 = r3.ws / ".gitignore"
    gi3.write_text("dist/\n", encoding="utf-8")
    os.chmod(gi3, 0o444)
    try:
        code, ro, *_ = r3.run("init")
        check("只读 .gitignore 不阻断建库",
              code == 0 and ro.get("gitignore_updated") is False
              and "gitignore_not_writable" in (ro.get("warnings") or []), str(ro)[:200])
    finally:
        os.chmod(gi3, 0o666)


def test_harness_session() -> None:
    print("\n[P] harness 前缀 / 显式 session")
    r = Runner("harness")
    r.run("init", "--local-only")
    code, res, *_ = r.run("resume", "--harness", "claude-code")
    check("harness 前缀 session", str(res.get("session_id", "")).startswith("claude-code:"),
          str(res.get("session_id")))
    check("harness 并入 detected_tags", "claude-code" in res["tags"]["detected"],
          str(res.get("tags")))
    code, res2, *_ = r.run("resume")
    check("无 harness 默认 cli:", str(res2.get("session_id", "")).startswith("cli:"),
          str(res2.get("session_id")))
    code, res3, *_ = r.run("resume", "--session", "explicit-sid")
    check("显式 --session 原样保留", res3.get("session_id") == "explicit-sid")


def main() -> int:
    print(f"\n{'=' * 76}\nv3.3 双层记忆验收 · {ROOT.name}\n{'=' * 76}")
    test_migration()
    test_search()
    test_gates_and_routing()
    test_budget()
    test_promote()
    test_scope_guard()
    test_envelope()
    test_tag_governance()
    test_init_local()
    test_kernel_guard()
    test_workspace_merge()
    test_backup()
    test_corrupt_recovery()
    test_deprecate()
    test_gitignore_edges()
    test_harness_session()
    print(f"\n{'=' * 76}")
    if FAILS:
        print(f"FAILED · {len(FAILS)} 项：")
        for f in FAILS:
            print(f"  - {f}")
    else:
        print("ALL PASS · 迁移 / trigram / 门禁 / 路由 / 预算 / promote / 作用域 / 信封 / "
              "标签治理 / init / 内核防漂移 / 归并 / 备份 / 降级 / 废弃 / gitignore / harness")
    print(f"{'=' * 76}\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
