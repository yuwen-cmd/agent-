# workspace-state · v3.2 三层本地记忆引擎 + 双层记忆

给"多个 Agent 会话并行改同一个仓库"用的状态板，一个 SQLite 装三件事：

| 层 | 存哪 | 回答什么 |
|---|---|---|
| 任务层 | `tasks` | 谁在做什么、锁了哪些文件、租约到几点 |
| 决策层 | `decisions` | 什么已经定了（模型/口径/部署），带版本、理由与 `tags` |
| 情景层 | `events` + `events_fts` + `decisions_fts` | 之前发生过什么（trigram 子串检索 + 决策历史） |

v3.0 起分两个物理库：局部 `<workspace>/.agent/state.db`（任务/锁/项目决策）与
全局 `~/.agent/global.db`（本机环境坑、通用工具资产）。两者共用同一套 schema 与业务函数，
全局库没有任务锁语义。`<workspace>/.agent/no-global` 可关闭该工作区的全局加载。

双模入口：**MCP stdio**（给支持 MCP 的客户端）+ **CLI**（`s.cmd`，给任何能跑 shell 的会话）。
两者共用同一套业务函数与事务，不存在两套逻辑。

```
E:\毕设\
├── s.cmd                         # CLI 入口：s <子命令> ...
├── TASK.md                       # 单向派生（自动生成，别手改）
└── .agent\
    ├── state.db                  # WAL；已 gitignore
    └── mcp-state-server\
        ├── server.py             # MCP + CLI 双模，零依赖
        ├── concurrency_test.py   # 并发/租约/迁移/预算/派生 验收
        ├── mcp_stdio_smoke.py    # 协议层冒烟（真子进程）
        └── cli_test.py           # CLI 契约验收
```

## 1. 为什么零依赖

本机沙箱禁止文件改名/删除（`Deny Everyone: DeleteSubdirectoriesAndFiles`）：`pip install` 连 `six`
都装不上、`python -m venv` 的 ensurepip 也失败，npm 同理。所以不依赖官方 `mcp` SDK，直接实现
NDJSON JSON-RPC 2.0（`initialize` / `notifications/initialized` / `ping` / `tools/list` / `tools/call`）。

## 2. CLI（今天就能用）

```powershell
cd E:\毕设
.\s.cmd init --role ml                      # {"ok":true,"session_id":"s-ml-7743"}
$env:AGENT_SESSION_ID = "s-ml-7743"         # 之后可省略 --session

.\s.cmd state                                # 默认 3 条事件，压缩 JSON
.\s.cmd claim   --task-id fix-onnx --title "修导出" --files ml/export_onnx.py,ml/serve.py --next-step "跑 smoke"
.\s.cmd event   --task-id fix-onnx --summary "导出脚本改完"
.\s.cmd complete --task-id fix-onnx --summary "已验收"      # 别名 done
.\s.cmd decide  --key model.backbone --value "dinov2_vitb14@224" --rationale "0.7803 胜出"  # 别名 decision/set-decision
.\s.cmd search  "onnx"                       # 局部优先；0 命中回退全局
.\s.cmd search  "onnx" --local               # 只查局部
.\s.cmd search  --tag "windows"              # 按标签精确召回（可单独使用）
.\s.cmd decide  --global --key env.node --value "pnpm 必须 --offline" --tags "node,pnpm"  # 写全局库
.\s.cmd event   --global --summary "Windows 长路径要开 LongPaths" --tags "general" --session s-ml-7743
.\s.cmd promote --type event --id 12 --tags "general"     # 局部事件脱敏升格（默认冷态）
.\s.cmd promote --type decide --id model.k --pin          # 显式升格进全局热桶
.\s.cmd promote --flush-candidates                        # 批量升格 candidate-global 暂存
.\s.cmd sync-md                              # 只重写 TASK.md
```

- **会话必须显式**：`claim` / `event` / `complete`（非 `--force`）要求 `--session` 或 `AGENT_SESSION_ID`，
  两者都为空直接 exit 2。v2.0 起不再隐式派生 PID 身份——一次性身份会让"谁占着锁"变成谜。
- `--files` 三种写法都行：空格分隔、逗号分隔、重复传参（`--files a,b c --files d`）。
- 输出：默认单行压缩 JSON；`--pretty` 缩进。**stdout 只有 JSON**，日志走 stderr。
- 退出码：`0` 成功 / `2` 参数或输入校验错 / `3` 业务拒绝（锁冲突、任务不存在等）/ `1` 内部异常。

## 3. MCP（客户端支持时）

```json
{
  "mcpServers": {
    "workspace-state": {
      "command": "C:\\Users\\tianxuan4\\AppData\\Local\\Programs\\Python\\Python313\\python.exe",
      "args": ["E:\\毕设\\.agent\\mcp-state-server\\server.py"],
      "env": { "AGENT_STATE_DB": "E:\\毕设\\.agent\\state.db" }
    }
  }
}
```

6 个工具：`get_workspace_state` / `claim_task` / `append_event` / `complete_task` / `set_decision` / `search_memory`。
业务拒绝走 `result.isError = true` + `reason`，协议错误才回 `-326xx`。

## 3.5 双层记忆与开局门禁（v3.0）

**写入作用域**：`decide` / `event` 默认写局部，`--global` 写 `~/.agent/global.db`（首次自动建库，
并把零依赖内核复制到 `~/.agent/server.py`）。`claim` / `complete` / `heartbeat` / `release`
传 `--global` 直接 exit 2——任务与文件锁不属于全局。`promote --type <decide|event> --id ...`
把局部记录重新过一遍脱敏管道后升格进全局。

**resume 四道门禁**：

1. 工程指纹：无 `.git` / `package.json` / `pyproject.toml` / `.agent/state.db` 等特征时，
   全局段只放 `tags` 含 `general` 的规则；
2. 标签路由：自动探测 `node` / `pnpm` / `python` / `windows` / `dsh`，只注入空标签、
   `general` 或与探测结果有交集的全局规则；
3. 分桶预算：全局 ≤512 B 在前、局部 ≤1536 B 在后，总计 ≤2048 B；无全局时局部独享 2048 B；
4. 冷区目录：末尾一行 `cold_index: local=[..] | global=[..]`，只给主题词不给正文。

**检索**：`events_fts` / `decisions_fts` 都是 `tokenize='trigram'` 的外部内容表，
中英文子串直接查；关键词 <3 字符退回 `LIKE '%kw%'`；局部 0 命中且未指定 `--local`
时回退全局（按 detected_tags 过滤）；单次输出裁剪到 ≤1024 B。

**迁移**：旧库启动时自动补 `tags` 列，并把旧的 unicode61 `events_fts` 删表重建为
trigram（含触发器与 `rebuild` 回填），数据不动。

**v3.1 收敛**：

- `promote` 默认写 `pinned=0`（冷区），`--pin` 才进全局热桶；`--flush-candidates`
  批量升格带 `candidate-global` 的局部记录，成功后在同一局部事务里剥离该标签。
- 标签治理：`general` 是全局保留字（局部写入 exit 2）；未知标签允许写入并回
  `warnings`（stderr 同步提示，stdout 仍是单行 JSON）。
- 家目录只读：`decide/event --global`、`promote` 返回
  `reason=global_unavailable` + `fallback` 降级提示（exit 3）。
- `resume` 末尾追加水位行 `budget: global N/512B | local M/1536B (X truncated)`，
  `truncated` 统计被 512/1536 上限裁掉的 pinned 决策与 recent_done。
- `search --tag <tag>`：无需关键词即可按标签精确召回，仍遵循局部优先 / 0 命中回退全局 /
  `--local` `--global` 路由与 ≤1024 B 输出上限。带 `tag` 检索全局时只按标签精确匹配，
  **不再叠加 `detected_tags` 路由过滤**（纯关键词回退仍保持该过滤）。
- `decide` 覆写已存在 key 时回显 `overwrote: {old_value, updated_at}`。

**v3.2 预建 / 空态 / 多 Harness**：

- `init` 幂等预建局部空库：不写 `TASK.md`，自动补 `.gitignore`（有 `.git` 或已有文件时，
  `--no-gitignore` 可关）；已存在时只做 Schema 检查并返回 `already_exists=true`。
- `init --global` 预建机器级全局库 + 部署内核；家目录不可写仍 exit 3 + `global_unavailable`。
- `ensure_global()` 幂等辅助函数：双产物已在则跳过；缺失则建库；不可写返回
  `global_init_skipped=true` 而不中断。
- 局部 `init` 默认顺手 `ensure_global()`（`--local-only` / `.agent/no-global` 可关）；
  家目录只读时局部 init 仍 exit 0，仅标注 `global_init_skipped`。
- `resume --ensure-global` 供插件首轮使用；不带该参数保持纯只读。
- `resume` 返回 `local_empty` / `global_empty`；`local_empty=true` 时省略 `state` 正文。
  插件在双空时 0 Token 不注入。
- `--harness <name>` 并入 `detected_tags`；内置白名单加入 `claude-code` / `codex` / `cursor`，
  插件默认传 `--harness dsh`。

**v3.2.0 补丁包（P1–P6）**：

- **P1 预建空库启用**：未纳管目录仍 0 Token；已纳管空库返回 `managed_empty` +
  `stub_line`（≤120 B），插件只注入这一行；局部空、全局有规则时在全局段末尾附该行。
- **P2 内核版本治理**：`SERVER_VERSION`（及 `(3,3,0)` 元组）位于文件头 512 B；
  `ensure_global()` 在 `global.db` 的 `BEGIN IMMEDIATE` 内就地覆写内核（不 `os.replace`），
  只升不降；插件对 `~/.agent/server.py` 与同仓内核按版本择优，平手优先家目录。
- **P3 工作区归并**：`resolve_workspace_root()` 支持祖先 `.agent/state.db`、Monorepo 的
  `.git` 根、Git Worktree（`gitdir` + `commondir`）；`init`/`resume` 返回
  `workspace_root` / `resolved_from`；`--here` 强制当前目录独立建库。
- **P4 多 Harness 身份**：自动签发的 session_id 为 `<harness>:<8hex>`；无 role/harness 时
  `cli:<8hex>`；显式 `--session` 原样保留。MCP 跳过 resume 直接写 claim/decide/complete 时
  追加 `active_locks_hint`（活跃任务 id/owner/locked_files）。
- **P5 冷区时效**：`deprecate --type decide|event --id ... [--global] [--reason ...]` 逻辑废弃，
  decisions 同步 `pinned=0` 并归档；`search` 默认排除 `deprecated`，
  `--include-deprecated` 可审计；结果带 `[YYYY-MM-DD]` 前缀，BM25 分档 + 近期优先。
- **P6 热备份**：`backup [--global|--local] [--out <file>]` 用 `sqlite3.backup` 在线备份，
  默认落 `<db_dir>/backups/<stem>-YYYYMMDD-HHMMSS.db`，并执行 `PRAGMA integrity_check`。

**v3.2.0 封版收口**：

- MCP 第 8 个工具 `resume_session`：支持 `role` / `harness` / `ensure_global` /
  `no_create_local`，成功后本进程写入不再附 `active_locks_hint`。
- `resume --no-create-local`：未纳管目录严格只读，不创建 `.agent/` 或 `state.db`；
  插件固定透传。`local_empty=true`、`managed_empty=false`。
- `search` 默认按 key 过滤“现行决策已 deprecated”的 `decision_history`；
  `--include-deprecated` 保留完整归档。
- `backup` 默认名用 `O_CREAT|O_EXCL` 原子占位（冲突 `-1..-999`），
  源缺失 / `--out` 为目录 / 父路径不可写在创建文件前返回结构化错误。
- 降级：`global.db` 损坏时 `resume` / `search` 跳过全局并回 `warnings: ["global_db_corrupt"]`；
  `ensure_global()` 识别损坏/截断内核后重写修复。
- `init` 的 `.gitignore` 追加兼容无末尾换行、UTF-8 BOM 去重；只读文件返回
  `gitignore_updated=false` + `warnings: ["gitignore_not_writable"]`，不影响建库。

**v3.3.0 对话显式建库 / 全局懒建闭环**：

- `init` 新增 `--harness <name>`：局部建库成功即返回 `session_id`（`<harness>:<8hex>`，
  缺省 `cli:<8hex>`）与 `cli_prefix`（有 `s.cmd` 用 `.\s.cmd`，否则用
  `python -X utf8 "<server 绝对路径>" --cli`），建完当轮即可写任务/决策。
- 危险目录硬拦截：目标等于家目录或磁盘根（`root == root.parent`）时 exit 2，
  返回 `{"ok":false,"error":"refuse_unsafe_root","workspace_root":...}`，不创建任何文件；
  CLI 与 MCP 共用同一逻辑。
- MCP 第 9 个工具 `init_workspace`：`here` / `no_gitignore` / `local_only` / `harness`；
  新建库自动记入 `_MCP_RESUMED`，复用老库不记入，仍提示先 `resume_session`。
- 全局库继续自动懒建：局部 `init`（非 `--local-only`）照常 `ensure_global()`，内核只升不降。

## 4. 并发与租约

| 机制 | 说明 |
|---|---|
| 写事务 | `BEGIN IMMEDIATE` + 8 次退避；WAL + `busy_timeout=5000` |
| 文件锁 | 仅 `in_progress` 持有；相等、父子目录、大小写不敏感都算冲突 |
| 租约 | `claim --ttl 90` 写 `expires_at`；`event` 隐式续租 90 分钟 |
| 回收 | `state` / `claim` 触发；过期 → `blocked`、释放锁、summary 加 `[lease_expired]`、清 owner |
| 收尾 | `complete` 释放全部锁并清 `expires_at` |

## 5. 状态视图的 2 KB 硬预算

`get_workspace_state` 默认 8 个任务 / 10 条决策 / 3 条事件，summary 与 next_step 截 60 字。
压缩序列化超 2048 字节时按序裁剪：决策 rationale → 事件压到 1 条 → 砍非 in_progress 任务 →
文本压到 30 字 → 决策只留 3 条 → 最后才砍 in_progress（至少留 1 条），并置 `meta.budget_trimmed=true`。

## 6. TASK.md 是投影，不是真相

唯一真相是 `state.db`。`TASK.md` 由 `_sync_task_md()` 在**写事务持锁期间**直接 `open(..., "w")` 覆写
（沙箱禁止 rename/临时文件，所以没有原子替换；靠库级排他锁保证不撕裂）。
`claim / event / complete / decide` 提交前自动同步，也可 `s sync-md` 手动触发。
写入失败（比如被编辑器占用）**不回滚业务**，只在返回里带 `md_warning`。

**别手改 TASK.md**——下一次任何写操作都会覆盖。要表达"目标/结论"用 `s decide`，要表达"在干什么"用 `s claim`。

## 7. 测试

```powershell
cd E:\Memory\server
python concurrency_test.py     # 并发/锁/租约/迁移/预算/派生
python mcp_stdio_smoke.py      # MCP 协议全链路（9 工具）
python cli_test.py             # CLI 契约（含 s.cmd）
python v22_hardening_test.py   # v2.2 加固回归
python memory_v3_test.py       # v3.3 双层记忆（迁移/trigram/门禁/预算/promote/init/建库）
```

三者都用临时库（`AGENT_STATE_DB`）+ 临时派生路径（`AGENT_TASK_MD`），不会碰真实 `state.db` / `TASK.md`。

## 8. 已知限制

1. 没有"登记待办"的命令：`claim` 一定会置 `in_progress` 并占用租约；纯 backlog 目前只能直接写库。
2. TASK.md 的 Recent Events 会混入 `[DECISION]` 事件（决策也写事件），信息密度偏低。
3. 无跨机器同步（本地文件 + 单机 SQLite）。
4. `.tmp/pip-*` 是装 SDK 失败留下的空目录，受 ACL 限制删不掉，已 gitignore。
