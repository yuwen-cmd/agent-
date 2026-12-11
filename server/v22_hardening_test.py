#!/usr/bin/env python3
"""v2.2 单机加固验收：6 项新断言（历史归档 / 证据 / recent_done / 重开留底 / 投影隔离 / 脱敏）。

用法：python v22_hardening_test.py   （exit 0 = 全绿）
全部用临时工作区（`<tmp>/<name>/.agent/state.db`），不碰真实 state.db / TASK.md。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[1]
SERVER = HERE / "server.py"
REAL_MD = WORKSPACE / "TASK.md"
FAILS: list[str] = []
SECRET = "sk-test1234567890abcdef"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  → ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILS.append(f"{name}: {detail}")


class Runner:
    """在某个临时工作区里跑 CLI（cwd 固定为该工作区，路径按工作区根解析）。"""

    def __init__(self, ws: Path):
        self.ws = ws
        (ws / ".agent").mkdir(parents=True, exist_ok=True)
        self.db = ws / ".agent" / "state.db"
        self.env = dict(os.environ, AGENT_STATE_DB=str(self.db), PYTHONIOENCODING="utf-8",
                        AGENT_NO_GLOBAL="1")
        self.env.pop("AGENT_SESSION_ID", None)
        self.env.pop("AGENT_TASK_MD", None)          # 故意不设，验证 db 路径推导

    def run(self, *args: str):
        p = subprocess.run([sys.executable, str(SERVER), "--cli", *args],
                           capture_output=True, cwd=str(self.ws), env=self.env, timeout=120)
        out = p.stdout.decode("utf-8", "replace").strip()
        return p.returncode, (json.loads(out) if out else None), out

    def sql(self, q: str, args: tuple = ()):
        con = sqlite3.connect(str(self.db), timeout=5.0)
        try:
            return con.execute(q, args).fetchall()
        finally:
            con.close()


def main() -> int:
    tmp = Path(tempfile.gettempdir()) / f"ws-v22-{os.getpid()}-{int(time.time())}"
    tmp.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    ws = tmp / f"v22-{stamp}"
    r = Runner(ws)
    print(f"\n{'=' * 76}\nv2.2 单机加固验收 · {ws.name}\n{'=' * 76}")

    print("\n[A] complete --evidence 落库 + 进入 recent_done")
    r.run("claim", "--task-id", "done-1", "--title", "做完了", "--session", "s-a",
          "--files", "x/y.py")
    code, obj, _ = r.run("complete", "--task-id", "done-1", "--session", "s-a",
                         "--summary", "改完并验证", "--evidence", "pytest 152 PASS")
    ev = r.sql("SELECT evidence FROM tasks WHERE id='done-1'")[0][0]
    check("complete_evidence_persisted", code == 0 and ev == "pytest 152 PASS", f"exit={code} ev={ev!r}")
    st = r.run("state")[1]
    rd = st.get("recent_done") or []
    check("evidence 出现在 recent_done", any(d["id"] == "done-1" and d["evidence"] == "pytest 152 PASS"
                                              for d in rd), json.dumps(rd, ensure_ascii=False)[:160])
    check("recent_done 条目字段完整",
          all(set(d) == {"id", "title", "summary", "evidence", "updated_at"} for d in rd), str(rd)[:160])
    long_ev = r.run("complete", "--task-id", "done-1", "--session", "s-a", "--force",
                    "--evidence", "x" * 501)
    check("evidence 超 500 字被拒 exit 2", long_ev[0] == 2, f"exit={long_ev[0]}")

    print("\n[B] decision_history 保留覆盖前的完整旧值")
    big = "OLD_VALUE_" * 80                       # 800 字，远超视图 60 字截断
    r.run("decide", "--key", "k.hist", "--value", big, "--rationale", "老口径", "--session", "s-a")
    r.run("decide", "--key", "k.hist", "--value", "NEW", "--session", "s-a")
    rows = r.sql("SELECT key,value,version FROM decision_history")
    hist = [x for x in rows if x[0] == "k.hist"]
    check("decision_history_preserves_old_value",
          len(hist) == 1 and hist[0][1] == big and hist[0][2] == 1,
          f"rows={len(hist)} len={len(hist[0][1]) if hist else 0}")
    check("当前 decisions 仍是最新值 v2",
          r.sql("SELECT value,version FROM decisions WHERE key='k.hist'")[0] == ("NEW", 2))

    print("\n[C] 重开 done 任务时归档旧 summary")
    r.run("claim", "--task-id", "reopen-1", "--title", "重开用例", "--session", "s-a", "--files", "a/b.py")
    r.run("complete", "--task-id", "reopen-1", "--session", "s-a", "--summary", "第一次完工的结论")
    r.run("claim", "--task-id", "reopen-1", "--title", "重开用例2", "--session", "s-b", "--files", "a/b.py")
    evs = r.sql("SELECT summary FROM events WHERE task_id='reopen-1' ORDER BY id DESC")
    arch = [e[0] for e in evs if e[0].startswith("[REOPENED_ARCHIVE]")]
    check("reopen_archives_old_summary", bool(arch) and "第一次完工的结论" in arch[0], str(arch)[:160])
    check("重开后 live summary 已清空",
          r.sql("SELECT summary FROM tasks WHERE id='reopen-1'")[0][0] == "")

    print("\n[D] 写前脱敏（event / decide / complete）")
    r.run("event", "--task-id", "reopen-1", "--session", "s-b", "--summary", f"泄漏 {SECRET} 了")
    r.run("decide", "--key", "k.secret", "--value", f"token={SECRET}", "--session", "s-b")
    r.run("claim", "--task-id", "done-2", "--title", "脱敏用例", "--session", "s-b", "--files", "c/d.py")
    r.run("complete", "--task-id", "done-2", "--session", "s-b",
          "--summary", f"用了 {SECRET}", "--evidence", f"curl -H Authorization:{SECRET}")
    blob = json.dumps(r.sql("SELECT summary,files_changed FROM events"), ensure_ascii=False)
    blob += json.dumps(r.sql("SELECT value,rationale FROM decisions"), ensure_ascii=False)
    blob += json.dumps(r.sql("SELECT summary,evidence FROM tasks"), ensure_ascii=False)
    dataset = (r.ws / "TASK.md").read_text(encoding="utf-8")
    check("secret_redaction_before_write",
          SECRET not in blob and "[REDACTED]" in blob and SECRET not in dataset,
          f"db_leak={SECRET in blob} md_leak={SECRET in dataset}")

    print("\n[E] 隔离库不覆写真实 ROOT/TASK.md")
    before_hash = hashlib.sha256(REAL_MD.read_bytes()).hexdigest() if REAL_MD.exists() else ""
    before_mtime = REAL_MD.stat().st_mtime_ns if REAL_MD.exists() else 0
    ws2 = tmp / f"iso-{stamp}"
    r2 = Runner(ws2)                       # 独立临时工作区，未设 AGENT_TASK_MD
    r2.run("claim", "--task-id", "iso-1", "--title", "隔离", "--session", "s-x", "--files", "i/j.py")
    after_hash = hashlib.sha256(REAL_MD.read_bytes()).hexdigest() if REAL_MD.exists() else ""
    after_mtime = REAL_MD.stat().st_mtime_ns if REAL_MD.exists() else 0
    check("isolated_db_does_not_overwrite_root_md",
          before_hash == after_hash and before_mtime == after_mtime,
          f"hash_same={before_hash == after_hash} mtime_same={before_mtime == after_mtime}")
    check("投影落在隔离工作区自己身上",
          (ws2 / "TASK.md").exists() and "[iso-1]" in (ws2 / "TASK.md").read_text(encoding="utf-8"),
          str(ws2 / "TASK.md"))

    print("\n[F] 重负载下 recent_done 存在且整包 ≤ 2048 B")
    for i in range(8):
        r.run("claim", "--task-id", f"load-{i}", "--title", "重负载任务" * 5, "--session", "s-load",
              "--files", f"pkg{i}/mod_{i}.py", "--next-step", "继续推进下一步工作内容")
    for i in range(10):
        r.run("decide", "--key", f"load.k{i}", "--value", "取值" * 20, "--rationale", "理由" * 10,
              "--session", "s-load")
    for i in range(6):
        r.run("event", "--task-id", "load-0", "--session", "s-load", "--summary", f"事件{i}：" + "细节" * 20)
    st2 = r.run("state", "--limit-events", "3")[1]
    raw = json.dumps(st2, ensure_ascii=False, separators=(",", ":"))
    check("state_includes_recent_done_under_2kb",
          len(raw.encode("utf-8")) <= 2048 and "recent_done" in st2,
          f"{len(raw.encode('utf-8'))} B, keys={sorted(st2.keys())}")
    check("触发裁剪时 budget_trimmed=True", st2["meta"].get("budget_trimmed") is True, str(st2["meta"])[:160])

    print("\n[G] 决策冷热分级 pin/unpin 生命周期（v2.2.1）")
    r3 = Runner(tmp / f"pin-{stamp}")
    r3.run("decide", "--key", "k.pin", "--value", "热值", "--session", "s-pin")
    code, un, _ = r3.run("decide", "--key", "k.pin", "--unpin", "--session", "s-pin")
    check("decision_pin_unpin_lifecycle", code == 0 and un["decision"]["pinned"] == 0,
          f"exit={code} {str(un)[:120]}")
    check("unpin 不改 value/version",
          un["decision"]["value"] == "热值" and un["decision"]["version"] == 1, str(un["decision"]))
    st_pin = r3.run("state")[1]
    check("冷决策退出 state.decisions 且计入 unpinned_decisions",
          st_pin["decisions"] == [] and st_pin["meta"]["unpinned_decisions"] == 1, str(st_pin)[:160])
    s_pin = r3.run("search", "--query", "k.pin")[1]
    check("冷决策仍可 search 捞回", any(d["key"] == "k.pin" for d in s_pin["decisions"]),
          str(s_pin)[:160])
    code, rp, _ = r3.run("decide", "--key", "k.pin", "--pin", "--session", "s-pin")
    st_back = r3.run("state")[1]
    check("重新 pin 后回到 state.decisions",
          code == 0 and any(d["key"] == "k.pin" for d in st_back["decisions"])
          and st_back["meta"]["unpinned_decisions"] == 0, str(st_back)[:160])
    check("unpin 不写 decision_history（不归档、不增版本）",
          len(r3.sql("SELECT * FROM decision_history WHERE key='k.pin'")) == 0)
    code, nf, _ = r3.run("decide", "--key", "k.ghost", "--unpin", "--session", "s-pin")
    check("对不存在的 key 切冷热 -> exit 3", code == 3 and nf["reason"] == "not_found", f"exit={code}")

    print("\n[H] 真实数据密度：4 冷 + 5 热 + blocked + 2 done → recent_done 不被挤空")
    r4 = Runner(tmp / f"load-{stamp}")
    for i in range(5):
        r4.run("decide", "--key", f"hot.{i}", "--value", "取值" * 20, "--session", "s-l")
    for i in range(4):
        r4.run("decide", "--key", f"cold.{i}", "--value", "取值" * 20, "--session", "s-l")
        r4.run("decide", "--key", f"cold.{i}", "--unpin", "--session", "s-l")
    r4.run("claim", "--task-id", "blk", "--title", "被阻塞的活", "--session", "s-l", "--files", "b/x.py")
    r4.run("complete", "--task-id", "blk", "--session", "s-l", "--status", "blocked",
           "--summary", "卡在数据上")
    for i in (1, 2):
        r4.run("claim", "--task-id", f"dn{i}", "--title", f"完工{i}", "--session", "s-l",
               "--files", f"d{i}/y.py")
        r4.run("complete", "--task-id", f"dn{i}", "--session", "s-l",
               "--summary", f"结论{i}", "--evidence", f"pytest {i}00 PASS")
    st_h = r4.run("state", "--limit-events", "3")[1]
    raw_h = json.dumps(st_h, ensure_ascii=False, separators=(",", ":"))
    check("real_load_with_unpinned_preserves_recent_done",
          len(st_h.get("recent_done") or []) >= 1 and len(raw_h.encode("utf-8")) <= 2048,
          f"recent_done={len(st_h.get('recent_done') or [])} bytes={len(raw_h.encode('utf-8'))}")
    check("9 条决策里恰好 5 热 4 冷",
          len(st_h["decisions"]) == 5 and st_h["meta"]["unpinned_decisions"] == 4,
          f"hot={len(st_h['decisions'])} cold={st_h['meta'].get('unpinned_decisions')}")
    check("blocked 任务仍在（未被 recent_done 挤掉）",
          any(t["status"] == "blocked" for t in st_h["tasks"]), str(st_h["tasks"])[:160])

    print(f"\n{'=' * 76}")
    if FAILS:
        print(f"FAILED · {len(FAILS)} 项：")
        for f in FAILS:
            print(f"  - {f}")
    else:
        print("ALL PASS · 历史归档 / 证据 / recent_done / 重开留底 / 投影隔离 / 脱敏")
    print(f"{'=' * 76}\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
