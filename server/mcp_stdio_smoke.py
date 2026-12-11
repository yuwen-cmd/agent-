#!/usr/bin/env python3
"""MCP 协议冒烟：真的把 server.py 当子进程拉起来，走 stdio 握手 + 调 4 个工具。

验证的是"客户端视角能用"，而不是"函数能跑"——协议帧、握手版本、tools/list
schema、错误封装（isError）任何一环坏了，真实 MCP 客户端就连不上。

用法：
    python mcp_stdio_smoke.py
退出码 0 = 通过。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"
TIMEOUT = 40.0
FAILS: list[str] = []


def _journal_mode(db: Path) -> str:
    """状态视图不再暴露 journal_mode，测试直接查库确认 WAL。"""
    con = sqlite3.connect(str(db), timeout=5.0)
    try:
        return str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        con.close()


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  → ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILS.append(f"{name}: {detail}")


class Client:
    """极简 MCP stdio 客户端：一行一条 JSON-RPC，仅用标准库。"""

    def __init__(self, db: Path, *, cwd: Path | None = None,
                 env_updates: dict | None = None, drop_env: tuple = ()):
        env = dict(os.environ, AGENT_STATE_DB=str(db), PYTHONIOENCODING="utf-8",
                   AGENT_TASK_MD=str(db.with_suffix(".TASK.md")), AGENT_NO_GLOBAL="1")
        for key in drop_env:
            env.pop(key, None)
        if env_updates:
            env.update(env_updates)
        self.proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(cwd or HERE), env=env, bufsize=0,
        )
        self._id = 0
        self._kill = threading.Timer(TIMEOUT, self._on_timeout)
        self._kill.daemon = True
        self._kill.start()

    def _on_timeout(self) -> None:
        try:
            self.proc.kill()
        except Exception:  # noqa: BLE001
            pass

    def _send(self, payload: dict) -> None:
        self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _recv(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read().decode("utf-8", "replace")[-600:]
            raise RuntimeError(f"服务端没有响应就退出了；stderr:\n{err}")
        return json.loads(line.decode("utf-8"))

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        reply = self._recv()
        if "error" in reply:
            raise RuntimeError(f"{method} 返回协议错误：{reply['error']}")
        return reply["result"]

    def notify(self, method: str, params: dict | None = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def call(self, name: str, arguments: dict) -> tuple[dict, bool]:
        res = self.request("tools/call", {"name": name, "arguments": arguments})
        text = res["content"][0]["text"]
        return json.loads(text), bool(res.get("isError"))

    def close(self) -> None:
        self._kill.cancel()
        try:
            self.proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


def main() -> int:
    tmp = Path(tempfile.gettempdir()) / f"ws-mcp-{os.getpid()}-{time.time_ns() % 10 ** 9}"
    tmp.mkdir(parents=True, exist_ok=True)
    db = tmp / f"mcp-smoke-{int(time.time())}.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)

    print(f"\n{'=' * 72}\nMCP stdio 冒烟 · {db.name}\n{'=' * 72}")
    cli = Client(db)
    try:
        print("\n[1] 握手")
        init = cli.request("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "stdio-smoke", "version": "0.1"},
        })
        check("协议版本被接受", init["protocolVersion"] == "2025-06-18", init.get("protocolVersion"))
        check("声明 tools 能力", "tools" in init.get("capabilities", {}))
        check("serverInfo 正确", init["serverInfo"]["name"] == "workspace-state")
        cli.notify("notifications/initialized")

        print("\n[2] tools/list")
        tools = cli.request("tools/list")["tools"]
        names = [t["name"] for t in tools]
        check("9 个工具齐全（4 基础 + 决策 + 检索 + 废弃 + 会话 + 建库）",
              names == ["get_workspace_state", "claim_task", "append_event", "complete_task",
                        "set_decision", "search_memory", "deprecate_record",
                        "resume_session", "init_workspace"],
              str(names))
        check("每个工具都有 inputSchema", all("inputSchema" in t for t in tools))
        check("required 字段声明正确",
              tools[1]["inputSchema"]["required"] == ["task_id", "title", "session_id"],
              str(tools[1]["inputSchema"].get("required")))
        check("description 不为空", all(t.get("description") for t in tools))

        print("\n[3] get_workspace_state（空库）")
        st, err = cli.call("get_workspace_state", {"limit_events": 5})
        check("返回 ok", st.get("ok") is True and not err)
        check("空库 tasks 为空", st["tasks"] == [])
        check("meta 不再带 journal_mode / db",
              "journal_mode" not in st["meta"] and "db" not in st["meta"], str(st["meta"]))
        check("WAL 已开（库级）", _journal_mode(db) == "wal", _journal_mode(db))

        print("\n[4] claim_task + 冲突")
        r1, e1 = cli.call("claim_task", {"task_id": "mcp-1", "title": "改推理服务",
                                         "session_id": "s-A",
                                         "locked_files": ["ml/serve.py", "ml\\fabric\\decision.py"]})
        check("首次 claim 成功", r1.get("ok") is True and not e1, str(r1)[:160])
        check("路径已归一化为 POSIX", r1["task"]["locked_files"] == ["ml/serve.py", "ml/fabric/decision.py"],
              str(r1["task"]["locked_files"]))
        hint = r1.get("active_locks_hint")
        check("跳过 resume 的 MCP 写入带活跃锁提示",
              isinstance(hint, dict) and any(t.get("id") == "mcp-1" for t in hint.get("tasks", [])),
              str(hint)[:200])
        r2, e2 = cli.call("claim_task", {"task_id": "mcp-1", "title": "抢", "session_id": "s-B",
                                         "locked_files": ["ml/serve.py"]})
        check("跨会话抢占被拒且 isError=true", r2.get("ok") is False and e2 is True, str(r2)[:160])
        check("拒绝原因可读", r2.get("reason") == "locked_by_other_session", r2.get("reason"))
        r3, _ = cli.call("claim_task", {"task_id": "mcp-2", "title": "别的活", "session_id": "s-B",
                                        "locked_files": ["ml/serve.py"]})
        check("文件冲突被拒", r3.get("ok") is False and r3.get("reason") == "file_conflict")
        r4, _ = cli.call("claim_task", {"task_id": "mcp-2", "title": "别的活", "session_id": "s-B",
                                        "locked_files": ["ml/tools/smoke_serve.py"]})
        check("不冲突的文件可以拿到", r4.get("ok") is True)

        print("\n[5] append_event")
        ev, _ = cli.call("append_event", {"session_id": "s-A", "task_id": "mcp-1",
                                          "summary": "改完 serve.py 的族级分支，待跑 7 条冒烟",
                                          "files_changed": ["ml/serve.py"]})
        check("事件写入成功", ev.get("ok") is True and isinstance(ev.get("event_id"), int), str(ev)[:160])
        long_sum, e_long = cli.call("append_event", {"session_id": "s-A", "task_id": "mcp-1",
                                                     "summary": "字" * 101})
        check("超 100 字被拒且 isError=true", long_sum.get("ok") is False and e_long is True)
        check("拒绝理由说明超长", long_sum.get("reason") == "invalid_argument"
              and "101" in long_sum.get("message", ""), str(long_sum)[:160])

        print("\n[6] complete_task 解锁")
        done, _ = cli.call("complete_task", {"task_id": "mcp-1", "session_id": "s-A",
                                             "summary": "服务端切换完成，冒烟 7/7"})
        check("完成成功", done.get("ok") is True and done["task"]["status"] == "done")
        check("锁已释放", done["released_files"] == ["ml/serve.py", "ml/fabric/decision.py"],
              str(done.get("released_files")))
        after, _ = cli.call("claim_task", {"task_id": "mcp-3", "title": "接手", "session_id": "s-B",
                                           "locked_files": ["ml/serve.py"]})
        check("释放后 s-B 能拿到", after.get("ok") is True, str(after)[:160])

        print("\n[7] 状态视图与错误封装")
        st2, _ = cli.call("get_workspace_state", {"limit_events": 2})
        check("done 任务不在 active 列表", all(t["id"] != "mcp-1" for t in st2["tasks"]))
        check("视图无顶层 locks[]，锁信息在 tasks[].locked_files",
              "locks" not in st2 and any(t["locked_files"] for t in st2["tasks"]))
        check("tasks 带 lease_left_m 整数",
              all(isinstance(t.get("lease_left_m"), int) for t in st2["tasks"]))
        check("事件倒序且限 2 条", len(st2["events"]) == 2 and
              st2["events"][0]["id"] > st2["events"][1]["id"])
        check("状态视图体积可控（<2KB）", len(json.dumps(st2, ensure_ascii=False)) < 2048,
              f"{len(json.dumps(st2, ensure_ascii=False))} 字节")
        bad, e_bad = cli.call("claim_task", {"task_id": "", "title": "t", "session_id": "s"})
        check("非法参数返回 isError 而非协议错误", e_bad is True and bad.get("reason") == "invalid_argument",
              str(bad)[:120])

        print("\n[8] 决策账本（第 2 层）")
        d1, _ = cli.call("set_decision", {"key": "model.backbone", "value": "dinov2_vitb14@224",
                                          "rationale": "同域 0.7803 胜出", "session_id": "s-A"})
        check("首次写入 version=1", d1.get("ok") is True and d1["decision"]["version"] == 1, str(d1)[:160])
        d2, _ = cli.call("set_decision", {"key": "model.backbone", "value": "dinov2_vitb14@224",
                                          "rationale": "补：ONNX 346MB", "session_id": "s-B"})
        check("同 key 覆盖后 version=2", d2["decision"]["version"] == 2, str(d2)[:160])
        check("保留最新 rationale", d2["decision"]["rationale"] == "补：ONNX 346MB")
        st3, _ = cli.call("get_workspace_state", {"limit_events": 3})
        check("状态视图带 decisions", any(d["key"] == "model.backbone" for d in st3["decisions"]))

        print("\n[9] 情景检索（第 3 层 FTS）")
        hit, _ = cli.call("search_memory", {"query": "dinov2", "limit": 5})
        check("命中决策", any(d["key"] == "model.backbone" for d in hit["decisions"]), str(hit)[:160])
        check("命中事件", hit["counts"]["events"] >= 1, str(hit["counts"]))
        check("走 FTS 路径", hit.get("mode") == "fts", str(hit.get("mode")))
        weird, e_weird = cli.call("search_memory", {"query": 'dinov2 " (', "limit": 5})
        check("特殊字符查询不报错（不抛协议错误）", e_weird is False, str(weird)[:160])

        print("\n[10] 逻辑废弃（deprecated）")
        dep, _ = cli.call("deprecate_record", {"type": "decide", "id": "model.backbone",
                                               "reason": "v2 方案已替代"})
        check("deprecate 成功且移出热桶",
              dep.get("ok") is True and dep.get("pinned") == 0 and "deprecated" in dep.get("tags", []),
              str(dep)[:200])
        live, _ = cli.call("search_memory", {"query": "dinov2", "limit": 5})
        check("默认 search 排除废弃记录",
              all(d.get("key") != "model.backbone" for d in live.get("decisions", [])),
              str(live.get("decisions"))[:200])
        incl, _ = cli.call("search_memory", {"query": "dinov2", "limit": 5,
                                             "include_deprecated": True})
        values = [d.get("value", "") for d in incl.get("decisions", [])]
        check("include_deprecated 可召回",
              any(v.startswith("[") and "dinov2" in v for v in values), str(values)[:200])
        check("检索摘要带 [YYYY-MM-DD] 日期前缀",
              any(len(v) > 12 and v[0] == "[" and v[5] == "-" and v[8] == "-" for v in values),
              str(values)[:200])

        print("\n[11] resume_session 闭环")
        rs, ers = cli.call("resume_session", {"harness": "mcp-test", "no_create_local": True})
        check("resume_session 返回快照且带 harness 前缀",
              rs.get("ok") is True and str(rs.get("session_id", "")).startswith("mcp-test:"),
              str(rs)[:200])
        after, _ = cli.call("claim_task", {"task_id": "mcp-after-resume",
                                           "title": "resume 后写入",
                                           "session_id": rs["session_id"]})
        check("resume 后写入不再附 active_locks_hint",
              after.get("ok") is True and "active_locks_hint" not in after,
              str(after)[:200])

        print("\n[12] init_workspace（第 9 工具）")
        init_root = tmp / "init-ws"
        init_root.mkdir(parents=True, exist_ok=True)
        init_home = init_root / "home"
        init_home.mkdir(parents=True, exist_ok=True)
        cli2 = Client(init_root / "nested" / ".agent" / "state.db",
                      cwd=init_root,
                      env_updates={"AGENT_GLOBAL_DB": str(init_home / ".agent" / "global.db")},
                      drop_env=("AGENT_NO_GLOBAL",))
        try:
            fresh, _ = cli2.call("init_workspace", {"here": True})
            check("init_workspace 建局部库并返回 mcp: session",
                  fresh.get("ok") is True and not fresh.get("already_exists")
                  and str(fresh.get("session_id", "")).startswith("mcp:"),
                  str(fresh)[:200])
            check("init_workspace 返回 cli_prefix",
                  isinstance(fresh.get("cli_prefix"), str) and fresh["cli_prefix"] != "",
                  str(fresh.get("cli_prefix")))
            check("init_workspace 自动懒建全局库",
                  (init_home / ".agent" / "global.db").exists())
            claim1, _ = cli2.call("claim_task", {
                "task_id": "init-ws-1", "title": "建库后领取",
                "session_id": fresh["session_id"]})
            check("新建库同会话写入不附 active_locks_hint",
                  claim1.get("ok") is True and "active_locks_hint" not in claim1,
                  str(claim1)[:200])
            reused, _ = cli2.call("init_workspace", {"here": True})
            check("老库 init_workspace 幂等返回 already_exists",
                  reused.get("ok") is True and reused.get("already_exists") is True,
                  str(reused)[:200])
            claim2, _ = cli2.call("claim_task", {
                "task_id": "init-ws-2", "title": "老库提醒",
                "session_id": reused["session_id"]})
            hint = claim2.get("active_locks_hint")
            check("复用老库不自动对齐，仍返回活跃锁提醒",
                  isinstance(hint, dict)
                  and any(t.get("id") == "init-ws-1" for t in hint.get("tasks", [])),
                  str(hint)[:200])
        finally:
            cli2.close()
    finally:
        cli.close()

    print(f"\n{'=' * 72}")
    if FAILS:
        print(f"FAILED · {len(FAILS)} 项：")
        for f in FAILS:
            print(f"  - {f}")
    else:
        print("ALL PASS · stdio 握手 / 9 工具 / 冲突阻断 / 解锁 / 决策 / 检索 / 废弃 / 会话对齐 / 建库 / 错误封装 均正常")
    print(f"{'=' * 72}\n")
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
