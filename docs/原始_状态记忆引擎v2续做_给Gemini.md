# 提示词：状态记忆引擎 v2 — 续做 TASK.md 派生 + 字段裁决（给 Gemini）

> 你是**接手者兼评审**。下面这套本地状态服务已实现并通过 3 个测试套件；需求方原文在「2.4 返回结构增加」处被截断，
> 导致 **TASK.md 派生同步**没做、**返回字段与体积截断**需要裁决。
> 请给出可落地的设计（函数签名 / SQL / 模板 / 断言），并挑我草案的刺。
> 不要建议重写已有代码：事务、锁、协议、CLI 均已通过断言验证。

---

## 0. 背景

单人毕设项目，用 AI 客户端（Electron + 插件体系）**同时开多个 Agent 会话**改同一个仓库。
需要一层本地记忆回答三个问题：**谁在做什么（任务）/ 什么已经定了（决策）/ 之前发生过什么（事件）**，
并且要在"会话崩溃、并发写库、路径冲突、沙箱禁止删改名"下不坏。

工作区 `E:\毕设`（Windows 11，非 git 仓库）。服务目录 `E:\毕设\.agent\mcp-state-server\`。

## 1. 环境硬约束

| 约束 | 实测后果 |
|---|---|
| 沙箱：工作区可写，但目录被标记 `Deny Everyone: DeleteSubdirectoriesAndFiles` | `os.replace` / `os.rename` / `os.remove` / 临时文件原子替换全部不可用；`pip install`（连 `six`）与 `python -m venv` 因此失败 |
| 命名管道被禁 | `multiprocessing.Queue/Pipe` → `WinError 5`；并发测试改用"结果写文件 + 绝对时间闸门" |
| 零依赖 | Python 3.13.7 + 标准库（`sqlite3` 3.50.4 / `argparse` / `json` / `secrets` / `socket`） |
| 会话间无共享内存 | 每次调用都是新进程，只靠 SQLite 文件协调 |
| MCP 客户端未接线 | 客户端 MCP 走 ACP `session/new.mcpServers`，当前 profile 无 MCP 插件 → **CLI 才是今天可用的入口** |

## 2. 数据库（`<工作区>/.agent/state.db`，WAL）

```sql
tasks(id TEXT PK, title TEXT, status TEXT CHECK IN ('todo','in_progress','blocked','done'),
      owner_session TEXT, locked_files TEXT JSON, summary TEXT, updated_at TEXT,
      expires_at TEXT,   -- ISO8601 UTC 'YYYY-MM-DDTHH:MM:SSZ'
      next_step TEXT)
events(id INTEGER PK AUTOINCREMENT, session_id TEXT, task_id TEXT, summary TEXT,
       files_changed TEXT JSON, created_at TEXT)
decisions(key TEXT PK, value TEXT NOT NULL, rationale TEXT, updated_by TEXT,
          updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1)
events_fts  -- FTS5 外部内容表：fts5(summary, files_changed, content='events', content_rowid='id')
            -- + events_fts_ai / _ad / _au 三个触发器
```

迁移 `_migrate()`：`PRAGMA table_info` 补列（`ALTER TABLE`）→ 逐条建 decisions/FTS/触发器 →
`events_fts_docsize` 为空且 events 非空时 `INSERT INTO events_fts(events_fts) VALUES('rebuild')`。

## 3. 代码（`server.py` 约 1150 行，单文件）

基础设施（**不要改**）：`connect()`（WAL + `busy_timeout=5000` + `synchronous=NORMAL`，PRAGMA 也退避重试）、
`write_tx()`（`BEGIN IMMEDIATE` + 8 次退避 + ROLLBACK/COMMIT）、`read_snapshot()`、
`_norm_file()`（`\`→`/`、normpath 解析 `.`/`..`、越界 `../` 抛错）、`_overlaps()`（相等/父子目录/casefold）。

业务函数（**已验收**）：

```
get_workspace_state(limit_events=5, *, db=None)
  → {ok, tasks[], locks[], decisions[], events[],
     meta{active_tasks, truncated_tasks, counts, lease_reaped, reaped[], journal_mode, db, generated_at}}
claim_task(task_id, title, session_id, locked_files=None, ttl_minutes=90, next_step="", *, db=None)
  → {ok, action: created|renewed|reopened|claimed, task, locked_files,
     lease{ttl_minutes,expires_at}, released_previous}
  → 拒绝 {ok:false, reason: locked_by_other_session|file_conflict|invalid_argument, ...}
append_event(session_id, task_id, summary≤100字, files_changed=None, *, db=None)
  → {ok, event_id, created_at, task_status, lease_renewed_to}   # 隐式续租 +90min
complete_task(task_id, session_id, summary="", status="done"|"blocked", force=False, *, db=None)
  → {ok, action, task, released_files[], event_id, forced}
set_decision(key, value, rationale="", session_id="", *, db=None)
  → {ok, decision{key,value,rationale,version,updated_by,updated_at}, event_id, created}
search_memory(query, limit=10, *, db=None) → {ok, query, mode: fts|like, decisions[], events[], counts}
_reap_expired_leases(conn, now)  # 过期 → blocked、锁清空、summary 加 " [lease_expired]"、owner=NULL
```

MCP 协议层（手写 NDJSON JSON-RPC 2.0，**不要改**）：`initialize` / `notifications/initialized` / `ping` /
`tools/list` / `tools/call`；6 个工具；业务拒绝走 `isError=true + reason`；日志只走 stderr。

CLI 模式（**已按草案实现，契约请你确认**）：

```powershell
python server.py --cli state    --limit-events 5 [--pretty]
python server.py --cli claim    --task-id fix-onnx --title "修导出" --session s-a `
                                --files ml/serve.py --ttl 90 --next-step "跑 smoke"
python server.py --cli event    --task-id fix-onnx --summary "改完" --files ml/serve.py [--session s-a]
python server.py --cli done     --task-id fix-onnx --summary "已验收" [--status blocked] [--force]
python server.py --cli decision --key model.backbone --value "dinov2_vitb14@224" --rationale "0.7803 胜出"
python server.py --cli search   --query onnx --limit 10
```

退出码：`0` 成功 / `2` 参数非法（含业务校验） / `3` 业务拒绝（`ok:false`，如冲突） / `1` 内部异常。
`--session` 缺省取 `$env:AGENT_SESSION_ID`，再缺省 `cli-<host>-<pid>-<6位hex>`。

## 4. 测试现状（三个脚本，均 ALL PASS）

| 脚本 | 断言 | 覆盖 |
|---|---:|---|
| `concurrency_test.py` | 51 | A 同一任务 8 进程抢占 · B 8 任务抢同一文件 · C 8×5 并发 append（零 locked） · D 解锁后他人可抢 · E 路径边界（目录锁/前缀/大小写/`..`/越界） · F 租约回收与隐式续租 · G 决策 version + FTS · H 旧库自动迁移 |
| `mcp_stdio_smoke.py` | 35 | 真子进程 stdio 握手、6 工具 schema、冲突 isError、解锁、决策版本、FTS 命中、特殊字符不炸 |
| `cli_test.py` | 32 | 退出码 0/2/3、stdout 纯 JSON、中文不乱码、`--pretty`、冲突阻断、续租、解锁 |

## 5. 已踩过的坑（别再踩）

1. `conn.executescript()` **隐式 COMMIT**，会打断外层 `BEGIN IMMEDIATE` → 迁移改成语句元组逐条 `execute`。
2. FTS5 外部内容表不能用 `SELECT rowid ... LIMIT 1` 判断索引是否为空（会回读 content 表）→ 用 `events_fts_docsize`。
3. 用户输入直接进 `MATCH` 会因 `"`/`(`/`-`/`:` 抛 `OperationalError` → 整句加双引号变短语查询 + 降级 LIKE。
4. `multiprocessing` 的 Queue/Pipe 在沙箱不可用；日志绝不能走 stdout（那是 MCP 协议通道）。
5. `os.replace` 写文件必 `PermissionError`；覆写只能 `open(path,"w")` 直接截断。

## 6. 待你决定的三件事

### 6.1 TASK.md 派生（未实现）

需求原文明确写过："覆写 `TASK.md` 时必须在 SQLite 写事务排他锁保护下直接
`open(ROOT / "TASK.md", "w", encoding="utf-8")`。" 但触发时机、模板、失败语义都没写。

我的草案：

- 唯一真相是 `state.db`，`TASK.md` 是**单向投影**，文件头带 `<!-- generated by workspace-state，手改会被覆盖 -->`。
- 内容：当前目标（取 `decisions["project.goal"]`）→ 进行中任务（owner / 文件锁 / next_step / 剩余租约）→ 阻塞与近期决策 → 最近 5 条事件。
- 触发时机三选一：**A** 每次写操作后自动重写；**B** `sync-md` 显式命令 + `complete_task`/`set_decision` 时自动；**C** 读状态时检测 mtime 落后再重写。
- 失败语义：库已提交但 `TASK.md` 写失败（被占用/编码异常）时，**不回滚业务事务**，只在返回里带 `md_warning`。
- 上限：目标 5 行、进行中任务 15 条（超出写 "+N more"）、决策 15 条、事件 5 条。

### 6.2 `get_workspace_state` 字段与截断（原 2.4 被截断）

我已按推断加了 `decisions[]`、`tasks[].expires_at/next_step`、`meta.lease_reaped`。
还想加 `tasks[].lease_remaining_s` 与 `meta.md_stale`，这两个原文没提，请你裁决。

**体积已出现风险（实测）**：

| 数据量 | 压缩后 | 缩进后 |
|---|---:|---:|
| 1 任务 / 5 事件 / 2 决策 | 1,647 B | 2,050 B |
| 3 任务 / 5 事件 / 2 决策 | 2,183 B | 2,722 B |

而 `MAX_STATE_TASKS=30`、summary 截 160 字，最坏 8~10 KB。请给出**字段级截断参数**
（我倾向：任务上限 8、summary 截 80 字、状态视图不带 `files_changed`、事件默认 3 条，
但先听你的）。

### 6.3 CLI 契约

我已按 §3 实现。请指出：子命令/参数命名有没有会让 Agent 误用的地方（例如 `done` vs `complete`、
`--files` 用 `nargs="*"` 会不会吃掉后续参数）、退出码 3 与 2 的边界是否合理。

## 7. 请输出

1. **TASK.md 派生最终规则**：触发时机（A/B/C 选哪个+理由）、可粘的 Markdown 模板、长度上限、
   `md` 写失败时的返回值语义；如果认为"自动派生"不值得做，直接说并给替代。
2. **2.4 字段裁决**：`lease_remaining_s` / `md_stale` 留不留？还缺什么？给出保持 < 2 KB 的**具体参数**。
3. **CLI 契约修正**：逐条列出该改的参数名/默认值/退出码，并说明为什么。
4. **风险清单**：这套"CLI + 自动派生 md + 惰性租约"最可能翻车的 3 个场景（并发、编码、持锁做 I/O 等）。
5. **验收断言**：6~10 条最小断言（能落成 `check(name, cond)`），覆盖：md 内容与 db 一致、md 写失败不否决业务、
   并发下 md 不撕裂、体积不超预算。
6. **是否过度设计**：若认为这套东西对单人毕设偏重，直接说，并给更轻的替代。

## 8. 输出纪律

- 不要给"装依赖 / 换数据库 / 上 Redis / 起守护进程"的方案（沙箱装不了包，要求零依赖、无后台进程）。
- 不要建议重写事务层、锁逻辑、协议层。
- 每条结论落到"改哪个函数 / 加什么参数 / 写什么 SQL / 断言怎么写"。
- 中文回答。
