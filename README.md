# workspace-state · 跨会话记忆管理

> 给多会话 AI 编程加一层**可审计、可共享、两级存储**的记忆。
> 局部库跟项目走，全局库跟机器走；对话里说一句就能建库，但绝不偷偷建。

当前版本：**server 3.3.0 / DSH 插件 1.3.0**  
仓库：[github.com/yuwen-cmd/agent-](https://github.com/yuwen-cmd/agent-)

---

## 1. 项目自述

### 它解决什么问题

多会话并行时，AI 编程常见三类失控：

1. **失忆**：新会话从零开始，不知道项目目标、已做的决策、踩过的坑；
2. **撞车**：多个会话同时改同一批文件，锁互相踩；
3. **口径漂移**：同一个问题，不同会话给出不同结论，没人记得上一版。

workspace-state 把“记忆”拆成三层：

```text
接入层（DSH 插件）
  agent/pre-step 首轮自动 resume，注入 session_id + ≤2 KB 热状态
        │
使用层（CLI / MCP）
  claim / decide / event / complete / search / deprecate / backup
        │
存储治理层（server.py + SQLite）
  WAL + BEGIN IMMEDIATE + 租约回收 + 分桶预算 + TASK.md 单向投影
```

### 核心设计

| 设计 | 说明 |
|---|---|
| **双层记忆** | 局部 `<workspace>\.agent\state.db` 存项目任务/决策/事件；全局 `~\.agent\global.db` 存跨项目环境坑与通用规矩 |
| **代码与数据分离** | 工具代码在本仓；项目数据只落在各工作区，本仓不保存任何 `state.db` |
| **对话显式建库** | 插件只识别意图并下发一次 ≤300 B 指引；真正 `init` 由用户确认后的 AI 工具调用执行 |
| **四态会话机** | `unmanaged / global_only / init_guided / managed`，已纳管目录绝不重复注入建库指引 |
| **全局自动懒建** | 局部 `init` 顺手 `ensure_global()`；家目录只读时仍 exit 0 并标注 `global_init_skipped` |
| **标签路由** | `node / pnpm / python / windows / dsh / claude-code / codex / cursor` 等标签决定全局规则是否注入 |
| **分桶预算** | 全局 ≤512 B + 局部 ≤1536 B，总计 ≤2048 B；超限按优先级裁剪并输出水位行 |
| **可审计** | `deprecate` 只打标签不删记录；`backup` 在线热备份并 `integrity_check`；`search --include-deprecated` 可回看 |
| **失败放行** | 插件子进程超时、坏 JSON、内核缺失、全局库损坏都不阻塞主对话 |

### 不是什么

- 不是云同步：本地文件 + 单机 SQLite，无跨机器复制；
- 不是向量数据库：检索用 SQLite FTS5 `trigram`，零第三方依赖；
- 不是自动替你写代码的 Agent：它只维护“任务 / 决策 / 事件”三类状态。

---

## 2. 目录结构

```text
<repo>\
├─ s.cmd                          # 工作区无关的 CLI 入口（不切 cwd）
├─ server\
│  ├─ server.py                   # CLI + MCP 共用内核（Python stdlib）
│  ├─ cli_test.py                 # CLI 契约
│  ├─ v22_hardening_test.py       # v2.2 加固回归
│  ├─ memory_v3_test.py           # v3.x 双层记忆
│  ├─ concurrency_test.py         # 并发 / 锁 / 租约
│  ├─ mcp_stdio_smoke.py          # MCP stdio 冒烟
│  └─ README.md                   # 内核细节
├─ dsh-plugins\
│  ├─ dsh-workspace-state\        # 在役 DSH 插件（v1.3.0 四态机）
│  │  ├─ index.js
│  │  ├─ test\pre-step.test.mjs
│  │  └─ test\two-tier.e2e.mjs
│  └─ dsh-workspace-state-mcp\    # 归档：旧 MCP 挂载 bundle
├─ docs\                          # 设计说明 / 迁移记录 / 人工验收
├─ AGENTS.md                      # 给 AI 协作者的仓库约定
└─ README.md
```

---

## 3. 快速开始

### 3.1 环境要求

- Python **3.13+**（只用标准库；SQLite 需带 FTS5）
- Windows（`s.cmd`）；Linux/macOS 可直接调 `python server/server.py --cli`
- DSH 插件额外需要 Node **24+**（仅测试用；插件本身零 npm 依赖）

### 3.2 获取代码

```bat
git clone https://github.com/yuwen-cmd/agent-.git E:\Memory
cd /d E:\Memory
```

如果你已经装在别处，下文把 `E:\Memory` 换成实际路径即可。

### 3.3 第一次建库

在**项目根目录**执行：

```bat
E:\Memory\s.cmd init --harness dsh
```

返回示例：

```json
{
  "ok": true,
  "scope": "local",
  "db_path": "E:\\你的项目\\.agent\\state.db",
  "workspace_root": "E:\\你的项目",
  "already_exists": false,
  "session_id": "dsh:1a2b3c4d",
  "cli_prefix": "python -X utf8 \"E:\\Memory\\server\\server.py\" --cli",
  "global_auto_init": true,
  "global_created": true
}
```

- `session_id`：当轮可直接用于 `claim/decide/event`；
- `cli_prefix`：工作区有 `s.cmd` 时为 `.\s.cmd`，否则为内核绝对路径；
- `already_exists`：复用祖先/主仓已有库时为 `true`；
- 家目录、磁盘根目录会被拒绝（`refuse_unsafe_root`，exit 2）。

### 3.4 也可以只用对话

在 DSH 新会话里说：

```text
给当前项目建立记忆管理
```

插件会注入一条 ≤300 B 的指引：

```text
<workspace-state>
init_guidance: 确需开启本项目记忆管理时执行：
.\s.cmd init --harness dsh
否则忽略；用返回的 session_id/cli_prefix 继续。
</workspace-state>
```

AI 读到后执行 `init`，再用返回的 `session_id` 当轮继续写状态。  
插件**不会**自己建库；未命中意图时零子进程、零 Token。

常用触发说法：

```text
建立记忆管理 / 开启项目记忆库 / 初始化局部记忆
新建记忆库 / 打开记忆管理 / init workspace memory
```

---

## 4. 使用说明

### 4.1 写入任务与决策

所有写操作必须带 `--session`：

```bat
rem 认领任务（进入 in_progress，占文件锁）
E:\Memory\s.cmd claim --task-id intern-001 --title "实习期第一个任务" --session dsh:1a2b3c4d

rem 追加进度事件（自动续租）
E:\Memory\s.cmd event --task-id intern-001 --summary "完成环境搭建" --session dsh:1a2b3c4d

rem 写项目决策
E:\Memory\s.cmd decide --key project.goal --value "完成实习期记忆管理接入" --session dsh:1a2b3c4d

rem 完工并释放锁
E:\Memory\s.cmd complete --task-id intern-001 --summary "接入完成" --evidence "pytest 全绿" --session dsh:1a2b3c4d
```

`claim` / `complete` 只允许局部库；传 `--global` 会直接 exit 2。

### 4.2 查看状态

```bat
E:\Memory\s.cmd state
E:\Memory\s.cmd state --limit-events 5
E:\Memory\s.cmd resume --harness dsh
```

`TASK.md` 是 `state.db` 的同事务投影，**不要手改**；下一次写操作会覆盖它。

### 4.3 检索

```bat
E:\Memory\s.cmd search "关键词"                 rem 局部优先，0 命中回退全局
E:\Memory\s.cmd search "关键词" --local         rem 只查局部
E:\Memory\s.cmd search --tag python             rem 按标签精确召回
E:\Memory\s.cmd search "关键词" --include-deprecated
```

- FTS5 `trigram`：中英文子串可查；
- 关键词 <3 字符自动退回 `LIKE`；
- 单次输出 ≤1024 B，摘要带 `[YYYY-MM-DD]` 日期。

### 4.4 全局记忆

```bat
rem 写跨项目环境坑 / 通用规矩（必须带标签）
E:\Memory\s.cmd decide --global --key env.python --value "本机 Python 3.13" --tags "python,windows" --session dsh:1a2b3c4d

rem 把局部决策升格到全局（默认冷态 pinned=0）
E:\Memory\s.cmd promote --type decide --id project.goal --tags "general" --session dsh:1a2b3c4d

rem 升格为全局热决策（会进入 resume 全局桶）
E:\Memory\s.cmd promote --type decide --id project.goal --pin --session dsh:1a2b3c4d

rem 批量升格 candidate-global 暂存记录
E:\Memory\s.cmd promote --flush-candidates --session dsh:1a2b3c4d
```

禁用全局加载：在项目下创建空文件 `.agent\no-global`。

### 4.5 废弃与备份

```bat
E:\Memory\s.cmd deprecate --type decide --id old.key --reason "已被新方案替代"
E:\Memory\s.cmd search "old.key" --include-deprecated   rem 审计

E:\Memory\s.cmd backup                                  rem 局部库热备份
E:\Memory\s.cmd backup --global --out D:\bak\global.db  rem 全局库备份
```

`deprecate` 只打 `deprecated` 标签并归档，不删除记录；默认检索会排除它。

### 4.6 退出码

| 码 | 含义 |
|---:|---|
| `0` | 成功 |
| `1` | 内部错误 |
| `2` | 参数错 / 拒绝（如危险目录、缺 `--session`） |
| `3` | 业务拒绝（锁冲突、库不可写、备份源缺失等） |

stdout 始终是单行 JSON；长输出请重定向到文件后过滤。

---

## 5. DSH 插件

### 5.1 安装

DSH → **Plugins** → **Add plugin** → 选择本仓 `dsh-plugins\dsh-workspace-state`。  
安装后**新会话**生效；已存在的会话不追溯。

### 5.2 四态机

| 状态 | 含义 | 后续轮次 |
|---|---|---|
| `unmanaged` | 无局部库、未命中全局规则 | 只做意图预筛 |
| `global_only` | 无局部库，但已注入全局规则 | 只做意图预筛 |
| `init_guided` | 已下发一次建库指引 | 直接放行，不重复 |
| `managed` | 局部库已存在并完成注入 | 锁定，不再触发 |

### 5.3 边界

- 未纳管目录固定传 `--no-create-local`，**绝不偷建** `.agent\state.db`；
- 意图预筛只看**最后一条用户消息**，忽略 assistant/system/自身注入；
- 已纳管目录即使说“建立记忆管理”也不会再注入指引；
- 子进程失败、坏 JSON、内核缺失全部静默放行。

---

## 6. MCP（可选）

`server.py` 同时提供 MCP stdio 服务，工具基线 **9 个**：

| 工具 | 用途 |
|---|---|
| `get_workspace_state` | 读状态快照 |
| `claim_task` | 认领任务 |
| `append_event` | 追加事件 |
| `complete_task` | 完工/阻塞 |
| `set_decision` | 写决策 |
| `search_memory` | 检索 |
| `deprecate_record` | 逻辑废弃 |
| `resume_session` | 会话对齐，签发 session_id |
| `init_workspace` | 按需建局部库（`here/no_gitignore/local_only/harness`） |

示例配置：

```json
{
  "mcpServers": {
    "workspace-state": {
      "command": "python",
      "args": ["-X", "utf8", "E:\\Memory\\server\\server.py"]
    }
  }
}
```

---

## 7. 配置与环境变量

| 变量 / 文件 | 作用 |
|---|---|
| `AGENT_STATE_DB` | 显式指定局部库路径（覆盖 cwd 归并） |
| `AGENT_GLOBAL_DB` | 显式指定全局库路径 |
| `AGENT_TASK_MD` | 显式指定 `TASK.md` 投影路径 |
| `AGENT_NO_GLOBAL=1` | 本次命令跳过全局库 |
| `.agent\no-global` | 该工作区永久屏蔽全局加载 |
| `AGENT_SESSION_ID` | 缺 `--session` 时的兜底身份（不推荐） |

---

## 8. 测试

```bat
python server\cli_test.py
python server\v22_hardening_test.py
python server\memory_v3_test.py
python server\concurrency_test.py
python server\mcp_stdio_smoke.py
node --experimental-test-isolation=none --test dsh-plugins\dsh-workspace-state\test\pre-step.test.mjs
node dsh-plugins\dsh-workspace-state\test\two-tier.e2e.mjs
```

| 套件 | 断言数 |
|---|---:|
| CLI | 47 |
| v2.2 加固 | 23 |
| v3.x 双层记忆 | 89 |
| 并发/锁/租约 | 68 |
| MCP stdio | 50 |
| 插件单测 | 8 |
| 插件 e2e | 108 |
| **合计** | **393** |

> e2e 需要真实 python 子进程，受限沙箱中需完全权限；单测用 `--experimental-test-isolation=none` 规避 Node 子进程隔离的 `spawn EPERM`。

---

## 9. 设计约束

- **零第三方依赖**：Python 只用标准库；插件零 npm 依赖；
- **禁 `rm` / `mv` / `os.replace`**：删除与替换都靠数据库事务和追加写；
- **WAL + `BEGIN IMMEDIATE`**：所有写操作在短事务内完成；
- **写前脱敏**：`sk-...`、Bearer、token 等常见密钥形态替换为 `[REDACTED]`；
- **`TASK.md` 禁手改**：它是投影，不是真相；
- **失败放行**：任何辅助设施故障都不能阻塞主对话；
- **不污染真实数据**：测试统一使用临时库与隔离 home。

---

## 10. 版本与状态

- `server/server.py`：**3.3.0**
- `dsh-plugins/dsh-workspace-state`：**1.3.0**
- 标签：`v3.3.0`
- 数据库表结构：兼容 v2.2.1 / v3.2，启动时自动迁移
- 本仓不保存任何项目的 `.agent\state.db` / `TASK.md`

## 11. 许可

本仓为个人项目，暂未附开源许可证；如需复用请先联系仓库所有者。
