# 提示词：多会话并行开发的"状态同步"方案评审（给 Gemini）

> 用法：整篇复制给 Gemini。文中所有路径/数字都是实测，可直接作为判断依据。
> 你的任务是**评审并给结论**，不是复述我的方案。

---

## 0. 背景

我在做一个毕业设计项目（海关面料图像初筛系统），工作区 `E:\毕设`，Windows 11。
我用 **DSH Desktop**（Electron 客户端，插件体系基于 cordis；会话通过 ACP 协议 `session/new` 创建，
请求体里可以带 `mcpServers` 数组）同时开多个 Agent 会话并行干活。

问题：**多个会话并行时互相踩脚**。典型事故：

1. 会话 A 在改 `ml/serve.py`，会话 B 也在改，后写的覆盖先写的；
2. 会话 A 决定"主模型换 DINOv2"，会话 B 还在按 ResNet 的口径写论文表格；
3. 根目录 `TASK.md`（跨会话状态文件）被两个会话同时改写，后写的把先写的进度抹掉。

我现在的协调手段只有一份 `TASK.md`（纯 Markdown，人工维护），**并发写 = 最后写者赢**，等于没有保护。

## 1. 我已经做了什么（这部分请当作既成事实，不必重新设计）

我在 `.agent/mcp-state-server/` 下写了一个**零依赖**的 MCP stdio 服务，用 SQLite 存状态：

```
E:\毕设\.agent\
├── state.db                   # WAL 模式，已初始化，当前空表
└── mcp-state-server\
    ├── server.py              # 700 行，stdlib sqlite3 + json，手写 NDJSON JSON-RPC 2.0
    ├── concurrency_test.py    # 多进程并发验收，29 项断言全 PASS（6.6s）
    ├── mcp_stdio_smoke.py     # 真子进程 + stdio 握手 + 4 工具全链路，27 项断言全 PASS
    └── README.md              # 配置片段 / 工具契约 / 并发语义
```

两张表（与需求方给的 schema 一致）：

- `tasks(id TEXT PK, title, status ∈ {todo,in_progress,blocked,done}, owner_session,
  locked_files JSON, summary, updated_at)`
- `events(id INTEGER PK AUTOINCREMENT, session_id, task_id, summary ≤100 字,
  files_changed JSON, created_at)`

四个工具：

| 工具 | 语义 |
|---|---|
| `get_workspace_state(limit_events=10)` | 非 done 任务 + 被锁文件 + 最近事件，压缩 JSON，实测 < 2 KB |
| `claim_task(task_id, title, session_id, locked_files[])` | 原子领取：不存在则建；被别人占用或文件冲突则拒并回冲突详情 |
| `append_event(session_id, task_id, summary≤100, files_changed[])` | 追加事件 + 刷新 task.updated_at |
| `complete_task(task_id, session_id, summary, status=done\|blocked)` | 收尾 + **自动释放 locked_files** |

并发实现要点：`journal_mode=WAL`、`busy_timeout=5000`、写操作统一 `BEGIN IMMEDIATE` + 退避重试、
路径归一化为 POSIX 相对路径（解析 `.`/`..`，Windows 口径大小写不敏感，父子目录也算冲突）。

## 2. 关键事实：它现在**没接上任何客户端**

这点很重要，别假设它已经在用：

1. 我这个会话的工具列表里**没有**这 4 个工具，我无法调用它；
2. 本机 DSH 的 profile 配置（`~/.dsh/profiles/desktop/package.json`）里只装了
   `dsh-progress`、`sidebar-todo`、`skill-manager`、`dsh-pet`、`dsh-slash-menu`，
   **没有任何 MCP 插件**，也没有 `mcp.json` / `mcpServers` 这类可粘贴的配置文件；
3. `dsh` CLI 只有 `dsh <profile>` 和 `dsh plugin --profile <name> add <pkg>`，没有 `mcp add`；
4. asar 里能搜到 `mcpServers`（202 处），但都是 ACP SDK 内部：MCP 服务器由**每个会话创建时**
   通过 `session/new` 请求传入，不是从配置文件读的 —— 也就是说，要有某个插件/UI 去填这个字段。
5. `state.db` 现在是空表。**"状态板为空" ≠ "没人在干活"**，第一个会话必须先去登记。

## 3. 环境约束（会直接决定方案可行性，请务必考虑）

这台机器的 DSH 文件沙箱被配置为"工作区可写 + **禁止删除/改名**"（目录上带
`Deny Everyone: DeleteSubdirectoriesAndFiles`）。已实测的后果：

| 操作 | 结果 |
|---|---|
| `pip install <任何包>`（连 `six`） | ❌ `Errno 13 Permission denied`（解包/改名阶段） |
| `python -m venv` | ❌ `ensurepip` 失败 |
| `pip download` 单独下 wheel | ❌ 同样 `Errno 13` |
| `npm install` | 高度可能同样失败（install 大量 rename），未实测 |
| `multiprocessing.Queue` / `Pipe` | ❌ `WinError 5`，命名管道被禁（项目里 DataLoader 因此必须 `--workers 0`） |
| 写工作区内文件、建子目录 | ✅ 正常 |
| 写工作区外（如 `~/.dsh/`） | ❌ 默认拒绝，需人工批准 |

其他：Python 3.13.7、Node 24.16.0、SQLite 3.50.4、无 GPU 无关（不涉及）。
项目**不是 git 仓库**（有 git 可执行文件，但没 `git init`），所以也没有分支/合并/锁的现成能力。

## 4. 我的候选方案

### A. 给现有服务加 CLI 模式（我目前倾向这个）

`python .agent/mcp-state-server/server.py --cli claim --task-id fix-onnx --session s-a --files ml/serve.py`
复用同一套函数与事务，stdout 输出同样的压缩 JSON。任何会话只要能跑 shell 就能读写状态板，
不依赖 MCP 接线。

- 优点：今天就能用；零新依赖；与 MCP 模式共用逻辑，接上客户端后无需迁移。
- 缺点：**靠自觉**，会话不调用就没有保护；Agent 要自己拼命令、解析输出；Windows 控制台编码坑。

### B. 想办法把 MCP 接进 DSH

装一个提供 MCP 配置 UI 的插件，让 `session/new` 带上 `mcpServers`。
问题：需要 pnpm 装包（本机大概率装不上），而且要确认到底有没有这种插件。

### C. 换客户端

把 README 里的 `mcpServers` JSON 粘到 Claude Desktop / Cursor / Claude Code。
问题：离开当前 GUI 的工作流，等于换工具。

### D. 用 git 做隔离

`git init` + 每会话一个 worktree/分支，靠合并解决冲突。
问题：毕设是"一条主线 + 大量实验产物"，分支合并成本可能比冲突本身更高；且二进制/大文件（3.2 GB 图库）不适合进 git。

### E. 退化成串行

同一时间只允许一个会话动代码，其他会话只读。
问题：浪费并行度，但**零实现成本**。

## 5. 我自己的判断（请重点挑刺）

1. 方案 A 是唯一"今天就能落地"的，但它只解决"事后可见"，不解决"事前阻止"——
   一个不听话的会话照样能直接改文件。
2. 真正的防护要么在**文件系统层**（改文件前必须拿到锁），要么在**任务分配层**（每个会话只被允许
   动它领到的文件）。MCP 工具属于后者，且是"自愿遵守"。
3. 我怀疑还需要**租约（lease）**：会话崩溃后锁必须能自动过期，否则整个工作区会被死锁拖住。
   现在的实现只有 `complete_task(force=true)` 这种人工解锁。
4. `TASK.md` 和 `state.db` 会变成两份真相，早晚不一致。也许应该让状态板**生成** TASK.md
   （单向派生），而不是两边都手写。

## 6. 请你回答

1. 在"A 已可用但未接线、B 大概率装不上、C 要换工具、D 项目没 git、E 零成本"这组条件下，
   你会选哪条？如果选 A，还需要补什么才算"够用"？
2. 方案 A 的"靠自觉"问题，在不引入后台守护进程、不装依赖的前提下，有没有更强的约束手段？
   （例如：把 `claim` 做成 shell 包装函数并 hook 到某个必经入口？用文件锁兜底？）
3. 租约/心跳要不要做？如果做，最简实现是什么（例如 `expires_at` 字段 + 读时惰性回收 vs 定时清理）？
4. `TASK.md` 与 `state.db` 双真相怎么处理更稳：保留人工 md 并接受漂移，还是彻底由 db 生成？
5. `session_id` 怎么生成才稳定又不重（DSH 会话没有暴露 id 给我）？
6. 以"两个会话每天并行改同一个仓库"为场景，给出**最小可验收标准**（几条断言即可），
   以及最可能翻车的 3 个失败模式。
7. 如果结论是"这套东西对单人毕设属于过度设计"，请直接说，并给出更轻的替代。

## 7. 回答时的约束

- 不要给"需要联网装依赖"的方案作为首选；如果确实绕不开，请标注为"条件性方案"。
- 不要建议重写已有代码；`server.py` 的事务与锁逻辑已通过并发测试，请在其上增量设计。
- 结论请落在"下一步具体动作"上（改哪个文件、加哪个字段、跑什么验证），不要停在原则层面。
