#!/usr/bin/env python3
"""CLI 模式验收（v2.0 契约）：入口 `s.cmd` / 退出码 / 纯 JSON / 会话强制 / TASK.md 派生。

最容易出的错不是业务逻辑，而是：**退出码错、stdout 混进日志、中文乱码、忘了要求 --session**。
这些都会让 Agent 解析失败或悄悄用上一次性身份，所以单独一个脚本盯死。

用法：
    python cli_test.py
退出码 0 = 全部通过。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# 兼容两种落点：<ws>/.agent/mcp-state-server（旧安装）与 <repo>/server（独立仓）
WORKSPACE = HERE.parent if (HERE.parent / "s.cmd").exists() else HERE.parents[1]
SERVER = HERE / "server.py"
S_CMD = WORKSPACE / "s.cmd"
FAILS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  → ' + detail) if detail and not cond else ''}")
    if not cond:
        FAILS.append(f"{name}: {detail}")


class Cli:
    def __init__(self, db: Path, md: Path):
        self.env = dict(os.environ, AGENT_STATE_DB=str(db), PYTHONIOENCODING="utf-8",
                        AGENT_TASK_MD=str(md), AGENT_NO_GLOBAL="1")
        self.env.pop("AGENT_SESSION_ID", None)
        self.md = md

    def run(self, *args: str, expect_json: bool = True, use_cmd: bool = False):
        if use_cmd and S_CMD.exists():
            cmd = ["cmd", "/c", str(S_CMD), *args]
        else:
            cmd = [sys.executable, str(SERVER), "--cli", *args]
        p = subprocess.run(cmd, capture_output=True, cwd=str(WORKSPACE), env=self.env, timeout=90)
        out = p.stdout.decode("utf-8", "replace").strip()
        err = p.stderr.decode("utf-8", "replace").strip()
        obj = json.loads(out) if (expect_json and out) else None
        return p.returncode, obj, out, err


def main() -> int:
    # 用系统临时目录的普通目录（默认权限）：沙箱里 mkdtemp 的 0700 DACL 写不进去
    tmp = Path(tempfile.gettempdir()) / f"ws-cli-{os.getpid()}-{time.time_ns() % 10 ** 9}"
    tmp.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time())
    db = tmp / f"cli-{stamp}.db"
    md = tmp / f"cli-{stamp}.TASK.md"
    for f in (db, md):
        for suffix in ("", "-wal", "-shm"):
            Path(str(f) + suffix).unlink(missing_ok=True)
    cli = Cli(db, md)
    print(f"\n{'=' * 74}\nCLI 验收 v2.0 · {db.name}\n{'=' * 74}")

    print("\n[1] init 与「禁止隐式 PID session」")
    code, obj, out, err = cli.run("init", "--role", "ml")
    check("init exit 0", code == 0, f"exit={code} {err[:120]}")
    check("session_id 形如 s-<role>-<4hex>",
          obj["session_id"].startswith("s-ml-") and len(obj["session_id"].split("-")[-1]) == 4,
          str(obj))
    sid = obj["session_id"]

    code, obj, out, err = cli.run("claim", "--task-id", "no-session", "--title", "x",
                                  "--files", "ml/a.py")
    check("无 --session 且无环境变量 → exit 2", code == 2, f"exit={code}")
    check("提示先 init / 传 --session", "init" in obj.get("message", ""), str(obj)[:160])

    code, obj, *_ = cli.run("claim", "--task-id", "no-session", "--title", "x",
                            "--files", "ml/a.py")
    check("拒绝时 stdout 仍是合法 JSON", obj is not None and obj["ok"] is False)

    print("\n[2] claim / --files 三种写法")
    code, obj, *_ = cli.run("claim", "--task-id", "c1", "--title", "中文标题：修导出",
                            "--session", sid, "--files", "ml/a.py,ml/b.py", "ml/c.py",
                            "--next-step", "跑 smoke", "--ttl", "30")
    check("创建成功 exit 0", code == 0 and obj["action"] == "created", f"exit={code}")
    check("中文标题未乱码", obj["task"]["title"] == "中文标题：修导出", obj["task"]["title"])
    check("--files 混合写法全部解析", obj["task"]["locked_files"] == ["ml/a.py", "ml/b.py", "ml/c.py"],
          str(obj["task"]["locked_files"]))
    check("lease_left_m 是整数", isinstance(obj["task"]["lease_left_m"], int), str(obj["task"]))
    check("租约按 --ttl 写入", obj["lease"]["ttl_minutes"] == 30, str(obj.get("lease")))

    code, obj, *_ = cli.run("claim", "--task-id", "c2", "--title", "抢", "--session", "s-other",
                            "--files", "ml/a.py")
    check("文件冲突 exit 3", code == 3 and obj["reason"] == "file_conflict", f"exit={code}")

    print("\n[3] event / complete（含别名）")
    code, obj, *_ = cli.run("event", "--task-id", "c1", "--session", sid,
                            "--summary", "改完导出逻辑", "--files", "ml/a.py")
    check("事件写入 exit 0", code == 0 and isinstance(obj.get("event_id"), int), f"exit={code}")
    check("隐式续租生效", bool(obj.get("lease_renewed_to")), str(obj)[:160])

    code, obj, out, err = cli.run("event", "--task-id", "c1", "--session", sid, "--summary", "字" * 101)
    check("超长 summary exit 2", code == 2 and obj["reason"] == "invalid_argument", f"exit={code}")

    code, obj, *_ = cli.run("complete", "--task-id", "c1", "--session", sid, "--summary", "已验收")
    check("complete exit 0 且 done", code == 0 and obj["task"]["status"] == "done", f"exit={code}")
    check("释放锁", obj["released_files"] == ["ml/a.py", "ml/b.py", "ml/c.py"],
          str(obj.get("released_files")))
    check("expires_at 清空", obj["task"]["expires_at"] is None)

    code, obj, *_ = cli.run("claim", "--task-id", "c3", "--title", "别名测试", "--session", sid,
                            "--files", "ml/a.py")
    code, obj, *_ = cli.run("done", "--task-id", "c3", "--session", sid, "--summary", "用别名收尾")
    check("别名 done 可用", code == 0 and obj["action"] == "completed", f"exit={code}")

    print("\n[4] decide（含别名）/ search / sync-md")
    code, obj, *_ = cli.run("decide", "--key", "model.backbone", "--value", "dinov2_vitb14@224",
                            "--rationale", "同域 0.7803", "--session", sid)
    check("decide exit 0 version=1", code == 0 and obj["decision"]["version"] == 1, f"exit={code}")
    code, obj, *_ = cli.run("decision", "--key", "model.backbone", "--value", "dinov2_vitb14@224",
                            "--rationale", "补：ONNX 346MB", "--session", sid)
    check("别名 decision 可用且 version=2", code == 0 and obj["decision"]["version"] == 2, f"exit={code}")
    code, obj, *_ = cli.run("set-decision", "--key", "eval.metric", "--value", "macro-F1",
                            "--session", sid)
    check("别名 set-decision 可用", code == 0 and obj["decision"]["version"] == 1, f"exit={code}")

    code, obj, *_ = cli.run("search", "--query", "dinov2")
    check("search exit 0 且走 FTS", code == 0 and obj["mode"] == "fts", str(obj)[:160])

    code, obj, *_ = cli.run("sync-md")
    check("sync-md exit 0", code == 0 and obj.get("synced") is True, str(obj)[:160])
    check("TASK.md 已生成", md.exists())
    text = md.read_text(encoding="utf-8") if md.exists() else ""
    check("含 AUTO-GENERATED 头", text.startswith("<!-- AUTO-GENERATED"))
    check("决策进了 Decisions 段", "model.backbone" in text, text[:200])

    print("\n[5] state 契约与体积")
    code, obj, out, err = cli.run("state")
    check("state exit 0", code == 0)
    check("无顶层 locks[]", "locks" not in obj)
    check("meta 无 journal_mode / db",
          "journal_mode" not in obj["meta"] and "db" not in obj["meta"], str(obj["meta"]))
    check("decisions 无 updated_by", all("updated_by" not in d for d in obj["decisions"]))
    check("events 无 files_changed", all("files_changed" not in e for e in obj["events"]))
    check("默认事件条数 ≤ 3", len(obj["events"]) <= 3, str(len(obj["events"])))
    check("紧凑输出 < 2 KB", len(out.encode("utf-8")) < 2048, f"{len(out.encode('utf-8'))} B")

    code, obj, out, err = cli.run("state", "--pretty")
    check("--pretty 多行", "\n" in out and out.lstrip().startswith("{"))

    print("\n[6] resume（无状态开场：身份 + 状态，一条命令）")
    for stray in list(WORKSPACE.glob("session*.json")) + list((WORKSPACE / ".agent").glob("session*.json")) \
                 + list(HERE.glob("session*.json")):
        stray.unlink(missing_ok=True)

    code, obj, out, err = cli.run("resume", "--role", "ml")
    check("resume exit 0", code == 0, f"exit={code} {err[:120]}")
    check("session_source=minted", obj["session_source"] == "minted", str(obj)[:160])
    check("session_id 形如 s-ml-<4hex>",
          obj["session_id"].startswith("s-ml-") and len(obj["session_id"].split("-")[-1]) == 4,
          obj["session_id"])
    check("内嵌 state 体积 < 2 KB",
          len(json.dumps(obj["state"], ensure_ascii=False).encode("utf-8")) < 2048,
          f"{len(json.dumps(obj['state'], ensure_ascii=False).encode('utf-8'))} B")
    check("hint 指明必须显式带 --session", "--session" in obj["hint"], obj["hint"])
    stray_files = (list(WORKSPACE.glob("session*.json")) + list((WORKSPACE / ".agent").glob("session*.json"))
                   + list(HERE.glob("session*.json")))
    check("未创建任何 session*.json", not stray_files, str(stray_files))

    code, obj, *_ = cli.run("resume", "--role", "ml", "--session", "s-ml-9999")
    check("resume 复用显式身份", code == 0 and obj["session_source"] == "explicit"
          and obj["session_id"] == "s-ml-9999", str(obj)[:160])

    env_sid = "s-env-7777"
    p = subprocess.run([sys.executable, str(SERVER), "--cli", "resume"],
                       capture_output=True, cwd=str(WORKSPACE),
                       env=dict(cli.env, AGENT_SESSION_ID=env_sid), timeout=90)
    obj = json.loads(p.stdout.decode("utf-8", "replace"))
    check("resume 识别环境变量身份", p.returncode == 0 and obj["session_source"] == "env"
          and obj["session_id"] == env_sid, str(obj)[:160])

    print("\n[7] 参数错误、跨目录调用与 s.cmd 入口")
    code, obj, out, err = cli.run("claim", "--task-id", "x", expect_json=False)
    check("缺必填参数 exit 2", code == 2, f"exit={code}")
    check("argparse 错误不污染 stdout", out == "", out[:120])

    if S_CMD.exists():
        code, obj, out, err = cli.run("state", "--limit-events", "1", use_cmd=True)
        check("s.cmd 可调用且 UTF-8 正常", code == 0 and obj.get("ok") is True, f"exit={code} {err[:160]}")

        # 从 .agent\mcp-state-server 子目录调 ..\..\s.cmd：s.cmd 必须 pushd 到工作区根，
        # 否则 --files 的相对路径会按调用者的 CWD 归一化，锁的就不再是同一个文件。
        sub_cwd = HERE
        p = subprocess.run(["cmd", "/c", str(S_CMD), "claim", "--task-id", "relpath",
                            "--title", "跨目录相对路径", "--session", sid,
                            "--files", "ml/a.py"],
                           capture_output=True, cwd=str(sub_cwd), env=cli.env, timeout=90)
        res = json.loads(p.stdout.decode("utf-8", "replace"))
        check("s.cmd 从子目录调用仍按工作区根锚定",
              p.returncode == 0 and res["task"]["locked_files"] == ["ml/a.py"],
              f"exit={p.returncode} {res.get('task', {}).get('locked_files')}")
        code, obj, *_ = cli.run("complete", "--task-id", "relpath", "--session", sid, "--force")
        check("清理跨目录测试任务", code == 0)
    else:
        check("s.cmd 存在", False, str(S_CMD))

    print(f"\n{'=' * 74}")
    if FAILS:
        print(f"FAILED · {len(FAILS)} 项：")
        for f in FAILS:
            print(f"  - {f}")
    else:
        print("ALL PASS · 退出码 / 会话强制 / 纯 JSON / 别名 / --files / TASK.md / 体积 均正常")
    print(f"{'=' * 74}\n")
    for f in (db, md):
        for suffix in ("", "-wal", "-shm"):
            Path(str(f) + suffix).unlink(missing_ok=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
