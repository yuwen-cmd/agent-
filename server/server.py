#!/usr/bin/env python3

"""workspace-state · 零依赖本地状态同步 MCP Server（stdio NDJSON JSON-RPC 2.0）。"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

# P2：内核版本元数据必须落在文件头 512 B 内，供 ensure_global / 插件做防降级择优
SERVER_VERSION = "3.3.0"
SERVER_VERSION_TUPLE = (3, 3, 0)

# ---------------------------------------------------------------------------
# 设计目标
# 1. 零依赖：只用 Python 标准库（sqlite3 + json）。本机沙箱禁止文件改名/删除，
#    pip install / venv 全部失败，因此不依赖 mcp SDK；stdio 传输就是 NDJSON
#    JSON-RPC 2.0，自己实现约 120 行。
# 2. 并发安全：.agent/state.db 开 journal_mode=WAL + busy_timeout=5000，
#    写操作统一走 BEGIN IMMEDIATE + 指数退避重试，多进程/多会话并发不锁库。
# 3. Token 经济：所有工具返回压缩 JSON，列表有上限、文本有截断。
#
# 命令行：
#     python server.py            # stdio 模式，供 MCP 客户端拉起
#     python server.py --init-db  # 只建库建表，用于首次部署自检
#
# 环境变量：
#     AGENT_STATE_DB   覆盖数据库路径（默认 `<工作区>/.agent/state.db`，测试用）
#
# 协议实现范围：
#     initialize / notifications/initialized / ping / tools/list / tools/call
#     其余方法返回 -32601；未知通知（无 id）静默忽略，绝不往 stdout 写日志。
# ---------------------------------------------------------------------------

SERVER_NAME = "workspace-state"
PROTOCOL_FALLBACK = "2025-06-18"
PROTOCOL_SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")

STATUSES = ("todo", "in_progress", "blocked", "done")
ACTIVE_STATUSES = ("todo", "in_progress", "blocked")
MAX_LOCKED_FILES = 50
MAX_SUMMARY_CHARS = 2000
MAX_EVIDENCE_CHARS = 500    # v2.2 完工证据上限
MAX_EVENT_SUMMARY_CHARS = 100
MAX_STATE_EVENTS_DEFAULT = 3     # get_workspace_state 的默认事件条数（上限 MAX_STATE_EVENTS）

# --- v3.0 双层记忆：局部 `<ws>/.agent/state.db` + 全局 `~/.agent/global.db` ---
GLOBAL_DIR = ".agent"
GLOBAL_DB_NAME = "global.db"
GLOBAL_KERNEL_NAME = "server.py"
NO_GLOBAL_MARKER = "no-global"      # <ws>/.agent/no-global 存在时跳过全局加载
GLOBAL_BUDGET_BYTES = 512           # 全局热桶上限（建立通用底线）
LOCAL_BUDGET_BYTES = 1536           # 全局存在时局部热桶上限
SEARCH_BUDGET_BYTES = 1024          # 单次 search 输出上限
MAX_TAGS = 8
MAX_TAG_CHARS = 24
GLOBAL_TAG_SCAN = 60                # 冷区标签目录扫描条数
GENERAL_TAG = "general"             # 全局保留标签：只允许随 --global 写入
CANDIDATE_TAG = "candidate-global"  # 家目录不可写时的局部暂存标签
DEPRECATED_TAG = "deprecated"       # 逻辑废弃：search 默认排除，记录不物理删除
# 内置路由标签：不在集合内的自定义标签允许写入，但要回 warnings 提示
KNOWN_TAGS = frozenset({"node", "pnpm", "python", "windows", "dsh",
                        "claude-code", "codex", "cursor",
                        GENERAL_TAG, CANDIDATE_TAG, DEPRECATED_TAG})

# 工程指纹：命中任意一个就认为"不是纯闲聊目录"，才加载技术/环境类全局规则
ENGINEERING_MARKERS = (
    ".agent/state.db", ".git", "package.json", "pyproject.toml", "requirements.txt",
    "Cargo.toml", "go.mod", "pom.xml", "Makefile", "CMakeLists.txt",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id            TEXT PRIMARY KEY,
  title         TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'todo'
                CHECK (status IN ('todo','in_progress','blocked','done')),
  owner_session TEXT,
  locked_files  TEXT NOT NULL DEFAULT '[]',
  summary       TEXT NOT NULL DEFAULT '',
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL,
  task_id       TEXT,
  summary       TEXT NOT NULL,
  files_changed TEXT NOT NULL DEFAULT '[]',
  tags          TEXT NOT NULL DEFAULT '',
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at);
CREATE INDEX IF NOT EXISTS idx_events_task  ON events(task_id, id);
"""

# 第 2 层（决策层）与第 3 层（情景层 FTS）的增量 DDL：逐条执行，**不能用 executescript**
# （sqlite3 的 executescript 会先隐式 COMMIT，把外层 BEGIN IMMEDIATE 事务打断）。
# FTS 表不在这里建：v3.0 起统一由 `_fts_ddl()` 建 trigram 外部内容表并回填。
SCHEMA_V2_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS decisions (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  rationale  TEXT,
  updated_by TEXT,
  updated_at TEXT NOT NULL,
  version    INTEGER NOT NULL DEFAULT 1,
  pinned     INTEGER NOT NULL DEFAULT 1,
  tags       TEXT NOT NULL DEFAULT ''
)""",
    "CREATE INDEX IF NOT EXISTS idx_tasks_expires ON tasks(expires_at)",
    # v2.2：决策旧值归档，UPSERT 不再丢历史
    """CREATE TABLE IF NOT EXISTS decision_history (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,
  rationale  TEXT,
  version    INTEGER NOT NULL,
  updated_by TEXT,
  updated_at TEXT NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS idx_dechist_key ON decision_history(key, id)",
)

# 旧库增量列：PRAGMA table_info 比对后 ALTER TABLE（SQLite 不支持 IF NOT EXISTS 加列）
MIGRATION_COLUMNS = (
    ("tasks", "expires_at", "ALTER TABLE tasks ADD COLUMN expires_at TEXT"),
    ("tasks", "next_step", "ALTER TABLE tasks ADD COLUMN next_step TEXT"),
    ("tasks", "evidence", "ALTER TABLE tasks ADD COLUMN evidence TEXT DEFAULT ''"),
    # v2.2.1 决策冷热分级：存量记录默认热（pinned=1），行为不变
    ("decisions", "pinned", "ALTER TABLE decisions ADD COLUMN pinned INTEGER NOT NULL DEFAULT 1"),
    # v3.0 标签：用于全局规则的路由与冷区目录；存量记录默认为空（视为不限标签）
    ("events", "tags", "ALTER TABLE events ADD COLUMN tags TEXT NOT NULL DEFAULT ''"),
    ("decisions", "tags", "ALTER TABLE decisions ADD COLUMN tags TEXT NOT NULL DEFAULT ''"),
)

LEASE_MINUTES = 90          # 租约时长：claim 写入，append_event 隐式续租
MAX_SEARCH_LIMIT = 50
_ALLOW_MERGE = True         # CLI --here / 测试可关；MCP 默认允许向上归并

# --- v2.0 收口：状态视图预算与派生文件上限 -------------------------------
MAX_STATE_TASKS = 8          # 视图里最多几条非 done 任务
MAX_STATE_EVENTS = 10        # limit_events 上限
MAX_STATE_DECISIONS = 10     # 视图里最多几条决策（project.goal 置顶）
STATE_TEXT_CHARS = 60        # summary / next_step / 事件摘要的截断长度
STATE_RATIONALE_CHARS = 30   # 视图里 rationale 的截断长度
STATE_BUDGET_BYTES = 2048    # 压缩 JSON 的硬预算
MAX_STATE_RECENT_DONE = 2    # 视图里带几条最近完工（接班补齐用）

MD_ACTIVE_MAX = 10           # TASK.md 里 in_progress 最多写几条
MD_PENDING_MAX = 5           # TASK.md 里 blocked/todo 最多写几条
MD_DECISIONS_MAX = 12
MD_EVENTS_MAX = 5
MD_GOAL_MAX_CHARS = 240
MD_GOAL_MAX_LINES = 3


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------
def resolve_workspace_root(start_dir: Path | str,
                           allow_merge: bool = True) -> tuple[Path, str | None]:
    """把 start_dir 归并到有效工作区根。

    优先级：
      1. 向上最近的已存在 `<dir>/.agent/state.db`（不碰 `~/.agent/global.db`）；
      2. Git Worktree 的 `.git` 文件 → `gitdir` → `commondir` → 主仓根；
      3. 都不命中则停在 start_dir。

    返回 `(root, resolved_from)`；`resolved_from` 只在上溯/Worktree 归并时非空，
    取值为 `"ancestor"` / `"worktree"`。遇到用户家目录或文件系统根即停，
    避免把主目录当成项目。
    """
    start = Path(start_dir).expanduser().resolve()
    if not allow_merge:
        return start, None
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None

    def at_home(p: Path) -> bool:
        return home is not None and p == home

    cur = start
    while True:
        if at_home(cur):
            break
        if (cur / GLOBAL_DIR / "state.db").exists():
            return cur, ("ancestor" if cur != start else None)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    cur = start
    while True:
        if at_home(cur):
            break
        dotgit = cur / ".git"
        if dotgit.exists():
            if dotgit.is_dir():
                return cur, ("git_root" if cur != start else None)
            if dotgit.is_file():
                try:
                    text = dotgit.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                match = re.search(r"(?im)^\s*gitdir:\s*(.+?)\s*$", text)
                if match:
                    raw = match.group(1).strip().strip('"')
                    gitdir = Path(raw).expanduser()
                    if not gitdir.is_absolute():
                        gitdir = (cur / gitdir).resolve()
                    else:
                        gitdir = gitdir.resolve()
                    common_file = gitdir / "commondir"
                    # 畸形指针（gitdir 不存在 / 缺 commondir / 主仓 .git 不存在）
                    # 一律安全回退到 start，绝不凭残缺信息归并到别处
                    if gitdir.exists() and common_file.is_file():
                        try:
                            rel = common_file.read_text(
                                encoding="utf-8", errors="replace").strip() or "../.."
                        except OSError:
                            rel = ""
                        if rel:
                            common_git = (gitdir / rel).resolve()
                            main_root = common_git.parent
                            if (common_git.is_dir() and main_root.exists()
                                    and not at_home(main_root)):
                                return main_root, "worktree"
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return start, None


class UnsafeRootError(Exception):
    """拒绝在家目录 / 文件系统根目录创建局部记忆库。"""

    def __init__(self, workspace_root: Path):
        self.workspace_root = str(Path(workspace_root))
        super().__init__(
            "拒绝在家目录或文件系统根目录创建局部记忆库："
            f"{self.workspace_root}；请进入具体项目目录后再 init")


def _home_dir() -> Path:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return Path.home()


def is_unsafe_workspace_root(workspace_root: Path | str) -> bool:
    """家目录或磁盘根目录（`root == root.parent`）不允许成为局部记忆库根。"""
    root = Path(workspace_root).expanduser().resolve()
    return root == _home_dir() or root.parent == root


def cli_prefix_for(workspace_root: Path) -> str:
    """当轮可复制的 CLI 前缀：优先工作区自带的 `s.cmd`，否则直接用内核绝对路径。"""
    root = Path(workspace_root)
    if (root / "s.cmd").is_file():
        return ".\\s.cmd"
    return f'python -X utf8 "{Path(__file__).resolve()}" --cli'


def db_path() -> Path:
    """局部库路径：`AGENT_STATE_DB` > 当前工作区（可向上/Worktree 归并）下的 `.agent/state.db`。

    v3.0 起不再用 `__file__` 推工作区——`s.cmd` 与插件都以「调用方 cwd」为工作区，
    全局兜底内核 `~/.agent/server.py` 也必须按 cwd 定位，否则会写错项目。
    """
    raw = os.environ.get("AGENT_STATE_DB") or os.environ.get("STATE_DB")
    if raw:
        return Path(raw).expanduser().resolve()
    root, _ = resolve_workspace_root(Path.cwd(), allow_merge=_ALLOW_MERGE)
    return root / GLOBAL_DIR / "state.db"


def global_db_path() -> Path:
    """全局记忆库：`AGENT_GLOBAL_DB` > `~/.agent/global.db`。"""
    raw = os.environ.get("AGENT_GLOBAL_DB")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.home() / GLOBAL_DIR / GLOBAL_DB_NAME


def global_kernel_path() -> Path:
    return global_db_path().parent / GLOBAL_KERNEL_NAME


def workspace_dir(db: Path | None = None) -> Path:
    """由库路径反推工作区：`<ws>/.agent/state.db` → ws；其它库按所在目录当工作区。"""
    base = (Path(db) if db is not None else db_path()).expanduser().resolve()
    if base.parent.name == GLOBAL_DIR:
        return base.parent.parent
    return base.parent


def global_disabled(ws: Path | None = None) -> bool:
    """局部屏蔽开关：环境变量（测试用）或 `<ws>/.agent/no-global` 存在。"""
    env = str(os.environ.get("AGENT_NO_GLOBAL") or "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    root = Path(ws) if ws is not None else workspace_dir()
    return (root / GLOBAL_DIR / NO_GLOBAL_MARKER).exists()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def connect(path: Path | None = None) -> sqlite3.Connection:
    """每个连接都必须自己设 busy_timeout；WAL 是库级设置，重复设置幂等。

    并发启动时另一个会话可能正持写锁，PRAGMA 也可能撞 `database is locked`，
    所以这里也退避重试——服务启动不能因为"别人正在写"而崩。
    """
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA busy_timeout=5000",
                   "PRAGMA synchronous=NORMAL"):
        for i in range(6):
            try:
                conn.execute(pragma)
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or i == 5:
                    conn.close()
                    raise
                time.sleep(0.05 * (i + 1))
    return conn


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _fts_ddl(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> bool:
    """确保 `<table>_fts` 是 trigram 外部内容表；老库就地重建并回填。

    v3.0：`events_fts` 与 `decisions_fts` 统一用 `tokenize='trigram'`，
    支持中英文混合子串检索。老库（unicode61 / 缺表）先删触发器与表再重建，
    已有数据用 FTS5 官方 `rebuild` 一次性灌入。返回 True 表示本次做了重建。

    trigram 不被该 SQLite 编译版支持时退回默认分词并记日志，
    检索层遇到 <3 字符或 FTS 报错会自动走 LIKE 兜底。
    """
    name = f"{table}_fts"
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    sql = (row["sql"] or "") if row else ""
    if sql and "trigram" in sql.lower():
        return False
    for suffix in ("ai", "ad", "au"):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}_{suffix}")
    if row:
        conn.execute(f"DROP TABLE IF EXISTS {name}")

    cols = ", ".join(columns)
    new_vals = ", ".join(f"new.{c}" for c in columns)
    old_vals = ", ".join(f"old.{c}" for c in columns)
    try:
        conn.execute(
            f"CREATE VIRTUAL TABLE {name} USING fts5({cols}, content='{table}', "
            f"content_rowid='rowid', tokenize='trigram')"
        )
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "trigram" not in msg and "tokenizer" not in msg:
            raise
        log(f"trigram 不可用，{name} 退回默认分词：{exc}")
        conn.execute(
            f"CREATE VIRTUAL TABLE {name} USING fts5({cols}, content='{table}', "
            f"content_rowid='rowid')"
        )
    conn.execute(
        f"CREATE TRIGGER {name}_ai AFTER INSERT ON {table} BEGIN "
        f"INSERT INTO {name}(rowid, {cols}) VALUES (new.rowid, {new_vals}); END"
    )
    conn.execute(
        f"CREATE TRIGGER {name}_ad AFTER DELETE ON {table} BEGIN "
        f"INSERT INTO {name}({name}, rowid, {cols}) VALUES ('delete', old.rowid, {old_vals}); END"
    )
    conn.execute(
        f"CREATE TRIGGER {name}_au AFTER UPDATE ON {table} BEGIN "
        f"INSERT INTO {name}({name}, rowid, {cols}) VALUES ('delete', old.rowid, {old_vals}); "
        f"INSERT INTO {name}(rowid, {cols}) VALUES (new.rowid, {new_vals}); END"
    )
    conn.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")
    return True


def _migrate(conn: sqlite3.Connection) -> list[str]:
    """旧库自动升级：补列 → 建决策表/历史 → 重建 trigram FTS（幂等，可反复执行）。"""
    applied: list[str] = []

    for table, column, ddl in MIGRATION_COLUMNS:
        cols = _column_names(conn, table)
        if not cols:
            continue          # 表还不存在（新库）：由 SCHEMA 建表语句自带该列
        if column not in cols:
            conn.execute(ddl)
            applied.append(f"{table}.{column}")

    for stmt in SCHEMA_V2_STATEMENTS:
        conn.execute(stmt)

    for table, columns in (
        ("events", ("summary", "files_changed")),
        ("decisions", ("key", "value", "rationale")),
    ):
        try:
            if _fts_ddl(conn, table, columns):
                applied.append(f"{table}_fts.trigram")
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "fts5" in msg or "no such module" in msg:
                log(f"FTS5 不可用，{table} 检索降级为 LIKE：{exc}")
                continue
            raise
    return applied


def init_db(path: Path | None = None) -> Path:
    """建库 + 自动迁移。服务启动、每个 CLI 命令、每个测试都会调它（幂等）。"""
    conn = connect(path)
    try:
        for i in range(6):
            try:
                conn.executescript(SCHEMA)
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or i == 5:
                    raise
                time.sleep(0.1 * (i + 1))
        try:
            conn.execute("BEGIN IMMEDIATE")
            applied = _migrate(conn)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        if applied:
            log(f"迁移完成：{', '.join(applied)}")
    finally:
        conn.close()
    return Path(path) if path else db_path()


def _is_busy(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


@contextmanager
def write_tx(path: Path | None = None, attempts: int = 8):
    """BEGIN IMMEDIATE 事务：立即拿写锁，冲突时退避重试，彻底避免升级锁死锁。"""
    conn = connect(path)
    try:
        for i in range(attempts):
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or i == attempts - 1:
                    raise
                time.sleep(min(0.02 * (2 ** i), 0.4))
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            conn.execute("COMMIT")
    finally:
        conn.close()


@contextmanager
def read_snapshot(path: Path | None = None, attempts: int = 5):
    """读事务：让两次 SELECT 看到同一个快照，避免任务/事件错位。"""
    conn = connect(path)
    try:
        for i in range(attempts):
            try:
                conn.execute("BEGIN")
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or i == attempts - 1:
                    raise
                time.sleep(0.02 * (2 ** i))
        try:
            yield conn
        finally:
            try:
                conn.execute("COMMIT")
            except sqlite3.Error:
                pass
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 输入清洗
# ---------------------------------------------------------------------------
class InputError(ValueError):
    """参数非法：调用方（Agent）应修正后重试，不是系统故障。"""


class GlobalWriteError(RuntimeError):
    """全局库不可写（家目录只读 / 沙箱拒绝）：走 candidate-global 暂存降级。"""


def _norm_session(value, field: str = "session_id") -> str:
    s = str(value or "").strip()
    if not s:
        raise InputError(f"{field} 不能为空")
    if len(s) > 120:
        raise InputError(f"{field} 过长（>120 字符）")
    return s


def _norm_task_id(value) -> str:
    s = str(value or "").strip()
    if not s:
        raise InputError("task_id 不能为空")
    if len(s) > 120:
        raise InputError("task_id 过长（>120 字符）")
    return s


def _norm_file(value) -> str | None:
    """归一化到工作区内的 POSIX 相对路径。

    `..` 必须解析掉，否则 `ml/../ml/serve.py` 会绕过 `ml/serve.py` 的锁（并发测试 E 组覆盖）。
    """
    s = str(value or "").strip().replace("\\", "/")
    s = posixpath.normpath(s)
    if s in (".", "/", ""):
        return None
    if s.startswith("/") or s == ".." or s.startswith("../"):
        raise InputError(f"locked_files 必须是工作区内的相对路径：{s}")
    return s


def _norm_files(values) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set)):
        raise InputError("locked_files / files_changed 必须是字符串数组")
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        f = _norm_file(v)
        if not f:
            continue
        key = f.casefold()
        if key in seen:
            continue
        if len(f) > 300:
            raise InputError(f"文件路径过长（>300 字符）：{f[:40]}…")
        seen.add(key)
        out.append(f)
    if len(out) > MAX_LOCKED_FILES:
        raise InputError(f"一次最多锁定 {MAX_LOCKED_FILES} 个文件")
    return out


def _norm_summary(value, limit: int, field: str = "summary") -> str:
    s = str(value or "").strip()
    if len(s) > limit:
        raise InputError(f"{field} 超长：{len(s)} 字 > 上限 {limit} 字，请压缩后再调用")
    return s


def _split_tags(value, *, limit: int = MAX_TAGS) -> list[str]:
    """`"a,b"` / `["a","b"]` / `"a b"` 统一拆成去重标签列表（保持首次出现顺序）。

    `limit` 默认按用户标签上限截断；系统标记（如 deprecated）需要 8+1 时显式放宽。
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        parts = [str(v) for v in value]
    else:
        parts = re.split(r"[,\s]+", str(value))
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tag = part.strip().strip("\"'")
        if not tag:
            continue
        tag = tag[:MAX_TAG_CHARS]
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if limit is not None and len(out) >= limit:
            break
    return out


def _join_tags(value) -> str:
    return ",".join(_split_tags(value))


def _strip_tag(tag_text, drop: str) -> str:
    """从逗号标签串里按 casefold 去掉指定标签，保留其余顺序与大小写。"""
    key = str(drop or "").casefold()
    return ",".join(t for t in _split_tags(tag_text, limit=MAX_TAGS + 1)
                    if t.casefold() != key)


def _prepare_tags(tags, *, scope: str = "local", what: str = "记录"):
    """校验/归一化标签，返回 (tag_text, warnings)。

    - `general` 是全局保留字：局部 decide/event 使用它直接报错（exit 2）；
    - 未知标签允许写入，但返回 warnings 并由调用方写 stderr（stdout 保持纯 JSON）。
    """
    if tags is None:
        return None, []
    items = _split_tags(tags)
    folded = {t.casefold() for t in items}
    if scope != "global" and GENERAL_TAG in folded:
        raise InputError(
            f"{what}：general 是全局保留标签，局部写入不允许使用；"
            "请改用 --global --tags \"general\"")
    unknown = [t for t in items if t.casefold() not in KNOWN_TAGS]
    warnings: list[str] = []
    if unknown:
        msg = ("unknown tags: " + ",".join(unknown)
               + "（允许写入，但不会参与全局路由匹配）")
        warnings.append(msg)
        log(msg)
    return _join_tags(items), warnings


def _tags_allowed(tag_text, detected: set[str], *, strict_general: bool = False) -> bool:
    """全局规则的路由判定。

    - 纯对话目录（无工程指纹）：只放行 `general`；
    - 工程目录：空标签 / `general` / 与 `detected_tags` 有交集都放行。
    """
    tags = set(_split_tags(tag_text, limit=MAX_TAGS + 1))
    if strict_general:
        return "general" in tags
    if not tags:
        return True
    if "general" in tags:
        return True
    return bool(tags & detected)


def detect_tags(ws: Path | None = None) -> list[str]:
    """按目录特征自动生成环境标签（Tag Routing）。"""
    root = Path(ws) if ws is not None else workspace_dir()
    tags: list[str] = []

    def add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    if (root / "package.json").exists():
        add("node")
    if (root / "pnpm-lock.yaml").exists():
        add("pnpm")
    has_py = (
        (root / "pyproject.toml").exists()
        or (root / "requirements.txt").exists()
        or (root / ".venv").exists()
    )
    if not has_py:
        try:
            has_py = any(root.glob("*.py"))
        except OSError:
            has_py = False
    if has_py:
        add("python")
    if sys.platform == "win32":
        add("windows")
    # dsh 只由「DSH 插件仓特征」决定；普通记忆工作区由 --harness 显式路由，
    # 否则 Claude Code / Codex 下也会误命中 dsh 规则。
    if (root / "cordis.patch.yml").exists():
        add("dsh")
    return tags


def has_engineering_fingerprint(ws: Path | None = None) -> bool:
    """工程指纹门禁：任一特征存在才算"工程目录"，否则视为纯对话窗口。"""
    root = Path(ws) if ws is not None else workspace_dir()
    for marker in ENGINEERING_MARKERS:
        try:
            if (root / marker).exists():
                return True
        except OSError:
            continue
    return False


# v2.2 写前脱敏：常见密钥形态一律替换为 [REDACTED]，避免凭证通过状态板落进库里
_SECRET_PATTERNS = tuple(re.compile(p) for p in (
    r"sk-[A-Za-z0-9_-]{16,}",          # OpenAI 风格（需 16+ 位，`sk-test…` 也算）
    r"ghp_[A-Za-z0-9]{20,}",          # GitHub PAT
    r"Bearer\s+[A-Za-z0-9._-]{16,}",  # Authorization 头
    r"AKIA[0-9A-Z]{16}",              # AWS Access Key ID
))


def _redact_secrets(text) -> str:
    s = str(text or "")
    if not s:
        return s
    for pat in _SECRET_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    return s


def _overlaps(a: str, b: str) -> bool:
    """同一路径，或一个是另一个的父目录（`ml/scripts` vs `ml/scripts/x.py`）即冲突。"""
    x, y = a.casefold(), b.casefold()
    return x == y or x.startswith(y + "/") or y.startswith(x + "/")


# ---------------------------------------------------------------------------
# 业务逻辑（测试脚本直接调用这些函数，不经协议层）
# ---------------------------------------------------------------------------
def _clip(text: str, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[:limit] + "…"


def _iso_after_minutes(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lease_left_m(expires_at: str | None) -> int:
    """剩余租约分钟数（向下取整）；无租约、已过期、格式非法一律 0。"""
    if not expires_at:
        return 0
    try:
        end = datetime.strptime(str(expires_at), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return 0
    return max(0, int((end - datetime.now(timezone.utc)).total_seconds() // 60))


def _reap_expired_leases(conn: sqlite3.Connection, now: str | None = None) -> list[dict]:
    """惰性回收过期租约（不启后台进程，谁读/谁抢谁顺手清理）。

    过期任务置 blocked、释放文件锁、summary 末尾打 [lease_expired]、
    清 owner_session（否则"被占用"判定会继续挡住别的会话，等于换个方式死锁）。
    必须在已持有写事务的连接里调用。
    """
    now = now or now_iso()
    rows = conn.execute(
        "SELECT id, owner_session, summary FROM tasks "
        "WHERE status='in_progress' AND expires_at IS NOT NULL AND expires_at < ?",
        (now,),
    ).fetchall()
    reaped: list[dict] = []
    for r in rows:
        base = (r["summary"] or "").rstrip()
        summary = f"{base} [lease_expired]".strip() if base else "[lease_expired]"
        conn.execute(
            "UPDATE tasks SET status='blocked', locked_files='[]', summary=?, "
            "owner_session=NULL, expires_at=NULL, updated_at=? WHERE id=?",
            (summary, now, r["id"]),
        )
        reaped.append({"task_id": r["id"], "released_owner": r["owner_session"]})
    return reaped


def _decision_public(row, value_limit: int = 200) -> dict:
    keys = row.keys()
    tags = _split_tags(row["tags"], limit=MAX_TAGS + 1) if "tags" in keys else []
    out = {
        "key": row["key"],
        "value": _clip(row["value"], value_limit),
        "rationale": _clip(row["rationale"], 120) if row["rationale"] else None,
        "version": row["version"],
        "pinned": int(row["pinned"]) if "pinned" in keys else 1,
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }
    if tags:
        out["tags"] = tags
    return out


def _task_public(row, summary_limit: int = STATE_TEXT_CHARS) -> dict:
    try:
        files = json.loads(row["locked_files"] or "[]")
    except json.JSONDecodeError:
        files = []
    keys = row.keys()
    expires_at = row["expires_at"] if "expires_at" in keys else None
    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "owner_session": row["owner_session"],
        "locked_files": files,
        "summary": _clip(row["summary"], summary_limit),
        "updated_at": row["updated_at"],
        "expires_at": expires_at,
        "next_step": _clip(row["next_step"], STATE_TEXT_CHARS) if "next_step" in keys else None,
        "lease_left_m": _lease_left_m(expires_at),
    }


def _enforce_state_budget(payload: dict, max_bytes: int = STATE_BUDGET_BYTES) -> dict:
    """压缩 JSON 超预算时按固定优先级裁剪，保证 get_workspace_state 永远 < 2 KB。

    v2.2 顺序（保住"别重踩坑"的信息）：
      决策 rationale → 事件（保留最新 1 条）→ todo 任务 → recent_done → blocked 任务
      → 文本压到 30 字 → 决策只留 3 条 → 事件只留 1 条 → 最后才动 in_progress。
    即 blocked 比 todo 更能扛，避免新会话看不到"上次卡在哪"。
    """
    def size() -> int:
        return len(dumps(payload).encode("utf-8"))

    if size() <= max_bytes:
        return payload
    payload.setdefault("meta", {})["budget_trimmed"] = True

    for d in payload.get("decisions", []):
        d.pop("rationale", None)
    if size() <= max_bytes:
        return payload

    events = payload.get("events", [])
    while len(events) > 1 and size() > max_bytes:
        events.pop()
    if size() <= max_bytes:
        return payload

    # 1) 先做"便宜的瘦身"：长文本压到 30 字。比直接丢整条信息划算得多，
    #    这一步必须在丢弃 recent_done 之前——否则 5 热决策的真实盘一进场就把接班信息全裁光。
    for t in payload.get("tasks", []):
        t["summary"] = _clip(t.get("summary"), 30)
        if t.get("next_step"):
            t["next_step"] = _clip(t["next_step"], 30)
    for e in payload.get("events", []):
        e["summary"] = _clip(e.get("summary"), 30)
    for d in payload.get("recent_done", []):
        for k in ("summary", "evidence"):
            if d.get(k):
                d[k] = _clip(d[k], 30)
    if size() <= max_bytes:
        return payload

    tasks = payload.get("tasks", [])
    # 2) 裁 todo（信息量最低）
    for i in range(len(tasks) - 1, -1, -1):
        if size() <= max_bytes:
            break
        if tasks[i].get("status") == "todo":
            tasks.pop(i)
    if size() <= max_bytes:
        return payload

    # 3) 再裁 recent_done：只裁到剩 1 条（最新那条永不丢，接班信息保底）
    done = payload.get("recent_done", [])
    while len(done) > 1 and size() > max_bytes:
        done.pop()
    if size() <= max_bytes:
        return payload

    # 3) 最后才裁 blocked
    for i in range(len(tasks) - 1, -1, -1):
        if size() <= max_bytes:
            break
        if tasks[i].get("status") == "blocked":
            tasks.pop(i)
    if size() <= max_bytes:
        return payload

    # 兜底：决策只留 3 条 → 事件只留 1 条 → 最后才砍 in_progress（至少留 1 条）
    decisions = payload.get("decisions", [])
    del decisions[3:]
    while len(payload.get("events", [])) > 1 and size() > max_bytes:
        payload["events"].pop()
    if size() <= max_bytes:
        return payload

    while len(tasks) > 1 and size() > max_bytes:
        tasks.pop()

    if len(tasks) < payload.get("meta", {}).get("active_tasks", 0):
        payload["meta"]["truncated_tasks"] = True
    return payload


def get_workspace_state(limit_events: int = MAX_STATE_EVENTS_DEFAULT, *,
                        db: Path | None = None,
                        max_bytes: int = STATE_BUDGET_BYTES) -> dict:
    try:
        limit = int(limit_events)
    except (TypeError, ValueError):
        raise InputError("limit_events 必须是整数")
    limit = max(0, min(limit, MAX_STATE_EVENTS))
    now = now_iso()
    md_warning: str | None = None

    # 惰性回收：先只读探测，确有过期租约才升级成写事务——正常读状态不抢写锁
    reaped: list[dict] = []
    with read_snapshot(db) as conn:
        pending = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='in_progress' "
            "AND expires_at IS NOT NULL AND expires_at < ?", (now,),
        ).fetchone()[0]
    if pending:
        with write_tx(db) as conn:
            reaped = _reap_expired_leases(conn, now)
            if reaped:
                md_warning = _sync_task_md(conn, db=db)     # COMMIT 前最后一行

    with read_snapshot(db) as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status IN ('todo','in_progress','blocked') "
            "ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 ELSE 2 END, "
            "updated_at DESC LIMIT ?",
            (MAX_STATE_TASKS,),
        ).fetchall()
        total_active = conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status IN ('todo','in_progress','blocked')"
        ).fetchone()[0]
        counts = {
            r["status"]: r["n"]
            for r in conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")
        }
        ev_rows = []
        if limit:
            ev_rows = conn.execute(
                "SELECT id, session_id, task_id, summary, created_at FROM events "
                "ORDER BY id DESC LIMIT ?", (limit,),
            ).fetchall()
        dec_rows = conn.execute(
            "SELECT key, value, version, rationale FROM decisions WHERE pinned = 1 "
            "ORDER BY CASE WHEN key='project.goal' THEN 0 ELSE 1 END, updated_at DESC LIMIT ?",
            (MAX_STATE_DECISIONS,),
        ).fetchall()
        unpinned_n = conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE pinned = 0").fetchone()[0]
        done_rows = conn.execute(
            "SELECT id, title, summary, evidence, updated_at FROM tasks "
            "WHERE status='done' ORDER BY updated_at DESC, id DESC LIMIT ?",
            (MAX_STATE_RECENT_DONE,),
        ).fetchall()

    tasks = [_task_public(r) for r in rows]
    events = [{
        "id": e["id"],
        "session_id": e["session_id"],
        "task_id": e["task_id"],
        "summary": _clip(e["summary"], STATE_TEXT_CHARS),
        "created_at": e["created_at"],
    } for e in ev_rows]
    decisions = [{
        "key": d["key"],
        "value": _clip(d["value"], STATE_TEXT_CHARS),
        "version": d["version"],
        "rationale": _clip(d["rationale"], STATE_RATIONALE_CHARS) if d["rationale"] else None,
    } for d in dec_rows]
    # v2.2 接班补齐：最近完工的任务摘要+证据，让新会话知道"上一棒做到哪、凭什么说完成"
    recent_done = [{
        "id": r["id"],
        "title": _clip(r["title"], STATE_TEXT_CHARS),
        "summary": _clip(r["summary"], STATE_TEXT_CHARS),
        "evidence": _clip(r["evidence"], STATE_TEXT_CHARS),
        "updated_at": r["updated_at"],
    } for r in done_rows]

    payload = {
        "ok": True,
        "tasks": tasks,
        "recent_done": recent_done,
        "decisions": decisions,
        "events": events,
        "meta": {
            "active_tasks": total_active,
            "truncated_tasks": total_active > len(tasks),
            "counts": counts,
            "unpinned_decisions": unpinned_n,
            "lease_reaped": len(reaped),
            "reaped": [r["task_id"] for r in reaped][:5],
            "generated_at": now,
        },
    }
    if md_warning:
        payload["md_warning"] = md_warning
    return _enforce_state_budget(payload, max_bytes)


# ---------------------------------------------------------------------------
# TASK.md 单向派生（state.db 是唯一真相，文件只是投影）
# ---------------------------------------------------------------------------
def _write_md_text(path: Path, text: str) -> str | None:
    """整段文本已在内存拼好，这里只负责落盘。

    沙箱禁止 rename/删除，所以不能用"临时文件 + os.replace"的原子写法；
    只能用 "w" 直接截断重写。Windows 上编辑器可能短暂占用句柄，因此做 3 次短退避重试。
    永远不抛异常——投影失败绝不能否决业务事务。
    """
    last: str | None = None
    for delay in (0.0, 0.05, 0.12):
        if delay:
            time.sleep(delay)
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            return None
        except OSError as exc:                      # 含 PermissionError / 磁盘满 / 路径不存在
            last = f"{type(exc).__name__}: {exc}"
    return last


def _hhmmz(ts) -> str:
    s = str(ts or "")
    return f"{s[11:16]}Z" if len(s) >= 16 else (s or "--:--Z")


def _clip_goal(text: str) -> str:
    lines = [ln.rstrip() for ln in str(text or "").splitlines() if ln.strip()]
    return _clip("\n".join(lines[:MD_GOAL_MAX_LINES]), MD_GOAL_MAX_CHARS)


def _md_path(root_dir: Path | None = None, db: Path | None = None) -> Path:
    """派生文件落点：`AGENT_TASK_MD` > 由当前库路径向上推导 <root>/TASK.md。

    v2.2 起不再硬绑模块级 `ROOT`：库在哪，投影就落在它的工作区里。
    这样测试库（AGENT_STATE_DB 指向 .tmp）和切库都不会误覆写真实 TASK.md。
    """
    override = os.environ.get("AGENT_TASK_MD")
    if override:
        return Path(override)
    base = Path(db) if db is not None else db_path()
    root = base.resolve().parents[1]        # <ws>/.agent/state.db -> <ws>
    return root / "TASK.md"


def _sync_task_md(conn: sqlite3.Connection, root_dir: Path | None = None, *,
                  db: Path | None = None) -> str | None:
    """在调用方已持有的写事务里渲染并覆写 TASK.md；返回 md_warning 或 None。"""
    try:
        goal_row = conn.execute("SELECT value FROM decisions WHERE key='project.goal'").fetchone()
        goal = _clip_goal(goal_row["value"]) if goal_row else ""
        if not goal:
            goal = "_(未设置，请用 `s decide --key project.goal --value \"...\"` 写入)_"

        tasks = conn.execute(
            "SELECT id, title, status, owner_session, locked_files, summary, next_step, expires_at "
            "FROM tasks WHERE status != 'done' "
            "ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 ELSE 2 END, "
            "updated_at DESC"
        ).fetchall()
        decisions = conn.execute(
            "SELECT key, value, version, rationale FROM decisions "
            "WHERE key != 'project.goal' AND pinned = 1 "
            "ORDER BY updated_at DESC LIMIT ?", (MD_DECISIONS_MAX,)
        ).fetchall()
        total_decisions = conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE key != 'project.goal' AND pinned = 1"
        ).fetchone()[0]
        unpinned_decisions = conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE pinned = 0").fetchone()[0]
        events = conn.execute(
            "SELECT created_at, session_id, task_id, summary FROM events "
            "ORDER BY id DESC LIMIT ?", (MD_EVENTS_MAX,)
        ).fetchall()
    except sqlite3.Error as exc:                    # 查询失败同样不否决业务
        return f"{type(exc).__name__}: {exc}"

    active = [t for t in tasks if t["status"] == "in_progress"]
    pending = [t for t in tasks if t["status"] != "in_progress"]

    out: list[str] = [
        "<!-- AUTO-GENERATED FROM .agent/state.db — DO NOT EDIT MANUALLY -->",
        f"# Workspace State (`{now_iso()}`)",
        "",
        "## Goal",
        goal,
        "",
        f"## Active Tasks ({min(len(active), MD_ACTIVE_MAX)}/{len(active)})",
    ]
    for t in active[:MD_ACTIVE_MAX]:
        try:
            files = json.loads(t["locked_files"] or "[]")
        except json.JSONDecodeError:
            files = []
        out.append(f"- **[{t['id']}]** {t['title']} | `in_progress` | owner: `{t['owner_session'] or '-'}` "
                   f"| until `{_hhmmz(t['expires_at'])}`")
        if files:
            out.append("  - locks: " + ", ".join(f"`{f}`" for f in files))
        if t["next_step"]:
            out.append(f"  - next: {t['next_step']}")

    out.append("")
    out.append(f"## Blocked / Todo ({len(pending)})")
    for t in pending[:MD_PENDING_MAX]:
        out.append(f"- **[{t['id']}]** {t['title']} | `{t['status']}` | 摘要: `{t['summary'] or '-'}`")
    if len(pending) > MD_PENDING_MAX:
        out.append(f"- …+{len(pending) - MD_PENDING_MAX} more")

    out.append("")
    out.append(f"## Decisions ({total_decisions})")
    for d in decisions:
        tail = f" — {d['rationale']}" if d["rationale"] else ""
        out.append(f"- `{d['key']}` (v{d['version']}): **{d['value']}**{tail}")
    if total_decisions > len(decisions):
        out.append(f"- …+{total_decisions - len(decisions)} more")
    if unpinned_decisions:
        out.append(f"Unpinned decisions: {unpinned_decisions} (use search to query)")

    out.append("")
    out.append(f"## Recent Events ({len(events)})")
    for e in events:
        task_ref = f" `[{e['task_id']}]`" if e["task_id"] else ""
        out.append(f"- `{_hhmmz(e['created_at'])}` `{e['session_id']}`{task_ref} {e['summary']}")

    return _write_md_text(_md_path(root_dir, db), "\n".join(out) + "\n")


def claim_task(task_id: str, title: str, session_id: str,
               locked_files: list[str] | None = None,
               ttl_minutes: int = LEASE_MINUTES, next_step: str = "",
               *, db: Path | None = None) -> dict:
    tid = _norm_task_id(task_id)
    sid = _norm_session(session_id)
    ttl = _norm_summary(title, 300, "title")
    files = _norm_files(locked_files)
    try:
        ttl_min = int(ttl_minutes)
    except (TypeError, ValueError):
        raise InputError("ttl_minutes 必须是整数")
    ttl_min = max(1, min(ttl_min, 7 * 24 * 60))      # 1 分钟 ~ 7 天
    step = _norm_summary(next_step, 300, "next_step")
    ts = now_iso()
    expires = _iso_after_minutes(ttl_min)

    with write_tx(db) as conn:
        # 先进来先回收：别人崩掉留下的过期租约不能继续挡路
        reaped = _reap_expired_leases(conn, ts)
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

        # 1) 已被别的会话占用 → 直接拒绝，附带持有人信息
        if row and row["status"] in ACTIVE_STATUSES and row["owner_session"] and row["owner_session"] != sid:
            return {
                "ok": False,
                "reason": "locked_by_other_session",
                "message": f"任务 {tid} 正被 {row['owner_session']} 占用（{row['status']}），先由该会话释放",
                "holder": {"task_id": tid, "session_id": row["owner_session"], "status": row["status"]},
                "task": _task_public(row),
            }

        # 2) 文件冲突：与其他进行中任务（含自己名下的其他任务）比，路径相同或父子目录都算
        conflicts, seen = [], set()
        others = conn.execute(
            "SELECT id, title, owner_session, locked_files FROM tasks "
            "WHERE status='in_progress' AND id<>?", (tid,)
        ).fetchall()
        for o in others:
            try:
                held = json.loads(o["locked_files"] or "[]")
            except json.JSONDecodeError:
                held = []
            for want in files:
                for got in held:
                    if _overlaps(want, got):
                        key = (want.casefold(), o["id"])
                        if key in seen:
                            continue
                        seen.add(key)
                        conflicts.append({
                            "file": want,
                            "conflicts_with": got,
                            "task_id": o["id"],
                            "session_id": o["owner_session"],
                            "title": o["title"],
                        })
        if conflicts:
            return {
                "ok": False,
                "reason": "file_conflict",
                "message": f"{len(conflicts)} 处文件被其他进行中任务锁定，换文件或等其完成",
                "conflicts": conflicts[:10],
                "conflict_count": len(conflicts),
            }

        payload = dumps(files)
        if row is None:
            conn.execute(
                "INSERT INTO tasks(id,title,status,owner_session,locked_files,summary,updated_at,"
                "expires_at,next_step) VALUES(?,?,'in_progress',?,?,'',?,?,?)",
                (tid, ttl, sid, payload, ts, expires, step or None),
            )
            action = "created"
        else:
            reopened = row["status"] == "done"
            # v2.2：重开前把旧总结归档成事件，否则 summary 被清空就永久丢失
            if reopened and (row["summary"] or "").strip():
                conn.execute(
                    "INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
                    "VALUES(?,?,?,?,?)",
                    (sid, tid,
                     _clip("[REOPENED_ARCHIVE] " + row["summary"], MAX_EVENT_SUMMARY_CHARS),
                     "[]", ts),
                )
            conn.execute(
                "UPDATE tasks SET title=?, status='in_progress', owner_session=?, locked_files=?, "
                "summary=CASE WHEN ? THEN '' ELSE summary END, updated_at=?, expires_at=?, "
                "next_step=CASE WHEN ?<>'' THEN ? ELSE next_step END WHERE id=?",
                (ttl or row["title"], sid, payload, 1 if reopened else 0, ts, expires,
                 step, step, tid),
            )
            action = "reopened" if reopened else ("renewed" if row["owner_session"] == sid else "claimed")

        fresh = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        md_warning = _sync_task_md(conn, db=db)          # COMMIT 前最后一行

    out = {"ok": True, "action": action, "task": _task_public(fresh),
           "locked_files": files, "lease": {"ttl_minutes": ttl_min, "expires_at": expires},
           "released_previous": row["locked_files"] if row else None}
    if md_warning:
        out["md_warning"] = md_warning
    if reaped:
        out["lease_reaped"] = [r["task_id"] for r in reaped]
    return out


def append_event(session_id: str, task_id: str, summary: str,
                 files_changed: list[str] | None = None, *, db: Path | None = None,
                 tags=None, md: bool = True, scope: str = "local") -> dict:
    sid = _norm_session(session_id)
    tid = _norm_task_id(task_id) if str(task_id or "").strip() else ""
    text = _redact_secrets(_norm_summary(summary, MAX_EVENT_SUMMARY_CHARS))
    if not text:
        raise InputError("summary 不能为空")
    files = _norm_files(files_changed)
    tag_text, tag_warnings = _prepare_tags(tags, scope=scope, what="event")
    tag_text = tag_text or ""
    ts = now_iso()

    with write_tx(db) as conn:
        cur = conn.execute(
            "INSERT INTO events(session_id,task_id,summary,files_changed,tags,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (sid, tid or None, text, dumps(files), tag_text, ts),
        )
        renewed = _iso_after_minutes(LEASE_MINUTES)
        updated = conn.execute(
            "UPDATE tasks SET updated_at=?, "
            "expires_at=CASE WHEN status='in_progress' THEN ? ELSE expires_at END WHERE id=?",
            (ts, renewed, tid),
        ).rowcount if tid else 0
        status_row = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone() if tid else None
        md_warning = _sync_task_md(conn, db=db) if md else None

    out = {"ok": True, "event_id": cur.lastrowid, "created_at": ts}
    if tag_text:
        out["tags"] = _split_tags(tag_text)
    if tag_warnings:
        out["warnings"] = tag_warnings
    if md_warning:
        out["md_warning"] = md_warning
    if tid and not updated:
        out["warning"] = f"task {tid} 不存在，事件已记录但未更新时间戳（先 claim_task 再 append_event）"
    elif status_row:
        out["task_status"] = status_row["status"]
        if status_row["status"] == "in_progress":
            out["lease_renewed_to"] = renewed          # 隐式续租：写事件 = 我还活着
    return out


def complete_task(task_id: str, session_id: str, summary: str = "",
                  status: str = "done", force: bool = False,
                  evidence: str = "", *, db: Path | None = None) -> dict:
    tid = _norm_task_id(task_id)
    sid = _norm_session(session_id)
    st = str(status or "").strip().lower()
    if st not in ("done", "blocked"):
        raise InputError("status 只能是 'done' 或 'blocked'")
    text = _redact_secrets(_norm_summary(summary, MAX_SUMMARY_CHARS))
    proof = _redact_secrets(_norm_summary(evidence, MAX_EVIDENCE_CHARS, "evidence"))
    ts = now_iso()

    with write_tx(db) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "not_found",
                    "message": f"任务 {tid} 不存在（先 claim_task 创建）"}
        if row["owner_session"] and row["owner_session"] != sid and not force:
            return {
                "ok": False, "reason": "ownership_mismatch",
                "message": f"任务 {tid} 属于 {row['owner_session']}；确需代其收尾请传 force=true",
                "holder": {"task_id": tid, "session_id": row["owner_session"]},
                "task": _task_public(row),
            }

        released = json.loads(row["locked_files"] or "[]")
        conn.execute(
            "UPDATE tasks SET status=?, summary=?, locked_files='[]', expires_at=NULL, "
            "evidence=CASE WHEN ?<>'' THEN ? ELSE evidence END, updated_at=? WHERE id=?",
            (st, text or row["summary"], proof, proof, ts, tid),
        )
        fresh = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        event_id = conn.execute(
            "INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
            "VALUES(?,?,?,?,?)",
            (sid, tid, text or f"任务标记为 {st}", "[]", ts),
        ).lastrowid
        md_warning = _sync_task_md(conn, db=db)          # COMMIT 前最后一行

    out = {
        "ok": True,
        "action": "completed" if st == "done" else "blocked",
        "task": _task_public(fresh),
        "released_files": released,
        "event_id": event_id,
        "forced": bool(force and row["owner_session"] and row["owner_session"] != sid),
    }
    if md_warning:
        out["md_warning"] = md_warning
    return out


# ---------------------------------------------------------------------------
# 第 2 层：决策账本（全局事实/口径） · 跨会话的"唯一真相"
# ---------------------------------------------------------------------------
def set_decision(key: str, value: str | None = None, rationale: str = "", session_id: str = "",
                 pinned: bool | None = None, *, db: Path | None = None,
                 tags=None, md: bool = True, scope: str = "local") -> dict:
    """写入/更新一条决策事实。同 key 覆盖并把 version +1，同时留一条 [DECISION] 事件。

    v2.2.1 冷热分级：
    - 传 value → 正常新增/覆写；pinned 未指定时，新增默认热(1)、覆写沿用原状态；
    - 不传 value 但指定 pinned → **只切换冷热**：保留 value/rationale，不归档历史、不递增 version。

    v3.0：`tags` 用于全局规则路由；`md=False` 时不写 TASK.md（写全局库必须关掉）。
    v3.1：覆写时回显 `overwrote`；`scope="global"` 才允许 `general` 标签；未知标签回 `warnings`。
    """
    k = str(key or "").strip()
    if not k:
        raise InputError("key 不能为空（如 model.backbone）")
    k = _norm_summary(k, 120, "key")
    has_value = str(value or "").strip() != ""
    sid = _norm_session(session_id)
    tag_text, tag_warnings = _prepare_tags(tags, scope=scope, what="decision")
    ts = now_iso()

    if not has_value:
        if pinned is None:
            raise InputError("value 不能为空（或至少传 pinned= 用于切换冷热）")
        # 仅切换冷热态：必须已存在，否则没有可切换的对象
        with write_tx(db) as conn:
            old = conn.execute("SELECT * FROM decisions WHERE key=?", (k,)).fetchone()
            if old is None:
                return {"ok": False, "reason": "not_found",
                        "message": f"决策 {k} 不存在；先写入 value 再切换冷热"}
            new_pin = 1 if pinned else 0
            if tag_text is None:
                conn.execute("UPDATE decisions SET pinned=? WHERE key=?", (new_pin, k))
            else:
                conn.execute("UPDATE decisions SET pinned=?, tags=? WHERE key=?",
                             (new_pin, tag_text, k))
            row = conn.execute("SELECT * FROM decisions WHERE key=?", (k,)).fetchone()
            event_id = conn.execute(
                "INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
                "VALUES(?,?,?,?,?)",
                (sid, None, _clip(f"[DECISION_PIN] {k}={new_pin}", MAX_EVENT_SUMMARY_CHARS),
                 "[]", ts),
            ).lastrowid
            md_warning = _sync_task_md(conn, db=db) if md else None
        out = {"ok": True, "decision": _decision_public(row), "event_id": event_id,
               "created": False, "pinned_changed": True}
        if tag_warnings:
            out["warnings"] = tag_warnings
        if md_warning:
            out["md_warning"] = md_warning
        return out

    v = _redact_secrets(_norm_summary(value, 2000, "value"))
    if not v:
        raise InputError("value 不能为空")
    why = _redact_secrets(_norm_summary(rationale, 500, "rationale"))
    note = _clip(f"[DECISION] {k}={v}" + (f" ({why})" if why else ""), MAX_EVENT_SUMMARY_CHARS)

    with write_tx(db) as conn:
        # v2.2：覆写前把旧行整条归档，UPSERT 不再吞掉历史值
        old = conn.execute("SELECT * FROM decisions WHERE key=?", (k,)).fetchone()
        overwrote = None
        if old is not None:
            overwrote = {"old_value": old["value"], "updated_at": old["updated_at"]}
            conn.execute(
                "INSERT INTO decision_history(key,value,rationale,version,updated_by,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (old["key"], old["value"], old["rationale"], old["version"],
                 old["updated_by"], old["updated_at"]),
            )
        if pinned is None:
            new_pin = int(old["pinned"]) if old is not None and "pinned" in old.keys() else 1
        else:
            new_pin = 1 if pinned else 0
        if tag_text is None:
            tag_text = _join_tags(old["tags"]) if old is not None and "tags" in old.keys() else ""
        conn.execute(
            "INSERT INTO decisions(key,value,rationale,updated_by,updated_at,version,pinned,tags) "
            "VALUES(?,?,?,?,?,1,?,?) ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value, rationale=excluded.rationale, updated_by=excluded.updated_by, "
            "updated_at=excluded.updated_at, pinned=excluded.pinned, tags=excluded.tags, "
            "version=decisions.version+1",
            (k, v, why or None, sid, ts, new_pin, tag_text),
        )
        row = conn.execute("SELECT * FROM decisions WHERE key=?", (k,)).fetchone()
        event_id = conn.execute(
            "INSERT INTO events(session_id,task_id,summary,files_changed,created_at) "
            "VALUES(?,?,?,?,?)", (sid, None, note, "[]", ts),
        ).lastrowid
        md_warning = _sync_task_md(conn, db=db) if md else None

    out = {"ok": True, "decision": _decision_public(row), "event_id": event_id,
           "created": row["version"] == 1}
    if overwrote is not None:
        out["overwrote"] = overwrote
    if tag_warnings:
        out["warnings"] = tag_warnings
    if md_warning:
        out["md_warning"] = md_warning
    return out


# ---------------------------------------------------------------------------
# 第 3 层：情景检索（决策 LIKE + 事件 FTS5，语法出错自动降级 LIKE）
# ---------------------------------------------------------------------------
def _event_public(row) -> dict:
    try:
        files = json.loads(row["files_changed"] or "[]")
    except json.JSONDecodeError:
        files = []
    item = {
        "id": row["id"],
        "session_id": row["session_id"],
        "task_id": row["task_id"],
        "summary": _clip(row["summary"], 120),
        "created_at": row["created_at"],
    }
    keys = row.keys()
    tags = _split_tags(row["tags"], limit=MAX_TAGS + 1) if "tags" in keys else []
    if tags:
        item["tags"] = tags
    if files:
        item["files_changed"] = files[:5] + ([f"+{len(files) - 5}"] if len(files) > 5 else [])
    return item


def _history_public(row) -> dict:
    keys = row.keys()
    item = {
        "key": row["key"],
        "value": _clip(row["value"], 120),
        "rationale": _clip(row["rationale"], 80) if row["rationale"] else None,
        "version": row["version"],
        "updated_at": row["updated_at"],
        "history": True,
    }
    if "tags" in keys and row["tags"]:
        item["tags"] = _split_tags(row["tags"], limit=MAX_TAGS + 1)
    return item


# ---------------------------------------------------------------------------
# v3.0 第 3 层：双层冷检索（trigram 子串 + <3 字符 LIKE 兜底 + 全局回退）
# ---------------------------------------------------------------------------
def _search_scope(conn: sqlite3.Connection, q: str, limit: int, *,
                  tag: str | None = None,
                  allowed: set[str] | None = None,
                  strict_general: bool = False,
                  include_deprecated: bool = False):
    """在单个库里检索：事件 FTS / 决策 FTS / 决策历史 LIKE，可选标签精确过滤。

    trigram 对 <3 字符的查询无法分词，直接退回 LIKE；FTS 语法或表缺失同样兜底。
    只给 tag 不给关键词时，按标签精确召回（历史表没有 tags，不参与）。
    v3.2：默认排除 `deprecated`；FTS 排序用 bm25 分档后按时间近优先。
    返回 (decisions, events, history, mode)。
    """
    like = f"%{q}%"
    tag_key = str(tag or "").strip().casefold()
    fetch = min(MAX_SEARCH_LIMIT, max(limit, limit * 3))
    decs, events, history = [], [], []
    mode = "like"

    if q:
        if len(q) >= 3:
            phrase = '"' + q.replace('"', '""') + '"'
            try:
                decs = conn.execute(
                    "SELECT d.* FROM decisions_fts JOIN decisions d "
                    "ON d.rowid = decisions_fts.rowid WHERE decisions_fts MATCH ? "
                    "ORDER BY round(bm25(decisions_fts), 1) ASC, d.updated_at DESC LIMIT ?",
                    (phrase, fetch)
                ).fetchall()
                events = conn.execute(
                    "SELECT e.id, e.session_id, e.task_id, e.summary, e.files_changed, e.created_at, e.tags "
                    "FROM events_fts JOIN events e ON e.id = events_fts.rowid "
                    "WHERE events_fts MATCH ? "
                    "ORDER BY round(bm25(events_fts), 1) ASC, e.created_at DESC LIMIT ?",
                    (phrase, fetch)
                ).fetchall()
                mode = "fts"
            except sqlite3.OperationalError:
                decs, events, mode = [], [], "like"

        # 0 命中或短词：LIKE 兜底（中文 2 字、带空格的整句都靠这一步）
        if not decs and not events:
            decs = conn.execute(
                "SELECT * FROM decisions WHERE key LIKE ? OR value LIKE ? OR rationale LIKE ? "
                "ORDER BY updated_at DESC LIMIT ?", (like, like, like, fetch)
            ).fetchall()
            events = conn.execute(
                "SELECT id, session_id, task_id, summary, files_changed, created_at, tags FROM events "
                "WHERE summary LIKE ? OR files_changed LIKE ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (like, like, fetch)
            ).fetchall()
            if mode != "fts":
                mode = "like"

        history = conn.execute(
            "SELECT * FROM decision_history WHERE key LIKE ? OR value LIKE ? OR rationale LIKE ? "
            "ORDER BY id DESC LIMIT ?", (like, like, like, fetch)
        ).fetchall()
    else:
        # 只有 --tag：按标签精确召回，不做全文匹配
        decs = conn.execute(
            "SELECT * FROM decisions ORDER BY updated_at DESC LIMIT ?", (fetch,)
        ).fetchall()
        events = conn.execute(
            "SELECT id, session_id, task_id, summary, files_changed, created_at, tags "
            "FROM events ORDER BY created_at DESC, id DESC LIMIT ?", (fetch,)
        ).fetchall()
        mode = "tag"

    if tag_key:
        def keep(row) -> bool:
            tags = row["tags"] if "tags" in row.keys() else ""
            return tag_key in {t.casefold() for t in
                               _split_tags(tags, limit=MAX_TAGS + 1)}
        decs = [d for d in decs if keep(d)]
        events = [e for e in events if keep(e)]
        history = []            # decision_history 不存 tags，标签检索不覆盖它

    if allowed is not None:
        decs = [d for d in decs
                if _tags_allowed(d["tags"] if "tags" in d.keys() else "", allowed,
                                 strict_general=strict_general)]
        events = [e for e in events
                  if _tags_allowed(e["tags"] if "tags" in e.keys() else "", allowed,
                                   strict_general=strict_general)]
    if not include_deprecated:
        def live(row) -> bool:
            tags = row["tags"] if "tags" in row.keys() else ""
            return DEPRECATED_TAG not in {t.casefold() for t in
                                          _split_tags(tags, limit=MAX_TAGS + 1)}
        decs = [d for d in decs if live(d)]
        events = [e for e in events if live(e)]
        if history:
            # v3.2 收口：现行决策已 deprecated 时，其归档历史默认一并排除
            keys = sorted({h["key"] for h in history})
            dead: set[str] = set()
            try:
                marks = ",".join("?" * len(keys))
                rows = conn.execute(
                    f"SELECT key, tags FROM decisions WHERE key IN ({marks})", keys
                ).fetchall()
                dead = {
                    r["key"] for r in rows
                    if DEPRECATED_TAG in {t.casefold() for t in
                                          _split_tags(r["tags"], limit=MAX_TAGS + 1)}
                }
            except sqlite3.Error:
                dead = set()
            history = [h for h in history if h["key"] not in dead]

    return decs[:limit], events[:limit], history[:limit], mode


def _enforce_search_budget(result: dict, cap: int = SEARCH_BUDGET_BYTES) -> dict:
    """search 输出硬裁剪到 ≤1024 B：历史 → 文本 → 事件 → 决策，逐级丢尾。"""
    def size() -> int:
        return len(dumps(result).encode("utf-8"))

    if size() <= cap:
        return result
    result.setdefault("meta", {})["trimmed"] = True

    while size() > cap and result.get("history"):
        result["history"].pop()
    for item in result.get("decisions", []) + result.get("events", []):
        for field in ("summary", "value", "rationale"):
            if item.get(field):
                item[field] = _clip(item[field], 40)
    while size() > cap and result.get("events"):
        result["events"].pop()
    while size() > cap and result.get("decisions"):
        result["decisions"].pop()
    while size() > cap and result.get("history"):
        result["history"].pop()
    return result


def _date_prefix(ts) -> str:
    text = str(ts or "")
    return text[:10] if len(text) >= 10 else "0000-00-00"


def _dated_decisions(rows) -> list[dict]:
    out = []
    for row in rows:
        item = _decision_public(row)
        day = _date_prefix(row["updated_at"])
        item["date"] = day
        item["value"] = f"[{day}] {item['value']}"
        out.append(item)
    return out


def _dated_events(rows) -> list[dict]:
    out = []
    for row in rows:
        item = _event_public(row)
        day = _date_prefix(row["created_at"])
        item["date"] = day
        item["summary"] = f"[{day}] {item['summary']}"
        out.append(item)
    return out


def _dated_history(rows) -> list[dict]:
    out = []
    for row in rows:
        item = _history_public(row)
        day = _date_prefix(row["updated_at"])
        item["date"] = day
        item["value"] = f"[{day}] {item['value']}"
        out.append(item)
    return out


def search_memory(query: str = "", limit: int = 10, *, db: Path | None = None,
                  scope: str = "auto", workspace: Path | None = None,
                  tags=None, tag: str | None = None,
                  include_deprecated: bool = False) -> dict:
    """双层检索：默认先局部冷区，0 命中且未指定 --local 时回退全局（按标签过滤）。

    v3.1：支持只给 `tag`（精确标签召回，无需关键词），也可与关键词组合过滤。
    v3.2：默认排除 `deprecated`；结果摘要带 `[YYYY-MM-DD]` 日期前缀。
    """
    q = str(query or "").strip()
    tag = str(tag or "").strip()
    if not q and not tag:
        raise InputError("query 与 tag 至少给一个")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise InputError("limit 必须是整数")
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    sc = str(scope or "auto").strip().lower()
    if sc not in ("auto", "local", "global"):
        raise InputError("scope 只能是 auto / local / global")

    ws = Path(workspace) if workspace is not None else workspace_dir(db)
    detected = _split_tags(tags) if tags is not None else detect_tags(ws)
    detected_set = set(detected)
    meta: dict = {"detected_tags": detected}
    if tag:
        meta["tag"] = tag
    decs, events, history = [], [], []
    mode, source = "like", "local"

    if sc in ("auto", "local"):
        with read_snapshot(db) as conn:
            decs, events, history, mode = _search_scope(
                conn, q, limit, tag=tag or None,
                include_deprecated=include_deprecated)
    local_hits = len(decs) + len(events) + len(history)

    if sc == "global" or (sc == "auto" and local_hits == 0):
        if global_disabled(ws):
            meta["global_disabled"] = True
            source = "global" if sc == "global" else "local"
        else:
            gpath = global_db_path()
            if not gpath.exists():
                meta["global_available"] = False
                source = "global" if sc == "global" else "local"
            else:
                try:
                    with read_snapshot(gpath) as conn:
                        # 带 tag 时按标签精确召回，不再受 detected_tags 路由限制；
                        # 纯关键词回退仍保持项目标签过滤（避免跨栈噪音）。
                        gd, ge, gh, gm = _search_scope(
                            conn, q, limit, tag=tag or None,
                            allowed=(None if tag else detected_set),
                            include_deprecated=include_deprecated)
                    meta["global_available"] = True
                    if sc == "global" or gd or ge or gh:
                        decs, events, history = gd, ge, gh
                        mode, source = gm, "global"
                except sqlite3.DatabaseError as exc:
                    meta.setdefault("warnings", []).append("global_db_corrupt")
                    meta["global_error"] = f"{type(exc).__name__}: {exc}"
                    source = "global" if sc == "global" else "local"
                except (sqlite3.Error, OSError) as exc:
                    meta["global_error"] = f"{type(exc).__name__}: {exc}"
                    source = "global" if sc == "global" else "local"

    result = {
        "ok": True,
        "query": _clip(q, 120),
        "mode": mode,
        "scope": source,
        "decisions": _dated_decisions(decs),
        "history": _dated_history(history),
        "events": _dated_events(events),
        "counts": {"decisions": len(decs), "events": len(events), "history": len(history)},
        "meta": meta,
    }
    return _enforce_search_budget(result)


# ---------------------------------------------------------------------------
# v3.0 全局库：内核兜底 + 标签路由快照 + 分桶预算 + 升格
# ---------------------------------------------------------------------------
def _read_kernel_version(path: Path) -> tuple[int, ...]:
    """只读文件头 512 B 解析 `SERVER_VERSION`；缺失/不可解析返回空元组。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(512)
    except OSError:
        return ()
    match = re.search(r"SERVER_VERSION\s*=\s*[\"']([0-9]+(?:\.[0-9]+)*)", head)
    if not match:
        return ()
    try:
        return tuple(int(part) for part in match.group(1).split("."))
    except ValueError:
        return ()


def _version_ge(left: tuple[int, ...], right: tuple[int, ...]) -> bool:
    """补齐位数后比较版本元组（(3,2) >= (3,2,0)）。"""
    size = max(len(left), len(right))
    return (tuple(left) + (0,) * (size - len(left)) >=
            tuple(right) + (0,) * (size - len(right)))


def _deploy_kernel_locked() -> None:
    """在 `~/.agent/server.py` 的就地覆写（调用方必须已持有 global.db 写锁）。

    不用 `os.replace`/临时文件重命名；直接覆写并 flush/fsync，避免沙箱红线。
    """
    target = global_kernel_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    try:
        if source == target.resolve():
            return
    except OSError:
        pass
    text = source.read_text(encoding="utf-8")
    with open(target, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def _db_readable(path: Path) -> bool:
    """轻量探测：能打开并能读 sqlite_master 才算健康（损坏库不触发自愈覆盖）。"""
    conn = None
    try:
        conn = sqlite3.connect(str(path))
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def ensure_global() -> dict:
    """幂等确保全局库 + 内核就位；家目录不可写时不抛异常，返回降级标记。

    v3.2 补丁：内核部署放在 `global.db` 的 `BEGIN IMMEDIATE` 持锁窗口内，避免多窗口
    并发写坏脚本；只升不降（现有版本 >= 当前内核版本时保留）。
    返回字段：already_exists / created / kernel_updated / db_path / kernel_path /
             global_init_skipped / reason。
    """
    path = global_db_path()
    kernel = global_kernel_path()
    db_existed = path.exists()
    kernel_existed = kernel.exists()
    current = SERVER_VERSION_TUPLE
    old = _read_kernel_version(kernel) if kernel_existed else ()
    if (db_existed and kernel_existed and old and _version_ge(old, current)
            and _db_readable(path)):
        return {
            "already_exists": True,
            "created": False,
            "kernel_updated": False,
            "db_path": str(path),
            "kernel_path": str(kernel),
            "global_init_skipped": False,
        }
    updated = False
    try:
        init_db(path)                                  # 建库/迁移（幂等）
        with write_tx(path):                           # 持锁窗口内做文件部署
            old = _read_kernel_version(kernel) if kernel.exists() else ()
            if (not kernel.exists()) or (not old) or (not _version_ge(old, current)):
                _deploy_kernel_locked()
                updated = True
    except sqlite3.DatabaseError as exc:
        msg = f"{type(exc).__name__}: {exc}"
        lower = msg.lower()
        corrupt = ("not a database" in lower or "malformed" in lower
                   or "file is encrypted" in lower or "database disk image" in lower)
        log(f"全局库初始化跳过（{path}）：{msg}")
        return {
            "already_exists": False,
            "created": False,
            "kernel_updated": False,
            "db_path": str(path),
            "kernel_path": str(kernel),
            "global_init_skipped": True,
            "reason": "global_db_corrupt" if corrupt else "global_unavailable",
            "message": msg,
        }
    except (PermissionError, OSError, sqlite3.OperationalError) as exc:
        msg = f"{type(exc).__name__}: {exc}"
        log(f"全局库初始化跳过（{path}）：{msg}")
        return {
            "already_exists": False,
            "created": False,
            "kernel_updated": False,
            "db_path": str(path),
            "kernel_path": str(kernel),
            "global_init_skipped": True,
            "reason": "global_unavailable",
            "message": msg,
        }
    return {
        "already_exists": False,
        "created": not db_existed,
        "kernel_updated": updated,
        "db_path": str(path),
        "kernel_path": str(kernel),
        "global_init_skipped": False,
    }


def init_global_db() -> Path:
    """写全局前的严格入口：建库 + 部署内核；不可写时抛 GlobalWriteError。"""
    info = ensure_global()
    if info.get("global_init_skipped"):
        raise _global_write_error(
            OSError(info.get("message", "global unavailable")), global_db_path())
    return Path(info["db_path"])


def _ensure_gitignore(ws: Path) -> tuple[bool, str | None]:
    """幂等补齐 `.agent/` 与 `TASK.md`；返回 (是否更新, warning)。

    追加写，不 rename/不删除；兼容 UTF-8 BOM 去重与无末尾换行的旧文件；
    只读文件不清空、不影响 `state.db` 初始化，仅返回 warning。
    """
    git_dir = ws / ".git"
    gi = ws / ".gitignore"
    if not git_dir.exists() and not gi.exists():
        return False, None
    try:
        text = gi.read_text(encoding="utf-8-sig") if gi.exists() else ""
    except OSError:
        return False, "gitignore_read_failed"
    lines = {ln.strip() for ln in text.splitlines()}
    missing = [ln for ln in (".agent/", "TASK.md") if ln not in lines]
    if not missing:
        return False, None
    prefix = "" if (text == "" or text.endswith("\n")) else "\n"
    try:
        with open(gi, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(prefix + "\n".join(missing) + "\n")
    except PermissionError:
        return False, "gitignore_not_writable"
    except OSError:
        return False, "gitignore_write_failed"
    return True, None


def init_local_workspace(*, update_gitignore: bool = True,
                         local_only: bool = False,
                         harness: str | None = None,
                         workspace_root: Path | None = None) -> dict:
    """预建局部空库（不写 TASK.md）；已存在时只做无损 Schema 检查。

    v3.3：支持当轮签发 session_id / cli_prefix；家目录与磁盘根目录一律拒绝。
    默认顺手 `ensure_global()`（`--local-only` / `no-global` 可关）。
    """
    if workspace_root is not None:
        ws = Path(workspace_root).expanduser().resolve()
        path = ws / GLOBAL_DIR / "state.db"
    else:
        path = db_path()
        ws = workspace_dir(path)
    if is_unsafe_workspace_root(ws):
        raise UnsafeRootError(ws)

    existed = path.exists()
    init_db(path)
    gi_updated, gi_warning = (_ensure_gitignore(ws) if update_gitignore
                              else (False, None))

    result = {
        "ok": True,
        "scope": "local",
        "db_path": str(path),
        "workspace_root": str(ws),
        "already_exists": existed,
        "gitignore_updated": bool(gi_updated),
        "session_id": _mint_session_id(None, harness, "cli"),
        "cli_prefix": cli_prefix_for(ws),
    }
    if gi_warning:
        result["warnings"] = [gi_warning]
    if local_only or global_disabled(ws):
        result["global_auto_init"] = False
        result["global_init_skipped"] = False
        return result
    info = ensure_global()
    result["global_auto_init"] = True
    result["global_init_skipped"] = bool(info.get("global_init_skipped"))
    result["global_created"] = bool(info.get("created"))
    result["global_db_path"] = info.get("db_path")
    if info.get("global_init_skipped"):
        result["reason"] = info.get("reason", "global_unavailable")
        result["message"] = info.get("message", "")
    return result


def init_global_workspace() -> dict:
    """显式预建机器级全局空库；家目录不可写时仍然 exit 3（严格模式）。"""
    path = global_db_path()
    info = ensure_global()
    if info.get("global_init_skipped"):
        raise _global_write_error(
            OSError(info.get("message", "global unavailable")), path)
    return {
        "ok": True,
        "scope": "global",
        "db_path": str(path),
        "already_exists": bool(info.get("already_exists")),
        "kernel_path": str(global_kernel_path()),
    }


def _cold_tags(conn: sqlite3.Connection) -> list[str]:
    """冷区标签目录：按出现频次取前 N 个去重标签（只暴露主题词，不塞正文）。"""
    counts: dict[str, int] = {}
    for table, order in (("decisions", "updated_at"), ("events", "id")):
        try:
            rows = conn.execute(
                f"SELECT tags FROM {table} WHERE tags<>'' ORDER BY {order} DESC LIMIT ?",
                (GLOBAL_TAG_SCAN,),
            ).fetchall()
        except sqlite3.Error:
            continue
        for r in rows:
            for tag in _split_tags(r["tags"]):
                counts[tag] = counts.get(tag, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))
    return [tag for tag, _ in ranked][:MAX_TAGS]


def _cold_tags_safe(db: Path | None) -> list[str]:
    path = Path(db) if db is not None else db_path()
    if not path.exists():
        return []
    try:
        with read_snapshot(path) as conn:
            return _cold_tags(conn)
    except sqlite3.Error:
        return []


def _cold_index_line(ws: Path, detected: list[str], global_loaded: bool,
                     db: Path | None = None, *,
                     global_tags: list[str] | None = None) -> str:
    local_tags = _cold_tags_safe(db)
    if global_tags is None:
        global_tags = (_cold_tags_safe(global_db_path())
                       if (global_loaded and not global_disabled(ws)) else [])
    parts: list[str] = []
    if local_tags:
        parts.append("local=[" + ",".join(local_tags) + "]")
    if global_tags:
        parts.append("global=[" + ",".join(global_tags) + "]")
    return ("cold_index: " + " | ".join(parts)) if parts else ""


def _global_snapshot(detected: list[str], fingerprint: bool, *,
                     db: Path | None = None) -> dict | None:
    """全局热快照：只取 pinned=1，并按工程指纹 / detected_tags 过滤。"""
    with read_snapshot(db) as conn:
        rows = conn.execute(
            "SELECT key, value, rationale, version, tags, updated_at FROM decisions "
            "WHERE pinned=1 ORDER BY updated_at DESC LIMIT 24"
        ).fetchall()
    picked = []
    for r in rows:
        if not _tags_allowed(r["tags"], set(detected), strict_general=not fingerprint):
            continue
        picked.append({
            "key": r["key"],
            "value": _clip(r["value"], STATE_TEXT_CHARS),
            "version": r["version"],
            "tags": _split_tags(r["tags"]),
        })
        if len(picked) >= MAX_STATE_DECISIONS:
            break
    if not picked:
        return None
    return {"decisions": picked, "meta": {"total": len(picked)}}


def _enforce_global_budget(gs: dict, cap: int = GLOBAL_BUDGET_BYTES) -> dict | None:
    def size() -> int:
        return len(dumps(gs).encode("utf-8"))

    if size() <= cap:
        return gs
    gs.setdefault("meta", {})["trimmed"] = True
    dec = gs.get("decisions", [])
    for d in dec:
        d.pop("rationale", None)
        d.pop("tags", None)
    while dec and size() > cap:
        dec.pop()
    if not dec:
        return None
    for d in dec:
        d["value"] = _clip(d["value"], 30)
    while dec and size() > cap:
        dec.pop()
    return gs if dec else None


def _fit_resume_budget(local: dict, gs: dict | None, cold: str):
    """总预算兜底：先丢局部事件/完工/决策/任务，再丢冷目录，最后才丢全局桶。"""
    def total() -> int:
        return (len(dumps(local).encode("utf-8"))
                + (len(dumps(gs).encode("utf-8")) if gs else 0)
                + len(cold.encode("utf-8")))

    for key in ("events", "recent_done", "decisions", "tasks"):
        arr = local.get(key) or []
        while total() > STATE_BUDGET_BYTES and len(arr) > 1:
            arr.pop()
    if total() > STATE_BUDGET_BYTES and cold:
        cold = ""
    if total() > STATE_BUDGET_BYTES and gs:
        gs = None
    if total() > STATE_BUDGET_BYTES:
        for key in ("events", "recent_done", "decisions", "tasks"):
            local[key] = []
    return local, gs, cold


def build_resume_snapshot(session_id: str, session_source: str = "minted",
                          limit_events: int = MAX_STATE_EVENTS_DEFAULT, *,
                          db: Path | None = None, ws: Path | None = None,
                          fingerprint: bool | None = None,
                          harness: str | None = None,
                          ws_root: Path | None = None,
                          resolved_from: str | None = None,
                          create_local: bool = True) -> dict:
    """开局热快照：工程指纹门禁 → 标签路由 → 512/1536 分桶 → 冷区目录。

    v3.2：空态判定（local_empty / global_empty）；局部空库不输出空白板块；
    `harness` 并入 detected_tags，用于跨 Harness 的全局规则路由。
    `create_local=False` 时未纳管目录严格只读，绝不创建 `.agent/` 或 `state.db`。
    """
    workspace_root: Path | None = None
    if ws is None and db is None:
        raw = os.environ.get("AGENT_STATE_DB") or os.environ.get("STATE_DB")
        if raw:
            db = Path(raw).expanduser().resolve()
            ws = workspace_dir(db)
        elif ws_root is not None:
            workspace_root = Path(ws_root).expanduser().resolve()
            ws = workspace_root
            db = workspace_root / GLOBAL_DIR / "state.db"
        else:
            workspace_root, resolved_from = resolve_workspace_root(
                Path.cwd(), allow_merge=_ALLOW_MERGE)
            db = workspace_root / GLOBAL_DIR / "state.db"
            ws = workspace_root
    elif ws is None:
        ws = workspace_dir(db)
    elif db is None:
        db = Path(ws) / GLOBAL_DIR / "state.db"
    ws = Path(ws)
    if workspace_root is None:
        workspace_root = Path(ws)
    if fingerprint is None:
        fingerprint = has_engineering_fingerprint(ws)
    detected = detect_tags(ws)
    client = str(harness or "").strip().casefold()
    if client and client not in detected:
        detected.append(client)

    warnings: list[str] = []
    local_db_existed = Path(db).exists()
    if not local_db_existed and create_local:
        init_db(db)                                # 兼容旧行为：resume 可顺手建库
        local_db_existed = True
    if local_db_existed:
        init_db(db)                                # 只迁移已存在的库；未纳管目录不建库
        with read_snapshot(db) as conn:
            local_total = int(conn.execute(
                "SELECT (SELECT COUNT(*) FROM tasks)"
                " + (SELECT COUNT(*) FROM decisions)"
                " + (SELECT COUNT(*) FROM events)").fetchone()[0])
    else:
        local_total = 0
    local_empty = local_total == 0

    if local_empty:
        local: dict = {}
        local_dec_before = local_done_before = 0
    else:
        # 先按大上限取全量候选，再由分桶预算裁剪：这样 truncated 计数才准确
        local = get_workspace_state(limit_events, db=db, max_bytes=1 << 20)
        local_dec_before = len(local.get("decisions") or [])
        local_done_before = len(local.get("recent_done") or [])

    gs = None
    global_loaded = False
    global_candidates = 0
    if not global_disabled(ws):
        gpath = global_db_path()
        if gpath.exists():                         # 只读：全局库由 init/首次 --global 写创建
            try:
                gs = _global_snapshot(detected, fingerprint, db=gpath)
                global_loaded = True
                global_candidates = len((gs or {}).get("decisions") or [])
            except sqlite3.DatabaseError as exc:
                warnings.append("global_db_corrupt")
                log(f"全局库损坏，已降级跳过：{exc}")
            except (sqlite3.Error, OSError) as exc:
                warnings.append("global_read_error")
                log(f"全局快照不可用：{exc}")
    global_tags = (_cold_tags_safe(global_db_path())
                   if (global_loaded and not global_disabled(ws)) else [])
    if gs:
        gs = _enforce_global_budget(gs, GLOBAL_BUDGET_BYTES)

    cold = _cold_index_line(ws, detected, global_loaded, db=db, global_tags=global_tags)
    cold_bytes = len(cold.encode("utf-8"))
    if not local_empty:
        if gs:
            gb = len(dumps(gs).encode("utf-8"))
            avail = max(512, STATE_BUDGET_BYTES - gb - cold_bytes)
            local = _enforce_state_budget(local, min(LOCAL_BUDGET_BYTES, avail))
        else:
            local = _enforce_state_budget(local, max(512, STATE_BUDGET_BYTES - cold_bytes))
        local, gs, cold = _fit_resume_budget(local, gs, cold)

    local_trunc = ((local_dec_before - len(local.get("decisions") or []))
                   + (local_done_before - len(local.get("recent_done") or [])))
    global_trunc = (global_candidates - len((gs or {}).get("decisions") or []))
    truncated = max(0, local_trunc) + max(0, global_trunc)

    global_empty = (not global_loaded) or (gs is None and not global_tags)
    managed = bool(local_db_existed)
    managed_empty = managed and local_empty and global_empty
    stub_line = _managed_stub(session_id) if (managed and local_empty) else ""
    global_present = global_loaded and (gs is not None or bool(global_tags))
    local_limit = LOCAL_BUDGET_BYTES if global_present else STATE_BUDGET_BYTES
    local_bytes = 0 if local_empty else len(dumps(local).encode("utf-8"))

    budget = {
        "local_bytes": local_bytes,
        "global_bytes": len(dumps(gs).encode("utf-8")) if gs else 0,
        "cold_index_bytes": len(cold.encode("utf-8")),
        "limit": STATE_BUDGET_BYTES,
        "truncated": truncated,
        "local_limit": local_limit,
    }
    budget["total_bytes"] = budget["local_bytes"] + budget["global_bytes"] + budget["cold_index_bytes"]
    budget_line = (f"budget: global {budget['global_bytes']}/512B | "
                   f"local {budget['local_bytes']}/{local_limit}B "
                   f"({truncated} truncated)")
    return {
        "ok": True,
        "session_id": session_id,
        "session_source": session_source,
        "workspace_root": str(workspace_root),
        "resolved_from": resolved_from,
        "state": None if local_empty else local,
        "global": gs,
        "local_empty": local_empty,
        "global_empty": global_empty,
        "managed_empty": managed_empty,
        "stub_line": stub_line,
        "warnings": warnings,
        "tags": {"detected": detected, "fingerprint": fingerprint},
        "cold_index": cold,
        "budget": budget,
        "budget_line": budget_line,
    }


def _managed_stub(session_id: str) -> str:
    """已纳管空库的单行存根（≤120 B），让模型知道记忆已启用且拿到 session_id。"""
    line = (f"managed_empty: session={session_id} | "
            "write via .\\s.cmd claim/decide/event (local) or --global")
    if len(line.encode("utf-8")) > 120:
        line = f"managed_empty: session={session_id} | use .\\s.cmd"
    return line[:120]


def _global_write_error(exc: BaseException, path: Path) -> GlobalWriteError:
    return GlobalWriteError(
        f"全局库不可写（{path}）：{type(exc).__name__}: {exc}；"
        "降级方案：先写入局部库并加 --tags \"candidate-global\" 暂存，"
        "恢复后用 s.cmd promote --flush-candidates 批量升格")


def _global_ready() -> Path:
    """写全局前的准备：部署兜底内核 + 建库；失败给可操作的降级提示。"""
    path = global_db_path()
    try:
        return init_global_db()
    except (OSError, sqlite3.OperationalError) as exc:
        raise _global_write_error(exc, path) from exc


def _run_global_write(fn, *args, **kwargs):
    """在全局库上执行一次写操作；权限类失败统一转成 GlobalWriteError。"""
    gpath = _global_ready()
    try:
        return fn(*args, db=gpath, md=False, **kwargs)
    except (PermissionError, OSError) as exc:
        raise _global_write_error(exc, gpath) from exc


def promote_record(record_type: str, ident, *, tags=None, session_id: str = "",
                   db: Path | None = None, pin: bool = False) -> dict:
    """把局部踩坑/决策重新脱敏后升格进全局库（一键沉淀为跨项目资产）。

    v3.1：升格决策默认冷态（pinned=0），只有显式 `pin=True` 才进全局热桶。
    """
    rt = str(record_type or "").strip().lower()
    if rt in ("decide", "decision"):
        rt = "decide"
    elif rt == "event":
        rt = "event"
    else:
        raise InputError("type 只能是 decide 或 event")
    sid = _norm_session(session_id or "s-promote")
    gpath = _global_ready()

    if rt == "decide":
        key = str(ident or "").strip()
        if not key:
            raise InputError("--id 不能为空（决策的 key）")
        with read_snapshot(db) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE key=?", (key,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "not_found", "message": f"局部决策 {key} 不存在"}
        tag_text = _join_tags(tags) if tags else _join_tags(
            row["tags"] if "tags" in row.keys() else "")
        out = set_decision(row["key"], row["value"], row["rationale"] or "", sid,
                           pinned=pin, db=gpath, md=False, tags=tag_text, scope="global")
        return {
            "ok": True,
            "promoted": {"type": "decide", "id": row["key"], "target": str(gpath),
                         "tags": _split_tags(tag_text), "pinned": bool(pin)},
            "result": out,
        }

    try:
        eid = int(ident)
    except (TypeError, ValueError):
        raise InputError("event 的 --id 必须是整数事件 id")
    with read_snapshot(db) as conn:
        row = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    if row is None:
        return {"ok": False, "reason": "not_found", "message": f"局部事件 {eid} 不存在"}
    tag_text = _join_tags(tags) if tags else _join_tags(
        row["tags"] if "tags" in row.keys() else "")
    out = append_event(sid, "", row["summary"], [], db=gpath, md=False,
                       tags=tag_text, scope="global")
    return {
        "ok": True,
        "promoted": {"type": "event", "id": out.get("event_id"), "source_id": eid,
                     "target": str(gpath), "tags": _split_tags(tag_text)},
        "result": out,
    }


def flush_candidates(*, pin: bool = False, session_id: str = "",
                     db: Path | None = None) -> dict:
    """把局部 `candidate-global` 记录批量升格进全局库，并在局部同一事务内剥离该标签。

    家目录只读时的标准降级闭环：先 `--global` 写失败 → 局部打 candidate-global 暂存 →
    恢复权限后一条命令批量升格，避免重复升格。
    """
    sid = _norm_session(session_id or "s-promote")
    with read_snapshot(db) as conn:
        dec_rows = conn.execute(
            "SELECT * FROM decisions WHERE tags LIKE ?", (f"%{CANDIDATE_TAG}%",)
        ).fetchall()
        ev_rows = conn.execute(
            "SELECT * FROM events WHERE tags LIKE ? ORDER BY id", (f"%{CANDIDATE_TAG}%",)
        ).fetchall()

    def has_candidate(tag_text) -> bool:
        return CANDIDATE_TAG in {t.casefold() for t in _split_tags(tag_text)}

    dec_rows = [r for r in dec_rows if has_candidate(r["tags"])]
    ev_rows = [r for r in ev_rows if has_candidate(r["tags"])]
    if not dec_rows and not ev_rows:
        return {"ok": True, "flushed": {"decisions": 0, "events": 0}, "local_tags_stripped": 0}

    gpath = _global_ready()
    done_dec: list[str] = []
    done_ev: list[int] = []
    for row in dec_rows:
        kept = _strip_tag(row["tags"], CANDIDATE_TAG)
        set_decision(row["key"], row["value"], row["rationale"] or "", sid,
                     pinned=pin, db=gpath, md=False, tags=kept, scope="global")
        done_dec.append(row["key"])
    for row in ev_rows:
        kept = _strip_tag(row["tags"], CANDIDATE_TAG)
        append_event(sid, "", row["summary"], [], db=gpath, md=False,
                     tags=kept, scope="global")
        done_ev.append(row["id"])

    # 全局全部写成功后，才在局部同一事务里剥标签：失败则下次还能重试
    with write_tx(db) as conn:
        for key in done_dec:
            row = conn.execute("SELECT tags FROM decisions WHERE key=?", (key,)).fetchone()
            if row is not None:
                conn.execute("UPDATE decisions SET tags=? WHERE key=?",
                             (_strip_tag(row["tags"], CANDIDATE_TAG), key))
        for eid in done_ev:
            row = conn.execute("SELECT tags FROM events WHERE id=?", (eid,)).fetchone()
            if row is not None:
                conn.execute("UPDATE events SET tags=? WHERE id=?",
                             (_strip_tag(row["tags"], CANDIDATE_TAG), eid))
        md_warning = _sync_task_md(conn, db=db)

    out = {
        "ok": True,
        "flushed": {"decisions": len(done_dec), "events": len(done_ev)},
        "local_tags_stripped": len(done_dec) + len(done_ev),
        "target": str(gpath),
        "pinned": bool(pin),
    }
    if md_warning:
        out["md_warning"] = md_warning
    return out


def _append_tag_text(tag_text, tag: str) -> str:
    """幂等追加一个标签；系统标签可突破 8 个用户标签上限（8+1）。"""
    tags = _split_tags(tag_text, limit=MAX_TAGS + 1)
    folded = {t.casefold() for t in tags}
    if tag.casefold() not in folded:
        tags.append(tag)
    return ",".join(tags)


def _deprecation_note(conn: sqlite3.Connection, ident: str, note: str) -> None:
    ts = now_iso()
    summary = _clip(f"[DEPRECATED] {ident}: {note}", MAX_EVENT_SUMMARY_CHARS)
    conn.execute(
        "INSERT INTO events(session_id,task_id,summary,files_changed,tags,created_at) "
        "VALUES(?,?,?,?,?,?)",
        ("system", None, summary, "[]", DEPRECATED_TAG, ts),
    )


def deprecate_record(record_type: str, ident, *, reason: str = "",
                     db: Path | None = None, md: bool = True) -> dict:
    """逻辑废弃：打 `deprecated` 标签（不物理删除），decisions 同时 pinned=0 并归档历史。"""
    rt = str(record_type or "").strip().lower()
    if rt in ("decide", "decision", "decisions"):
        rt = "decide"
    elif rt in ("event", "events"):
        rt = "event"
    else:
        raise InputError("deprecate --type 只能是 decide 或 event")
    key = str(ident or "").strip()
    if not key:
        raise InputError("deprecate 需要 --id")
    note = _redact_secrets(_norm_summary(reason, MAX_EVENT_SUMMARY_CHARS)) if reason else ""
    ts = now_iso()

    with write_tx(db) as conn:
        if rt == "decide":
            row = conn.execute("SELECT * FROM decisions WHERE key=?", (key,)).fetchone()
            if row is None:
                return {"ok": False, "reason": "not_found", "type": "decide", "id": key}
            already = DEPRECATED_TAG in {t.casefold() for t in
                                         _split_tags(row["tags"], limit=MAX_TAGS + 1)}
            if not already:
                conn.execute(
                    "INSERT INTO decision_history"
                    "(key,value,rationale,version,updated_by,updated_at) VALUES(?,?,?,?,?,?)",
                    (row["key"], row["value"], row["rationale"], row["version"],
                     row["updated_by"], row["updated_at"]),
                )
            tags = _append_tag_text(row["tags"], DEPRECATED_TAG)
            conn.execute("UPDATE decisions SET tags=?, pinned=0 WHERE key=?", (tags, key))
            if note:
                _deprecation_note(conn, key, note)
            pinned = 0
        else:
            try:
                eid = int(key)
            except (TypeError, ValueError):
                raise InputError("event --id 必须是整数")
            row = conn.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
            if row is None:
                return {"ok": False, "reason": "not_found", "type": "event", "id": key}
            tags = _append_tag_text(row["tags"], DEPRECATED_TAG)
            conn.execute("UPDATE events SET tags=? WHERE id=?", (tags, eid))
            if note:
                _deprecation_note(conn, f"event#{eid}", note)
            pinned = None
        md_warning = _sync_task_md(conn, db=db) if md else None

    out = {
        "ok": True,
        "type": rt,
        "id": key,
        "deprecated": True,
        "tags": _split_tags(tags, limit=MAX_TAGS + 1),
        "updated_at": ts,
    }
    if pinned is not None:
        out["pinned"] = pinned
    if md_warning:
        out["md_warning"] = md_warning
    return out


def _reserve_backup_path(base: Path) -> Path:
    """用 O_CREAT|O_EXCL 原子占位默认备份名，冲突依次尝试 -1..-999。"""
    for seq in range(0, 1000):
        candidate = base if seq == 0 else base.with_name(f"{base.stem}-{seq}{base.suffix}")
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise OSError("backup 文件名冲突超过 999 次")


def backup_database(scope: str = "local", out: str | None = None,
                    db: Path | None = None) -> dict:
    """WAL 安全在线热备份：`sqlite3.Connection.backup` + 目标 `integrity_check`。

    先校验源库可读、目标不是目录/父目录可写，再原子占位；校验失败不产生任何文件。
    """
    sc = str(scope or "local").strip().lower()
    if sc not in ("local", "global"):
        raise InputError("backup scope 只能是 local / global")
    src = (global_db_path() if sc == "global"
           else (Path(db).expanduser().resolve() if db is not None else db_path()))
    if not src.is_file():
        return {"ok": False, "reason": "not_found", "scope": sc, "source": str(src)}

    # 先只读探活：损坏/非 SQLite 字节在占位前拒绝，避免留下 0 字节脏文件
    probe = None
    try:
        probe = sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)
        probe.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        return {"ok": False, "reason": "source_corrupt", "scope": sc,
                "source": str(src), "message": f"{type(exc).__name__}: {exc}"}
    finally:
        if probe is not None:
            try:
                probe.close()
            except sqlite3.Error:
                pass

    if out:
        target = Path(out).expanduser().resolve()
        if target.exists() and target.is_dir():
            return {"ok": False, "reason": "invalid_out", "scope": sc,
                    "source": str(src), "backup_path": str(target),
                    "message": "--out 不能指向已存在的目录"}
        parent = target.parent
        if parent.exists() and not parent.is_dir():
            return {"ok": False, "reason": "invalid_out", "scope": sc,
                    "source": str(src), "backup_path": str(target),
                    "message": "--out 的父路径不是目录"}
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "reason": "invalid_out", "scope": sc,
                    "source": str(src), "backup_path": str(target),
                    "message": f"--out 父目录不可写：{type(exc).__name__}: {exc}"}
    else:
        bdir = src.parent / "backups"
        try:
            bdir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "reason": "invalid_out", "scope": sc,
                    "source": str(src), "message": f"backups 目录不可写：{exc}"}
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            target = _reserve_backup_path(bdir / f"{src.stem}-{stamp}.db")
        except OSError as exc:
            return {"ok": False, "reason": "backup_failed", "scope": sc,
                    "source": str(src), "message": f"{type(exc).__name__}: {exc}"}

    src_conn = dst_conn = None
    try:
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(target))
        src_conn.backup(dst_conn)
    except (sqlite3.Error, OSError) as exc:
        return {
            "ok": False,
            "reason": "backup_failed",
            "scope": sc,
            "source": str(src),
            "backup_path": str(target),
            "message": f"{type(exc).__name__}: {exc}",
        }
    finally:
        for conn in (dst_conn, src_conn):
            try:
                if conn is not None:
                    conn.close()
            except sqlite3.Error:
                pass

    check = None
    try:
        check = sqlite3.connect(str(target))
        integrity = str(check.execute("PRAGMA integrity_check").fetchone()[0])
    except (sqlite3.Error, OSError) as exc:
        integrity = f"error: {type(exc).__name__}: {exc}"
    finally:
        if check is not None:
            try:
                check.close()
            except sqlite3.Error:
                pass

    return {
        "ok": integrity.lower() == "ok",
        "scope": sc,
        "source": str(src),
        "backup_path": str(target),
        "size_bytes": target.stat().st_size,
        "integrity": integrity,
    }


def heartbeat_task(task_id: str, session_id: str, ttl_minutes: int = LEASE_MINUTES, *,
                   db: Path | None = None) -> dict:
    """续租：只延长 expires_at，不写事件；仅任务归属会话可用。"""
    tid = _norm_task_id(task_id)
    sid = _norm_session(session_id)
    try:
        ttl = int(ttl_minutes)
    except (TypeError, ValueError):
        raise InputError("ttl 必须是整数")
    ttl = max(1, min(ttl, 7 * 24 * 60))
    ts, expires = now_iso(), _iso_after_minutes(ttl)

    with write_tx(db) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "not_found", "message": f"任务 {tid} 不存在"}
        if row["status"] != "in_progress":
            return {"ok": False, "reason": "not_in_progress",
                    "message": f"任务 {tid} 当前是 {row['status']}，只有 in_progress 需要续租"}
        if row["owner_session"] and row["owner_session"] != sid:
            return {"ok": False, "reason": "locked_by_other_session",
                    "message": f"任务 {tid} 属于 {row['owner_session']}"}
        conn.execute("UPDATE tasks SET owner_session=?, expires_at=?, updated_at=? WHERE id=?",
                     (sid, expires, ts, tid))
        md_warning = _sync_task_md(conn, db=db)
    out = {"ok": True, "task_id": tid, "lease": {"ttl_minutes": ttl, "expires_at": expires}}
    if md_warning:
        out["md_warning"] = md_warning
    return out


def release_task(task_id: str, session_id: str, *, db: Path | None = None) -> dict:
    """主动释放：清锁并把任务退回 blocked（不写完工摘要）。"""
    tid = _norm_task_id(task_id)
    sid = _norm_session(session_id)
    ts = now_iso()
    with write_tx(db) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "not_found", "message": f"任务 {tid} 不存在"}
        if row["status"] != "in_progress":
            return {"ok": False, "reason": "not_in_progress",
                    "message": f"任务 {tid} 当前是 {row['status']}，无需释放"}
        if row["owner_session"] and row["owner_session"] != sid:
            return {"ok": False, "reason": "locked_by_other_session",
                    "message": f"任务 {tid} 属于 {row['owner_session']}"}
        released = json.loads(row["locked_files"] or "[]")
        summary = _clip((row["summary"] or "").rstrip() + " [released]",
                        MAX_SUMMARY_CHARS).strip()
        conn.execute(
            "UPDATE tasks SET status='blocked', locked_files='[]', owner_session=NULL, "
            "expires_at=NULL, summary=?, updated_at=? WHERE id=?", (summary, ts, tid))
        md_warning = _sync_task_md(conn, db=db)
    out = {"ok": True, "task_id": tid, "released_files": released, "status": "blocked"}
    if md_warning:
        out["md_warning"] = md_warning
    return out



# ---------------------------------------------------------------------------
# MCP 协议层（stdio / NDJSON）
# ---------------------------------------------------------------------------
_FILE_ARRAY = {"type": "array", "items": {"type": "string"}, "default": []}

TOOLS = [
    {
        "name": "get_workspace_state",
        "description": "读当前工作区状态：未完成任务、被锁文件、决策账本、最近事件。开工第一步调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit_events": {"type": "integer", "minimum": 0, "maximum": 10, "default": 3,
                                 "description": "返回最近 N 条事件，默认 3（上限 10）"}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "claim_task",
        "description": "原子领取任务：不存在则创建；被他会话占用或文件与其他进行中任务冲突则拒绝并返回冲突详情。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "稳定短 id，如 fix-onnx-export"},
                "title": {"type": "string", "description": "一句话任务标题"},
                "session_id": {"type": "string", "description": "本次会话标识，如 s-20261208-a"},
                "locked_files": {**_FILE_ARRAY, "description": "本次将要改的文件（相对工作区路径）"},
                "ttl_minutes": {"type": "integer", "minimum": 1, "maximum": 10080,
                                "default": LEASE_MINUTES,
                                "description": f"租约时长（分钟），默认 {LEASE_MINUTES}；崩溃后自动过期释放"},
                "next_step": {"type": "string",
                              "description": "交接用：下一步的具体动作，供接手会话直接照做"},
            },
            "required": ["task_id", "title", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "append_event",
        "description": "追加一条进度事件（summary ≤100 字），并刷新任务 updated_at。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "task_id": {"type": "string"},
                "summary": {"type": "string", "maxLength": MAX_EVENT_SUMMARY_CHARS,
                            "description": "≤100 字，只写结论/产出的文件"},
                "files_changed": _FILE_ARRAY,
                "tags": {"type": "string",
                         "description": "标签，逗号分隔（如 node,windows），用于全局规则路由"},
            },
            "required": ["session_id", "task_id", "summary"],
            "additionalProperties": False,
        },
    },
    {
        "name": "complete_task",
        "description": "把任务标为 done/blocked，写最终摘要并自动释放全部 locked_files。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "session_id": {"type": "string"},
                "summary": {"type": "string", "description": "最终结论（可长于事件）"},
                "status": {"type": "string", "enum": ["done", "blocked"], "default": "done"},
                "evidence": {"type": "string", "maxLength": 500,
                             "description": "完工证据：验证命令与结果（如 `pytest 152 PASS`）"},
                "force": {"type": "boolean", "default": False,
                          "description": "仅当原会话已失联、需要代其收尾时置 true"},
            },
            "required": ["task_id", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_decision",
        "description": "记录/更新一条全局决策（如 model.backbone=dinov2、eval.metric=macro-F1）。"
                       "同 key 覆盖并 version+1，同时留一条 [DECISION] 事件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "命名空间化的键，如 model.backbone"},
                "value": {"type": "string", "description": "结论值，如 dinov2_vitb14@224"},
                "rationale": {"type": "string", "description": "为什么改（一句话）"},
                "pinned": {"type": "boolean",
                           "description": "true=热决策（进 state/TASK.md）；false=冷决策（仅 search 可查）；"
                                          "不传则新增为热、覆写沿用原状态"},
                "session_id": {"type": "string"},
                "tags": {"type": "string",
                         "description": "标签，逗号分隔（如 node,pnpm,windows）"},
            },
            "required": ["key", "session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_memory",
        "description": "跨决策账本与历史事件检索（FTS5，失败自动降级 LIKE）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词，可含空格/符号"},
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT, "default": 10},
                "scope": {"type": "string", "enum": ["auto", "local", "global"], "default": "auto",
                          "description": "auto=局部 0 命中回退全局；local/global 限定作用域"},
                "tags": {"type": "string",
                         "description": "覆盖自动探测的环境标签（逗号分隔），用于全局结果过滤"},
                "tag": {"type": "string",
                        "description": "按标签精确召回（可单独使用，也可与 query 组合）"},
                "include_deprecated": {"type": "boolean", "default": False,
                                       "description": "包含已逻辑废弃（tags 含 deprecated）的记录"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "deprecate_record",
        "description": "逻辑废弃一条决策/事件：追加 deprecated 标签，不物理删除；"
                       "决策同时移出热桶并归档历史。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["decide", "event"]},
                "id": {"type": "string", "description": "decide 用 key；event 用事件 id"},
                "reason": {"type": "string", "description": "废弃原因（留一条备注事件）"},
                "global": {"type": "boolean", "default": False,
                           "description": "废弃全局库记录（默认局部）"},
            },
            "required": ["type", "id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "resume_session",
        "description": "MCP 会话开场：对齐上下文并签发 session_id；成功后本进程写入不再附"
                       " active_locks_hint。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": ["ml", "paper", "ui", "dev"]},
                "harness": {"type": "string",
                            "description": "客户端名（dsh/claude-code/codex/cursor 等）"},
                "ensure_global": {"type": "boolean", "default": False,
                                  "description": "缺全局库时顺手静默创建"},
                "no_create_local": {"type": "boolean", "default": False,
                                    "description": "未纳管目录严格只读，不建本地库"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "init_workspace",
        "description": "按需建立当前工作区的局部记忆库（危险目录会被拒绝），"
                       "并当轮返回 session_id 与 cli_prefix。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "here": {"type": "boolean", "default": False,
                         "description": "忽略向上/Worktree 归并，强制当前目录"},
                "no_gitignore": {"type": "boolean", "default": False},
                "local_only": {"type": "boolean", "default": False},
                "harness": {"type": "string", "default": "mcp"},
            },
            "additionalProperties": False,
        },
    },
]
TOOL_NAMES = {t["name"] for t in TOOLS}

# 当前 MCP 进程内已对齐过上下文的会话；无钩子客户端跳过 resume 时用于附加提醒
_MCP_RESUMED: set[str] = set()


def _active_locks_hint() -> dict:
    """列出活跃未过期任务，提醒无钩子客户端先 resume 对齐上下文。"""
    try:
        with read_snapshot() as conn:
            rows = conn.execute(
                "SELECT id, owner_session, locked_files, expires_at FROM tasks "
                "WHERE status='in_progress' AND (expires_at IS NULL OR expires_at >= ?) "
                "ORDER BY updated_at DESC LIMIT 20", (now_iso(),)
            ).fetchall()
    except sqlite3.Error:
        rows = []
    tasks = []
    for row in rows:
        try:
            files = json.loads(row["locked_files"] or "[]")
        except (TypeError, ValueError):
            files = []
        tasks.append({
            "id": row["id"],
            "owner": row["owner_session"],
            "locked_files": files,
        })
    return {
        "tasks": tasks,
        "warnings": "当前工作区存在活跃锁；建议新会话先调用 resume 对齐上下文再写入",
    }


def _call_tool(name: str, args: dict) -> dict:
    if name == "get_workspace_state":
        result = get_workspace_state(args.get("limit_events", MAX_STATE_EVENTS_DEFAULT))
    elif name == "claim_task":
        result = claim_task(args.get("task_id"), args.get("title", ""),
                            args.get("session_id"), args.get("locked_files") or [],
                            args.get("ttl_minutes", LEASE_MINUTES),
                            args.get("next_step", ""))
    elif name == "append_event":
        result = append_event(args.get("session_id"), args.get("task_id"),
                              args.get("summary", ""), args.get("files_changed") or [],
                              tags=args.get("tags"))
    elif name == "complete_task":
        result = complete_task(args.get("task_id"), args.get("session_id"),
                               args.get("summary", ""), args.get("status", "done"),
                               bool(args.get("force", False)),
                               evidence=args.get("evidence", ""))
    elif name == "set_decision":
        pin_raw = args.get("pinned", None)
        result = set_decision(args.get("key"), args.get("value"), args.get("rationale", ""),
                              args.get("session_id"),
                              pinned=(None if pin_raw is None else bool(pin_raw)),
                              tags=args.get("tags"))
    elif name == "search_memory":
        result = search_memory(args.get("query"), args.get("limit", 10),
                               scope=args.get("scope", "auto"),
                               tags=args.get("tags"), tag=args.get("tag"),
                               include_deprecated=bool(args.get("include_deprecated", False)))
    elif name == "deprecate_record":
        if args.get("global"):
            result = _run_global_write(deprecate_record, args.get("type"), args.get("id"),
                                       reason=args.get("reason", ""))
        else:
            result = deprecate_record(args.get("type"), args.get("id"),
                                      reason=args.get("reason", ""))
    elif name == "resume_session":
        harness = str(args.get("harness") or "").strip() or None
        role = args.get("role")
        sid = _mint_session_id(role if isinstance(role, str) else None, harness, "mcp")
        if args.get("ensure_global") and not global_disabled():
            ensure_global()
        result = build_resume_snapshot(
            sid, "minted", harness=harness,
            create_local=not bool(args.get("no_create_local", False)))
        _MCP_RESUMED.add(sid)
    elif name == "init_workspace":
        here = bool(args.get("here", False))
        root = Path.cwd().resolve() if here else workspace_dir(db_path())
        harness = str(args.get("harness") or "mcp")
        try:
            result = init_local_workspace(
                update_gitignore=not bool(args.get("no_gitignore", False)),
                local_only=bool(args.get("local_only", False)),
                harness=harness, workspace_root=root)
        except UnsafeRootError as exc:
            result = {"ok": False, "error": "refuse_unsafe_root",
                      "workspace_root": exc.workspace_root, "message": str(exc)}
        if result.get("ok") and not result.get("already_exists"):
            _MCP_RESUMED.add(result["session_id"])
        if result.get("ok") and here:
            os.environ["AGENT_STATE_DB"] = str(root / GLOBAL_DIR / "state.db")
    else:
        raise InputError(f"未知工具 {name}")

    if name in ("claim_task", "set_decision", "complete_task"):
        sid = str(args.get("session_id") or "")
        if sid not in _MCP_RESUMED:
            result.setdefault("active_locks_hint", _active_locks_hint())
    return result


def _rpc_result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id, code: int, message: str, data=None) -> dict:
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def handle_message(msg: dict) -> dict | None:
    """处理单条 JSON-RPC 消息；返回 None 表示无需响应（通知）。"""
    method = msg.get("method")
    msg_id = msg.get("id")
    is_notification = "id" not in msg

    if method == "initialize":
        req = (msg.get("params") or {}).get("protocolVersion")
        version = req if req in PROTOCOL_SUPPORTED else PROTOCOL_FALLBACK
        return _rpc_result(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": "多会话共享状态：开工先 get_workspace_state，动手前 claim_task 锁文件，"
                            "阶段性进展 append_event（≤100 字），收尾 complete_task 释放锁。",
        })
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return _rpc_result(msg_id, {})
    if method == "tools/list":
        return _rpc_result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOL_NAMES:
            return _rpc_error(msg_id, -32602, f"未知工具：{name}")
        if not isinstance(args, dict):
            return _rpc_error(msg_id, -32602, "arguments 必须是对象")
        try:
            result = _call_tool(name, args)
            is_error = not result.get("ok", True)
        except InputError as exc:
            result, is_error = {"ok": False, "reason": "invalid_argument", "message": str(exc)}, True
        except sqlite3.OperationalError as exc:
            result = {"ok": False, "reason": "db_busy", "message": f"数据库繁忙：{exc}"}
            is_error = True
        except Exception as exc:  # noqa: BLE001 - 工具内部异常不能打死服务
            log(f"tool {name} failed: {exc!r}")
            result = {"ok": False, "reason": "internal_error", "message": str(exc)}
            is_error = True
        return _rpc_result(msg_id, {"content": [{"type": "text", "text": dumps(result)}],
                                    "isError": is_error})
    if is_notification:
        return None
    return _rpc_error(msg_id, -32601, f"Method not found: {method}")


def log(message: str) -> None:
    """日志只走 stderr，stdout 是协议通道，一个字节都不能污染。"""
    try:
        sys.stderr.write(f"[{SERVER_NAME}] {message}\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


def serve() -> int:
    init_db()
    log(f"ready · db={db_path()} · stdio")
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    while True:
        line = stdin.readline()
        if not line:
            return 0
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            stdout.write((dumps(_rpc_error(None, -32700, f"Parse error: {exc}")) + "\n").encode("utf-8"))
            stdout.flush()
            continue
        if not isinstance(msg, dict):
            stdout.write((dumps(_rpc_error(None, -32600, "Invalid Request")) + "\n").encode("utf-8"))
            stdout.flush()
            continue
        try:
            reply = handle_message(msg)
        except Exception as exc:  # noqa: BLE001 - 单条消息不能打死服务
            log(f"dispatch failed: {exc!r}")
            reply = _rpc_error(msg.get("id"), -32603, f"Internal error: {exc}")
        if reply is not None:
            stdout.write((dumps(reply) + "\n").encode("utf-8"))
            stdout.flush()


# ---------------------------------------------------------------------------
# CLI 模式（双模的另一半）：argparse 薄壳，**不含任何独立业务逻辑**
# ---------------------------------------------------------------------------
def _reconfigure_stdio() -> None:
    """Windows 控制台默认 GBK，中文表头/JSON 会乱码；必须在写任何输出之前调用。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 极老的包装器可能没有 reconfigure
            pass


def _cli_session(explicit: str | None, *, required: bool = False) -> str | None:
    """会话标识优先级：--session > $AGENT_SESSION_ID。

    v2.0 起**不再隐式派生 PID 身份**：隐式身份会让"谁占着这把锁"变成一次性字符串，
    会话重启后无法自证，等于把死锁藏起来。缺省即报错，明确要求先 `init` 或设环境变量。
    """
    sid = str(explicit or os.environ.get("AGENT_SESSION_ID") or "").strip()
    if sid:
        return sid
    if required:
        raise InputError(
            "缺少会话标识：先跑 `s init --role <ml|paper|ui|dev>` 取得 session_id 并设为 "
            "AGENT_SESSION_ID，或显式传 --session"
        )
    return None


def _mint_session_id(role: str | None = None, harness: str | None = None,
                     source: str = "cli") -> str:
    """当场签发会话标识，**不落任何文件**（v2.1 明确放弃 session.json）。

    v3.2：显式 `--harness` 时统一 `<harness>:<8hex>`；否则保留旧 `s-<role>-<4hex>`，
    仅在既无角色也无 harness 时用 `<cli|mcp>:<8hex>`。
    """
    client = str(harness or "").strip().casefold()
    if client:
        return f"{client}:{secrets.token_hex(4)}"
    if role:
        return f"s-{role}-{secrets.token_hex(2)}"
    return f"{source}:{secrets.token_hex(4)}"


def _resolve_for_resume(explicit: str | None, role: str | None,
                        harness: str | None = None,
                        source: str = "cli") -> tuple[str, str]:
    """resume 专用身份解析：返回 (session_id, source)，source ∈ explicit|env|minted。

    与 `_cli_session` 的区别是**允许 minted 兜底**——resume 的职责就是"没有身份时发一个"。
    其它子命令仍然拒绝隐式身份（exit 2），避免多会话静默串号。
    显式传入的 `--session` 原样保留，不强制改写。
    """
    sid = str(explicit or "").strip()
    if sid:
        return sid, "explicit"
    env = str(os.environ.get("AGENT_SESSION_ID") or "").strip()
    if env:
        return env, "env"
    return _mint_session_id(role, harness, source), "minted"


def _flatten_files(groups) -> list[str]:
    """--files 支持三种写法：空格分隔、逗号分隔、重复传参，统一展平去空。"""
    out: list[str] = []
    for group in groups or []:
        items = group if isinstance(group, (list, tuple)) else [group]
        for item in items:
            for part in str(item).split(","):
                part = part.strip()
                if part:
                    out.append(part)
    return out


def _emit(obj, pretty: bool) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=1) if pretty else dumps(obj)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _build_cli_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--pretty", action="store_true", help="缩进输出（默认单行压缩 JSON）")
    common.add_argument("--here", action="store_true",
                        help="不向上归并（忽略祖先局部库 / Git Worktree），强制当前目录为工作区根")
    files_opt = dict(action="append", nargs="+", default=None,
                      help="要锁/改的文件，可空格分隔、逗号分隔或重复传参")
    global_opt = dict(dest="global_scope", action="store_true",
                      help="写入/检索全局库 ~/.agent/global.db（仅 decide/event/promote/search 可用）")
    tags_opt = dict(default="", help="标签，逗号分隔（如 node,windows），用于全局规则路由")

    ap = argparse.ArgumentParser(
        prog="s",
        description="workspace-state 命令行入口（与 MCP 工具共用同一套底层函数）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", parents=[common],
                       help="预建空记忆库（默认局部；--global 建机器级全局库）")
    p.add_argument("--role", choices=("ml", "paper", "ui", "dev"), default=None,
                   help="兼容旧用法：只签发 session_id（不建库、不落盘）")
    p.add_argument("--global", dest="global_scope", action="store_true",
                   help="预建 ~/.agent/global.db 并部署 ~/.agent/server.py")
    p.add_argument("--no-gitignore", action="store_true",
                   help="局部预建时不自动补 .gitignore")
    p.add_argument("--local-only", action="store_true",
                   help="只建局部库，不自动初始化 ~/.agent/global.db")
    p.add_argument("--harness", default="",
                   help="当轮签发 <harness>:<8hex> 身份（如 dsh/claude-code）；缺省 cli:")

    p = sub.add_parser("resume", parents=[common],
                       help="一条命令开场：拿身份 + 读状态（无状态，不写文件）")
    p.add_argument("--role", choices=("ml", "paper", "ui", "dev"), default=None,
                   help="无身份时用来签发 s-<role>-<4hex>，缺省 dev")
    p.add_argument("--session", default=None, help="显式复用已有身份（优先级最高）")
    p.add_argument("--harness", default="",
                   help="客户端名（dsh/claude-code/codex/cursor），并入 detected_tags")
    p.add_argument("--ensure-global", action="store_true",
                   help="开场时顺手确保全局库存在（缺则静默建空库；默认保持纯只读）")
    p.add_argument("--no-create-local", action="store_true",
                   help="未纳管目录严格只读：绝不创建 .agent/ 或 state.db")
    p.add_argument("--limit-events", type=int, default=MAX_STATE_EVENTS_DEFAULT)

    p = sub.add_parser("state", parents=[common], help="读状态（任务/决策/事件）")
    p.add_argument("--limit-events", type=int, default=MAX_STATE_EVENTS_DEFAULT)

    p = sub.add_parser("claim", parents=[common], help="原子领取任务并锁文件（仅局部）")
    p.add_argument("--task-id", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--files", **files_opt)
    p.add_argument("--ttl", type=int, default=LEASE_MINUTES, help=f"租约分钟数，默认 {LEASE_MINUTES}")
    p.add_argument("--next-step", default="")
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("event", parents=[common],
                       help="追加进度事件（≤100 字，自动续租）；--global 写环境坑")
    p.add_argument("--task-id", default="", help="关联任务；写全局时可省略")
    p.add_argument("--summary", required=True)
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--files", **files_opt)
    p.add_argument("--tags", **tags_opt)
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("complete", parents=[common], aliases=["done"],
                       help="收尾（done/blocked）并释放文件锁（仅局部）")
    p.add_argument("--task-id", required=True)
    p.add_argument("--summary", default="")
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--status", choices=("done", "blocked"), default="done")
    p.add_argument("--evidence", default="",
                   help="完工证据：验证命令与结果（≤500 字，如 'pytest 152 PASS'）")
    p.add_argument("--force", action="store_true",
                   help="代失联会话收尾（可不传 --session）")
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("heartbeat", parents=[common], help="续租（仅局部）")
    p.add_argument("--task-id", required=True)
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--ttl", type=int, default=LEASE_MINUTES)
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("release", parents=[common], help="主动释放文件锁（仅局部）")
    p.add_argument("--task-id", required=True)
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("decide", parents=[common],
                       aliases=["decision", "set-decision"],
                       help="写/更新决策（version+1）；--pin/--unpin 切冷热；--global 写全局")
    p.add_argument("--key", required=True)
    p.add_argument("--value", default=None,
                   help="结论值；只切冷热时可省略（保留原 value/rationale，不增 version）")
    p.add_argument("--rationale", default="")
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")
    p.add_argument("--tags", **tags_opt)
    p.add_argument("--global", **global_opt)
    pin_group = p.add_mutually_exclusive_group()
    pin_group.add_argument("--pin", action="store_true", help="标记为热决策（进 state/TASK.md）")
    pin_group.add_argument("--unpin", action="store_true", help="降级为冷决策（仅 search 可查）")

    p = sub.add_parser("promote", parents=[common],
                       help="把局部 decide/event 重新脱敏后升格进全局库（默认冷态）")
    p.add_argument("--type", choices=("decide", "event", "decision"),
                   help="decide 用 key；event 用事件 id（--flush-candidates 时可省略）")
    p.add_argument("--id", help="decide 用 key；event 用事件 id")
    p.add_argument("--tags", **tags_opt)
    p.add_argument("--pin", action="store_true",
                   help="升格决策为全局热决策（默认 pinned=0 沉入冷区）")
    p.add_argument("--flush-candidates", action="store_true",
                   help="批量升格局部带 candidate-global 标签的记录，并剥离该标签")
    p.add_argument("--session", default=None, help="缺省取 AGENT_SESSION_ID")

    p = sub.add_parser("search", parents=[common], help="双层冷检索（局部优先，0 命中回退全局）")
    p.add_argument("kw", nargs="?", default="", help="关键词（也可用 --query）")
    p.add_argument("--query", default="", help="关键词（兼容旧写法）")
    p.add_argument("--tag", default="", help="按标签精确召回（可单独使用，也可与关键词组合）")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--global", **global_opt)
    p.add_argument("--local", dest="local_only", action="store_true",
                   help="只查局部，不回退全局")
    p.add_argument("--include-deprecated", action="store_true",
                   help="包含已逻辑废弃的记录（默认排除 tags 含 deprecated 的记录）")

    p = sub.add_parser("deprecate", parents=[common],
                       help="逻辑废弃一条 decide/event（打 deprecated 标签，不物理删除）")
    p.add_argument("--type", required=True, choices=("decide", "decision", "event"))
    p.add_argument("--id", required=True, help="decide 用 key；event 用事件 id")
    p.add_argument("--reason", default="", help="废弃原因（会留一条备注事件）")
    p.add_argument("--global", **global_opt)

    p = sub.add_parser("backup", parents=[common],
                       help="WAL 安全在线热备份（默认局部库，--global 备份全局库）")
    p.add_argument("--global", **global_opt)
    p.add_argument("--local", dest="local_scope", action="store_true",
                   help="显式备份局部库（默认行为）")
    p.add_argument("--out", default="", help="备份目标文件；默认 <db_dir>/backups/<stem>-YYYYMMDD-HHMMSS.db")

    sub.add_parser("sync-md", parents=[common], help="只重写 TASK.md（不改变状态）")
    return ap


def _reject_global_scope(cmd: str, args) -> None:
    """任务/文件锁只存在于局部工作区：--global 必须当场拒绝（exit 2）。"""
    if getattr(args, "global_scope", False):
        raise InputError(
            f"{cmd} 只支持局部工作区：任务与文件锁不能写全局库（已拒绝 --global）")


def cli_main(argv: list[str]) -> int:
    """退出码：0 成功 / 2 参数或输入校验错 / 3 业务拒绝（ok:false）/ 1 内部异常。"""
    _reconfigure_stdio()
    args = _build_cli_parser().parse_args(argv)
    cmd = args.cmd
    global _ALLOW_MERGE
    _ALLOW_MERGE = not bool(getattr(args, "here", False))
    _ws_root = None
    _ws_resolved = None
    if not (os.environ.get("AGENT_STATE_DB") or os.environ.get("STATE_DB")):
        _ws_root, _ws_resolved = resolve_workspace_root(Path.cwd(), allow_merge=_ALLOW_MERGE)
    # 工程指纹必须在 init_db 之前探测：init 会创建 .agent/state.db，而它本身也是指纹
    pre_fp = has_engineering_fingerprint(workspace_dir()) if cmd == "resume" else None
    # init / backup 自己管理库：init 需判断「是否已存在」，backup 必须保持只读
    if (cmd not in ("init", "backup")
            and not (cmd == "resume" and getattr(args, "no_create_local", False))):
        init_db()

    try:
        if cmd == "init":
            if args.global_scope:
                result = init_global_workspace()
            elif args.role:
                # 兼容 v3.1 之前的旧契约：只签身份，不建库、不落盘
                result = {"ok": True, "session_id": _mint_session_id(args.role)}
            else:
                result = init_local_workspace(update_gitignore=not args.no_gitignore,
                                              local_only=args.local_only,
                                              harness=(args.harness or None))
            result["workspace_root"] = (
                str(workspace_dir(Path(result["db_path"])))
                if result.get("scope") == "local" else str(Path.cwd()))
            result["resolved_from"] = _ws_resolved
        elif cmd == "resume":
            sid, source = _resolve_for_resume(args.session, args.role,
                                              args.harness or None, "cli")
            ensure_info = (ensure_global()
                           if (args.ensure_global and not global_disabled(workspace_dir()))
                           else None)
            result = build_resume_snapshot(sid, source, args.limit_events,
                                           fingerprint=pre_fp, harness=args.harness,
                                           ws_root=_ws_root,
                                           resolved_from=_ws_resolved,
                                           create_local=not args.no_create_local)
            if ensure_info is not None:
                result["global_init"] = ensure_info
            state_obj = result.get("state") or {}
            active = state_obj.get("meta", {}).get("active_tasks", 0)
            result["hint"] = (
                f"活跃任务 {active} 个；日常变更用 .\\s.cmd <cmd> --session {sid}；"
                "跨项目通用习惯/本机环境坑用 decide/event 追加 --global --tags \"...\"，"
                "或 promote 一键升格")
        elif cmd == "state":
            result = get_workspace_state(args.limit_events)
        elif cmd == "claim":
            _reject_global_scope("claim", args)
            result = claim_task(args.task_id, args.title, _cli_session(args.session, required=True),
                                _flatten_files(args.files), args.ttl, args.next_step)
        elif cmd == "event":
            sid = _cli_session(args.session, required=True)
            if args.global_scope:
                result = _run_global_write(
                    append_event, sid, args.task_id, args.summary,
                    _flatten_files(args.files), tags=(args.tags or None), scope="global")
            else:
                result = append_event(sid, args.task_id, args.summary,
                                      _flatten_files(args.files), tags=args.tags)
        elif cmd in ("complete", "done"):
            _reject_global_scope("complete", args)
            sid = _cli_session(args.session, required=not args.force) or "s-force"
            result = complete_task(args.task_id, sid, args.summary, args.status, args.force,
                                   args.evidence)
        elif cmd == "heartbeat":
            _reject_global_scope("heartbeat", args)
            result = heartbeat_task(args.task_id, _cli_session(args.session, required=True),
                                    args.ttl)
        elif cmd == "release":
            _reject_global_scope("release", args)
            result = release_task(args.task_id, _cli_session(args.session, required=True))
        elif cmd in ("decide", "decision", "set-decision"):
            pin = True if args.pin else (False if args.unpin else None)
            sid = _cli_session(args.session, required=True)
            if args.global_scope:
                result = _run_global_write(
                    set_decision, args.key, args.value, args.rationale, sid,
                    pinned=pin, tags=(args.tags or None), scope="global")
            else:
                result = set_decision(args.key, args.value, args.rationale, sid,
                                      pinned=pin, tags=(args.tags or None))
        elif cmd == "promote":
            sid = _cli_session(args.session) or ""
            if args.flush_candidates:
                if args.type or args.id:
                    raise InputError("--flush-candidates 不能与 --type/--id 同时使用")
                try:
                    result = flush_candidates(pin=bool(args.pin), session_id=sid)
                except (PermissionError, OSError) as exc:
                    raise _global_write_error(exc, global_db_path()) from exc
            else:
                if not args.type or not args.id:
                    raise InputError("promote 需要 --type 与 --id（批量请用 --flush-candidates）")
                try:
                    result = promote_record(args.type, args.id, tags=(args.tags or None),
                                            session_id=sid, pin=bool(args.pin))
                except (PermissionError, OSError) as exc:
                    raise _global_write_error(exc, global_db_path()) from exc
        elif cmd == "search":
            if args.global_scope and args.local_only:
                raise InputError("--global 与 --local 不能同时使用")
            q = args.kw or args.query
            if not str(q or "").strip() and not str(args.tag or "").strip():
                raise InputError("search 需要关键词或 --tag：s search <kw> | --tag <tag>")
            scope = "global" if args.global_scope else ("local" if args.local_only else "auto")
            result = search_memory(q, args.limit, scope=scope, tag=args.tag,
                                   include_deprecated=args.include_deprecated)
        elif cmd == "deprecate":
            if args.global_scope:
                gpath = _global_ready()
                try:
                    result = deprecate_record(args.type, args.id, reason=args.reason,
                                              db=gpath, md=False)
                except (PermissionError, OSError) as exc:
                    raise _global_write_error(exc, gpath) from exc
            else:
                result = deprecate_record(args.type, args.id, reason=args.reason)
        elif cmd == "backup":
            if args.global_scope and args.local_scope:
                raise InputError("--global 与 --local 不能同时使用")
            result = backup_database(
                "global" if args.global_scope else "local", out=args.out or None)
        elif cmd == "sync-md":
            with write_tx() as conn:
                md_warning = _sync_task_md(conn)      # 走 db_path() 推导投影位置
            result = {"ok": True, "synced": True}
            if md_warning:
                result["md_warning"] = md_warning
        else:                                   # argparse required 已挡住，保险
            raise InputError(f"未知子命令 {cmd}")
    except GlobalWriteError as exc:
        _emit({
            "ok": False,
            "reason": "global_unavailable",
            "message": str(exc),
            "fallback": {
                "mode": "local",
                "tags": [CANDIDATE_TAG],
                "hint": "先局部写入：s.cmd decide|event ... --tags \"candidate-global,<其他标签>\"；"
                        "恢复后 s.cmd promote --flush-candidates 批量升格",
            },
        }, args.pretty)
        return 3
    except UnsafeRootError as exc:
        _emit({
            "ok": False,
            "error": "refuse_unsafe_root",
            "workspace_root": exc.workspace_root,
            "message": str(exc),
        }, args.pretty)
        return 2
    except InputError as exc:
        _emit({"ok": False, "reason": "invalid_argument", "message": str(exc)}, args.pretty)
        return 2
    except sqlite3.OperationalError as exc:
        log(f"cli db error: {exc!r}")
        _emit({"ok": False, "reason": "db_busy", "message": str(exc)}, args.pretty)
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 不能抛栈，Agent 要能解析
        log(f"cli failed: {exc!r}")
        _emit({"ok": False, "reason": "internal_error", "message": str(exc)}, args.pretty)
        return 1

    _emit(result, args.pretty)
    return 0 if result.get("ok", True) else 3


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--cli":
        return cli_main(argv[1:])
    if "--init-db" in argv:
        p = init_db()
        print(f"initialized {p}")
        return 0
    # MCP 进程启动时按当前 cwd 归并一次（Worktree/Monorepo 共享主仓状态板）
    if not (os.environ.get("AGENT_STATE_DB") or os.environ.get("STATE_DB")):
        root, _ = resolve_workspace_root(Path.cwd(), allow_merge=True)
        os.environ["AGENT_STATE_DB"] = str(root / GLOBAL_DIR / "state.db")
    try:
        return serve()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
