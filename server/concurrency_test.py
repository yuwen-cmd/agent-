#!/usr/bin/env python3
"""并发验收测试：多进程真并发打同一个 state.db。

覆盖四件事（工单要求的三条 + 一条边界）：
    A 同一 task 被 8 个进程同时 claim   → 恰好 1 个成功，7 个 locked_by_other_session
    B 8 个不同 task 抢同一个文件          → 恰好 1 个成功，其余 file_conflict
    C 8 进程 × 5 次 append_event 并发写   → 40 条事件全部落库、无 database is locked
    D complete_task 释放锁                → 别的会话能立刻抢到同一文件
    E 边界：目录锁 ml/scripts 与文件锁 ml/scripts/x.py 视为冲突

用法：
    python concurrency_test.py            # 自动建临时库，跑完即删
    python concurrency_test.py --keep     # 保留临时库以便用 sqlite3 手工复查

退出码 0 = 全部通过。
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKERS = 8
EVENTS_PER_WORKER = 5
ENV_DB = "AGENT_STATE_DB"
# 沙箱里 mkdtemp 的 0700 DACL 写不进去，改用系统临时目录下的普通目录
TMP_ROOT = Path(tempfile.gettempdir()) / f"ws-conc-{os.getpid()}-{time.time_ns() % 10 ** 9}"

C_OK, C_BAD, C_DIM = "\033[32m", "\033[31m", "\033[2m"
C_OFF = "\033[0m"
if not sys.stdout.isatty() or os.name == "nt":
    C_OK = C_BAD = C_DIM = C_OFF = ""     # Windows 控制台重定向时不留转义串

FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  → ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILS.append(f"{name}: {detail}")


# ---------------------------------------------------------------------------
# 子进程侧
# ---------------------------------------------------------------------------
def _worker(kind: str, payload: dict, start_at: float, out_file: str) -> None:
    """沙箱禁命名管道：进程间不传 Queue/Pipe，结果各写各的文件。

    用"绝对时间闸门"代替 Event：所有子进程启动后一起等到 start_at 再动手，
    这样写锁争用是真实的，且不依赖任何 IPC 内核对象。
    """
    sys.path.insert(0, str(HERE))
    import server  # noqa: E402  （子进程各自 import，连接不共享）

    fn = {
        "claim": server.claim_task,
        "append": server.append_event,
        "complete": server.complete_task,
        "state": server.get_workspace_state,
    }[kind]
    while True:
        left = start_at - time.time()
        if left <= 0:
            break
        time.sleep(min(left, 0.02))
    try:
        record = {"ok": True, "result": fn(**payload)}
    except BaseException as exc:  # noqa: BLE001
        record = {"ok": False, "exc": f"{type(exc).__name__}: {exc}"}
    Path(out_file).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


def run_parallel(kind: str, payloads: list[dict], wait_s: float = 120.0) -> list[dict]:
    """同一瞬间放行 N 个进程，制造最大写锁争用。"""
    ctx = mp.get_context("spawn")
    run_dir = TMP_ROOT / f"run-{os.getpid()}-{len(payloads)}-{time.time_ns() % 10 ** 9}"
    run_dir.mkdir(parents=True, exist_ok=True)
    start_at = time.time() + 1.2
    procs, files = [], []
    for i, p in enumerate(payloads):
        f = run_dir / f"{i}.json"
        files.append(f)
        procs.append(ctx.Process(target=_worker, args=(kind, p, start_at, str(f))))

    for p in procs:
        p.start()
    deadline = time.time() + wait_s
    while time.time() < deadline and not all(f.exists() for f in files):
        time.sleep(0.02)
    for p in procs:
        p.join(timeout=30)

    out = []
    for i, f in enumerate(files):
        if f.exists():
            try:
                out.append(json.loads(f.read_text(encoding="utf-8")))
            except json.JSONDecodeError as exc:
                out.append({"ok": False, "exc": f"bad json from worker {i}: {exc}"})
        else:
            out.append({"ok": False, "exc": f"worker {i} 未产出结果（exit={procs[i].exitcode}）"})
    return out


def results(batch: list[dict]) -> tuple[list[dict], list[str]]:
    good, errs = [], []
    for x in batch:
        if not x.get("ok"):
            errs.append(x.get("exc", "unknown"))
        else:
            good.append(x["result"])
    return good, errs


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv: list[str]) -> int:
    keep = "--keep" in argv
    tmp = TMP_ROOT
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / f"ct-{int(time.time())}.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    os.environ[ENV_DB] = str(db)
    os.environ["AGENT_NO_GLOBAL"] = "1"          # 并发验收只看局部库，隔离用户家目录
    # TASK.md 也指到临时目录：否则派生逻辑会把工作区真实的 TASK.md 冲掉（v2.0 联调踩过）
    os.environ["AGENT_TASK_MD"] = str(tmp / f"{db.stem}.TASK.md")

    sys.path.insert(0, str(HERE))
    import server

    server.init_db()
    t0 = time.time()
    print(f"\n{'=' * 78}\n并发验收 · {db.name} · {WORKERS} 进程 / 每进程 {EVENTS_PER_WORKER} 写\n{'=' * 78}")

    # --- A 同一任务同时 claim ------------------------------------------------
    print("\n[A] 8 进程同时 claim 同一 task（同文件）")
    batch = run_parallel("claim", [
        {"task_id": "race-task", "title": "抢同一个任务", "session_id": f"s{i}",
         "locked_files": ["ml/serve.py"]} for i in range(WORKERS)
    ])
    good, errs = results(batch)
    wins = [r for r in good if r.get("ok")]
    losers = [r for r in good if not r.get("ok")]
    check("无异常抛出", not errs, "; ".join(errs[:3]))
    check("恰好 1 个成功", len(wins) == 1, f"成功 {len(wins)} 个")
    check("失败原因均为 locked_by_other_session",
          all(r.get("reason") == "locked_by_other_session" for r in losers),
          json.dumps([r.get("reason") for r in losers], ensure_ascii=False))
    check("冲突回包含持有人", all(r.get("holder", {}).get("task_id") == "race-task" for r in losers))
    owner = wins[0]["task"]["owner_session"] if wins else None
    print(f"  {C_DIM}winner={owner}{C_OFF}")

    # --- B 不同任务抢同一文件 ------------------------------------------------
    print(f"\n[B] {WORKERS} 个不同 task 抢同一文件 ml/config/settings.yaml")
    batch = run_parallel("claim", [
        {"task_id": f"file-race-{i}", "title": f"抢文件 {i}", "session_id": f"s{i}",
         "locked_files": ["ml/config/settings.yaml"]} for i in range(WORKERS)
    ])
    good, errs = results(batch)
    wins = [r for r in good if r.get("ok")]
    losers = [r for r in good if not r.get("ok")]
    check("无异常抛出", not errs, "; ".join(errs[:3]))
    check("恰好 1 个成功", len(wins) == 1, f"成功 {len(wins)} 个")
    check("失败原因均为 file_conflict",
          all(r.get("reason") == "file_conflict" for r in losers),
          json.dumps([r.get("reason") for r in losers], ensure_ascii=False))
    holders = {c["task_id"] for r in losers for c in r.get("conflicts", [])}
    check("冲突详情指向同一持有任务", len(holders) == 1, f"持有者 {holders}")

    # --- C 并发 append_event -------------------------------------------------
    print(f"\n[C] {WORKERS} 进程 × {EVENTS_PER_WORKER} 次 append_event 并发写")
    payloads = []
    for w in range(WORKERS):
        for n in range(EVENTS_PER_WORKER):
            payloads.append({"session_id": f"w{w}", "task_id": "race-task",
                             "summary": f"进程{w} 第{n}条进度", "files_changed": [f"ml/f{w}_{n}.py"]})
    batch = run_parallel("append", payloads)
    good, errs = results(batch)
    ok_events = [r for r in good if r.get("ok")]
    check("无异常抛出（无 database is locked）", not errs, "; ".join(errs[:3]))
    check(f"{len(payloads)} 条事件全部写入", len(ok_events) == len(payloads),
          f"成功 {len(ok_events)}/{len(payloads)}")
    ids = [r["event_id"] for r in ok_events]
    check("event id 唯一无重号", len(set(ids)) == len(ids), f"重复 {len(ids) - len(set(ids))} 个")

    con = sqlite3.connect(str(db), timeout=5.0)
    ev_total = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    journal = con.execute("PRAGMA journal_mode").fetchone()[0]
    con.close()
    check("库里确实有 40 条事件", ev_total == len(payloads), f"查到 {ev_total} 条")
    st = server.get_workspace_state(limit_events=5)
    check("视图只取最近 5 条（不随库膨胀）", len(st["events"]) == 5, f"返回 {len(st['events'])} 条")
    check("事件按新→旧排列", all(st["events"][i]["id"] > st["events"][i + 1]["id"]
                                  for i in range(len(st["events"]) - 1)))
    check("append 刷新了 task.updated_at", any(t["id"] == "race-task" for t in st["tasks"]))

    # --- D complete_task 解锁 -------------------------------------------------
    print("\n[D] complete_task 释放锁 → 其他会话可立刻抢同一文件")
    done = server.complete_task("race-task", owner or "s0", "并发测试收尾", "done")
    check("complete 成功", done.get("ok") is True, json.dumps(done, ensure_ascii=False)[:160])
    check("返回释放的文件", done.get("released_files") == ["ml/serve.py"],
          str(done.get("released_files")))
    check("任务状态为 done", done.get("task", {}).get("status") == "done")
    check("locked_files 已清空", done.get("task", {}).get("locked_files") == [])

    again = server.claim_task("after-release", "接手续作", "s-new", ["ml/serve.py"])
    check("释放后其他会话 claim 成功", again.get("ok") is True,
          json.dumps(again, ensure_ascii=False)[:160])

    # 但 file 锁已被 after-release 持有，第三人应被拒
    third = server.claim_task("third", "第三人", "s-third", ["ml/serve.py"])
    check("第三人仍被拒（锁已转移给新持有者）", third.get("ok") is False and
          third.get("reason") == "file_conflict")

    st = server.get_workspace_state(limit_events=3)
    check("done 任务不再出现在 active 列表", all(t["id"] != "race-task" for t in st["tasks"]))
    check("limit_events 生效", len(st["events"]) == 3, f"返回 {len(st['events'])} 条")
    check("journal_mode=WAL（库级）", str(journal).lower() == "wal", str(journal))

    # --- E 父子路径冲突边界 ---------------------------------------------------
    print("\n[E] 路径重叠边界（目录锁 vs 文件锁）")
    d = server.claim_task("dir-lock", "锁整个脚本目录", "s-dir", ["ml/scripts"])
    check("目录锁 claim 成功", d.get("ok") is True)
    c1 = server.claim_task("child-file", "锁目录内文件", "s-x", ["ml/scripts/probe.py"])
    check("子路径被目录锁拦截", c1.get("ok") is False and c1.get("reason") == "file_conflict")
    c2 = server.claim_task("sibling-file", "锁同名前缀但不同目录", "s-y", ["ml/scripts_old/x.py"])
    check("前缀相似但非父子目录 → 放行", c2.get("ok") is True,
          json.dumps(c2, ensure_ascii=False)[:160])
    c3 = server.claim_task("case-insensitive", "大小写不同", "s-z", ["ML/SCRIPTS/A.PY"])
    check("Windows 口径大小写不敏感 → 冲突", c3.get("ok") is False)
    bad = server.claim_task("x", "t", "s-z", ["ml/../ml/serve.py"])
    check("`..` 归一化后不能绕锁（ml/../ml/serve.py 视为 ml/serve.py）",
          bad.get("ok") is False and bad.get("reason") == "file_conflict",
          json.dumps(bad, ensure_ascii=False)[:200])
    try:                                   # 库函数对非法入参抛 InputError，协议层转成 isError 结果
        esc = server.claim_task("esc", "t", "s-z", ["../outside.py"])
        esc_rejected = esc.get("ok") is False and esc.get("reason") == "invalid_argument"
    except server.InputError:
        esc_rejected = True
    check("跳出工作区的路径被拒（InputError）", esc_rejected)

    # --- F 惰性租约回收 -------------------------------------------------------
    print("\n[F] 惰性租约回收（不启后台进程）")
    lease = server.claim_task("lease-1", "会崩溃的任务", "s-crash", ["ml/lease.py"], ttl_minutes=1)
    check("claim 写入 expires_at", lease.get("ok") is True and lease["task"]["expires_at"],
          str(lease)[:160])

    con = sqlite3.connect(str(db), timeout=5.0, isolation_level=None)   # 模拟会话崩溃：租约已过期
    con.execute("UPDATE tasks SET expires_at='2000-01-01T00:00:00Z' WHERE id='lease-1'")
    con.close()

    st = server.get_workspace_state(limit_events=0)
    lz = next((x for x in st["tasks"] if x["id"] == "lease-1"), None)
    check("过期租约被回收为 blocked", lz is not None and lz["status"] == "blocked", str(lz)[:160])
    check("回收后释放 locked_files", lz is not None and lz["locked_files"] == [],
          str(lz and lz["locked_files"]))
    check("summary 末尾追加 [lease_expired]",
          lz is not None and lz["summary"].endswith("[lease_expired]"), (lz or {}).get("summary", ""))
    check("meta.lease_reaped 有记录", st["meta"]["lease_reaped"] >= 1, str(st["meta"].get("lease_reaped")))
    check("回收后 owner 已清空（不被死会话占着）", lz is not None and lz["owner_session"] is None)
    check("过期释放的文件可被新会话立刻接管",
          server.claim_task("lease-2", "接管", "s-new2", ["ml/lease.py"]).get("ok") is True)

    r3 = server.claim_task("lease-3", "续租测试", "s-alive", ["ml/lease2.py"], ttl_minutes=1)
    before = r3["task"]["expires_at"]
    ev = server.append_event("s-alive", "lease-3", "还在干")
    check("append_event 隐式续租", bool(ev.get("lease_renewed_to")) and
          ev["lease_renewed_to"] > before, f"{before} → {ev.get('lease_renewed_to')}")

    # --- G 决策账本 + 情景检索 ------------------------------------------------
    print("\n[G] 决策账本（版本递增）与 FTS 检索")
    d1 = server.set_decision("eval.metric", "macro-F1", "论文口径", "s-a")
    d2 = server.set_decision("eval.metric", "macro-F1（五类）", "补全口径", "s-b")
    check("首次写入 version=1", d1["decision"]["version"] == 1, str(d1["decision"]))
    check("覆盖后 version=2", d2["decision"]["version"] == 2, str(d2["decision"]))
    check("updated_by 跟随最后写者", d2["decision"]["updated_by"] == "s-b")
    check("决策同时留事件", d2.get("event_id") is not None)

    hit = server.search_memory("macro-F1")
    check("检索命中决策", any(d["key"] == "eval.metric" for d in hit["decisions"]), str(hit)[:160])
    check("检索命中 [DECISION] 事件", hit["counts"]["events"] >= 1, str(hit["counts"]))
    weird = server.search_memory('macro " ( -F1')
    check("特殊字符查询自动降级不报错", weird.get("ok") is True and weird.get("mode") in ("fts", "like"),
          str(weird)[:160])

    # --- H 旧库自动迁移 -------------------------------------------------------
    print("\n[H] 旧库（无 expires_at / 无 decisions / 无 FTS）自动迁移")
    old = tmp / f"old-{int(time.time())}.db"
    c = sqlite3.connect(str(old), isolation_level=None)
    c.executescript("""
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'todo', owner_session TEXT,
          locked_files TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL DEFAULT '',
          updated_at TEXT NOT NULL);
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
          task_id TEXT, summary TEXT NOT NULL, files_changed TEXT NOT NULL DEFAULT '[]',
          created_at TEXT NOT NULL);
    """)
    c.execute("INSERT INTO tasks(id,title,status,owner_session,locked_files,summary,updated_at) "
              "VALUES('old-1','老任务','in_progress','s-old','[\"ml/old.py\"]','老摘要','2026-12-01T00:00:00Z')")
    c.execute("INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
              "VALUES('s-old','old-1','旧库事件：改过 ONNX 导出','[]','2026-12-01T00:00:00Z')")
    c.close()

    server.init_db(old)
    oc = sqlite3.connect(str(old), timeout=5.0)
    oc.row_factory = sqlite3.Row
    cols = {r["name"] for r in oc.execute("PRAGMA table_info(tasks)")}
    check("补出增量列 expires_at/next_step", {"expires_at", "next_step"} <= cols, str(sorted(cols)))
    check("建出 decisions 表", oc.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()[0] == 1)
    check("建出 events_fts", oc.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='events_fts'").fetchone()[0] >= 1)
    check("老数据未丢", oc.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1)
    oc.close()

    backdated = server.search_memory("ONNX", db=old)
    check("老事件已回填进 FTS（可检索）", backdated["counts"]["events"] == 1, str(backdated["counts"]))
    old_state = server.get_workspace_state(limit_events=1, db=old)
    check("老任务可正常读出（无租约 → 不会被误回收）",
          any(t["id"] == "old-1" for t in old_state["tasks"]), str(old_state["tasks"])[:160])
    check("迁移幂等（再跑一次不报错）", server.init_db(old) == old)

    # --- I 体积预算 + TASK.md 派生 ----------------------------------------
    print("\n[I] 2KB 硬预算与 TASK.md 单向派生")
    md_path = Path(os.environ["AGENT_TASK_MD"])
    for i in range(8):
        server.claim_task(f"bud-{i}", "长标题" * 8, "s-bud",
                          [f"ml/dir{i}/file_{j}.py" for j in range(3)],
                          90, "下一步：跑完整回归并回填表格数据")
    for i in range(10):
        server.set_decision(f"k{i}", "值" * 30, "理由" * 15, "s-bud")
    for i in range(10):
        server.append_event("s-bud", "bud-0", f"进度事件{i}：" + "细节" * 20)

    st = server.get_workspace_state(10)
    raw = server.dumps(st)
    check("压缩 JSON ≤ 2048 字节（硬预算）", len(raw.encode("utf-8")) <= 2048,
          f"{len(raw.encode('utf-8'))} B")
    check("触发裁剪时 meta.budget_trimmed=True", st["meta"].get("budget_trimmed") is True,
          str(st["meta"])[:160])
    check("视图不再有顶层 locks[]", "locks" not in st)
    check("meta 不再带 journal_mode / db", "journal_mode" not in st["meta"] and "db" not in st["meta"])
    check("tasks[].lease_left_m 是整数", all(isinstance(t.get("lease_left_m"), int) for t in st["tasks"]))
    check("decisions 只剩 key/value/version(/rationale)",
          all(set(d) <= {"key", "value", "version", "rationale"} and {"key", "value", "version"} <= set(d)
              for d in st["decisions"]))
    check("events 不再带 files_changed", all("files_changed" not in e for e in st["events"]))

    md = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
    check("TASK.md 已生成", bool(md))
    check("带 AUTO-GENERATED 头", md.startswith("<!-- AUTO-GENERATED FROM .agent/state.db"))
    check("含 Goal / Active / Decisions / Events 四段",
          all(h in md for h in ("## Goal", "## Active Tasks", "## Decisions", "## Recent Events")))
    check("写入了任务 id 与 owner", "[bud-0]" in md and "s-bud" in md, md[:200])
    check("租约只写静态截止时间（until HH:MMZ）", "until `" in md and "剩余" not in md)
    check("项目目标写入 Goal 段", "V2 收口" in md or "未设置" in md, md[:200])

    done0 = server.complete_task("bud-1", "s-bud", "收尾")
    after_md = md_path.read_text(encoding="utf-8")
    check("complete 后 TASK.md 的 Active 段不再列该任务",
          done0.get("ok") is True and "- **[bud-1]**" not in after_md, after_md[:200])

    # md 写失败：把派生路径指到一个目录，open(...,"w") 必然 OSError
    bad_dir = tmp / "md_is_dir"
    bad_dir.mkdir(exist_ok=True)
    os.environ["AGENT_TASK_MD"] = str(bad_dir)
    res = server.claim_task("md-fail", "写 md 会失败", "s-bud", ["ml/mdfail.py"])
    check("md 写失败不否决业务（ok=True 且带 md_warning）",
          res.get("ok") is True and bool(res.get("md_warning")), str(res)[:200])
    con2 = sqlite3.connect(str(db), timeout=5.0)
    persisted = con2.execute("SELECT COUNT(*) FROM tasks WHERE id='md-fail'").fetchone()[0]
    con2.close()
    check("业务数据仍已落库", persisted == 1)
    os.environ["AGENT_TASK_MD"] = str(md_path)

    # --- 汇总 ---------------------------------------------------------------
    elapsed = time.time() - t0
    print(f"\n{'=' * 78}")
    if FAILS:
        print(f"{C_BAD}FAILED{C_OFF} · {len(FAILS)} 项不通过：")
        for f in FAILS:
            print(f"  - {f}")
    else:
        print(f"{C_OK}ALL PASS{C_OFF} · 用时 {elapsed:.2f}s · 库 {db}")
    print(f"{'=' * 78}\n")

    if not keep:
        for suffix in ("", "-wal", "-shm"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        shutil.rmtree(tmp / "orphan", ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
