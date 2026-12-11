# Memory · 跨会话记忆管理（workspace-state）

> 独立工具仓：把「多会话上下文管理」从毕设工程里拆出来，工具代码只放这里。
> 第一批使用方：`E:\毕设`（只保留数据：`.agent\state.db` + `TASK.md`）。
> 状态（2026-12-11）：v3.3.0 迭代完成，7 套测试 **393 项断言**全绿；DSH profile 已装载插件 1.3.0；毕设 `s.cmd` 已委托到本仓。

## 它解决什么

多会话并行时，Agent 各干各的：锁互相踩、口径各说各话、新会话从零开始。这套工具把「记忆」拆成三层：

1. **接入层（插件）**：`agent/pre-step` 首轮自动跑 `resume`，把 `session_id` + `<2 KB` 热状态快照注入上下文；每会话一次，失败静默放行。
2. **使用层（CLI）**：模型按需 `search` 查冷历史，按需 `claim/decide/event/complete` 写状态；写操作必须带 `--session`。
3. **存储治理层（server.py + SQLite）**：WAL + `BEGIN IMMEDIATE` + 租约回收 + 2 KB 预算裁剪 + `TASK.md` 单向投影。

## 目录结构

```
E:\Memory\
├─ s.cmd                          # 工作区无关的 CLI 包装（不切 cwd，数据落调用方工作区）
├─ server\                        # 状态引擎（stdlib，零依赖）
│  ├─ server.py                   # CLI + MCP 共用同一套函数
│  ├─ cli_test.py                 # CLI 契约验收
│  ├─ concurrency_test.py         # 并发/锁/租约验收
│  ├─ v22_hardening_test.py       # v2.2 加固回归
│  ├─ memory_v3_test.py           # v3.0 双层记忆验收（迁移/检索/门禁/预算/promote）
│  ├─ mcp_stdio_smoke.py          # MCP stdio 握手冒烟
│  └─ README.md
├─ dsh-plugins\
│  ├─ dsh-workspace-state\        # 在役插件：pre-step 自动注入（v2 双层）
│  │  └─ test\two-tier.e2e.mjs    # 双库 / 仅全局 / 双无 三场景端到端
│  └─ dsh-workspace-state-mcp\    # 归档：MCP 挂载 bundle（已下线）
└─ docs\
   ├─ 设计说明_上下文管理.md       # 设计思路与分层
   ├─ 提示词_插件工作流程图.md      # 生成工作流图的提示词 + 修正版 Mermaid
   ├─ 迁移说明_与毕设分离.md        # 现状、切换记录、剩余步骤
   ├─ 原始_多会话并行方案_给Gemini.md
   └─ 原始_状态记忆引擎v2续做_给Gemini.md
```

## 双层记忆（v3.0）

| 库 | 位置 | 放什么 |
|---|---|---|
| 局部 | `<workspace>\.agent\state.db` | 任务、文件锁、项目专属决策/事件 |
| 全局 | `~\.agent\global.db` | 本机环境坑、通用工具资产、个人交付规矩（跨项目共享） |

- **预建与空态**：`s.cmd init` 可在工作区创建即预建空库（0 任务/0 决策/0 事件），首次真实写入才生成 `TASK.md`；未纳管目录 **0 Token 静默且严格只读**（插件固定传 `--no-create-local`，绝不偷偷建 `.agent\state.db`），已纳管空库只注入一行 ≤120 B 存根（`managed_empty: session=… | write via …`），全局有规则时在全局段末尾附同一行提示。
- **对话显式建库（v3.3）**：`init --harness dsh` 当轮返回 `session_id`（`dsh:<8hex>`）与 `cli_prefix`（有 `s.cmd` 用 `.\s.cmd`，否则用内核绝对路径），建完库当轮即可 `claim/decide/event`，无需重开会话；家目录与磁盘根目录一律 `refuse_unsafe_root`（exit 2），仅当用户确实要求开启记忆管理时由插件下发 ≤300 B 建库指引，未命中意图零子进程。
- **四态会话机（v3.3 插件）**：每个 `dshSessionId` 维护 `unmanaged` / `global_only` / `init_guided` / `managed`；未纳管目录只对最后一条用户消息做中英文正则意图预筛，命中才下发一次性建库指引，已纳管目录绝不注入指引。
- **全局内核兜底**：`init` 会顺手 `ensure_global()`（可用 `--local-only` 关闭）；家目录不可写时局部 init 仍成功并标注 `global_init_skipped`。插件按「局部 server → `~\.agent\server.py` → 插件同仓 `server\server.py`」三级回退；后两者按 `SERVER_VERSION` 择优（损坏/截断视为低版本），内核部署在 `global.db` 写锁内完成，只升不降；损坏内核会被 `ensure_global()` 自动重写修复。
- **工作区归并**：`init` / `resume` / 读写命令默认从 cwd 向上找最近的 `.agent\state.db`，或按 `.git` 主仓根 / Git Worktree 的 `gitdir+commondir` 归并到主仓，Monorepo 子包与各分支共享同一套任务锁；畸形 `.git` 指针安全回退当前目录，向上探测到家目录即停；`--here` 强制在当前目录独立建库。
- **屏蔽开关**：`<workspace>\.agent\no-global` 存在时，跳过全局加载与回退检索（显式 `--global` 写仍允许）。
- **工程指纹门禁**：目录里没有 `.git` / `package.json` / `pyproject.toml` / `.agent\state.db` 等特征时，只加载 `tags` 含 `general` 的通用规矩（纯对话 0 Token 浪费）。
- **标签路由**：自动探测 `node` / `pnpm` / `python` / `windows`（DSH 插件仓额外加 `dsh`），并把 `--harness dsh|claude-code|codex|cursor` 并入路由标签；无 `--role` 时自动签发 `<harness>:<8hex>`、缺省 `cli:<8hex>`；MCP 工具基线 9 个：`resume_session` 闭环会话对齐，`init_workspace` 支持 `here/no_gitignore/local_only/harness` 当轮建库并懒建全局，新建库同会话写入免 `active_locks_hint`。
- **分桶预算**：全局桶 ≤512 B + 局部桶 ≤1536 B，总计 ≤2048 B；无全局时局部独享 2048 B；`resume` 末尾输出 `budget: global 310/512B | local 1520/1536B (2 truncated)` 水位行。
- **检索与时效**：`events_fts` / `decisions_fts` 统一 `trigram`，中英文子串可查；关键词 <3 字符自动退回 `LIKE`；局部 0 命中回退全局；`--tag <tag>` 可按标签精确召回（带 `tag` 查全局时不再按项目标签过滤）；单次输出 ≤1024 B。结果摘要带 `[YYYY-MM-DD]` 日期前缀并按 BM25 分档 + 近期优先排序；`deprecate` 只打 `deprecated` 标签（不删记录，系统标签豁免 8 个上限），默认检索排除记录及其归档历史，`--include-deprecated` 可审计。
- **备份**：`backup` 用 `sqlite3.backup` 做 WAL 安全在线热备份，默认文件名用 `O_CREAT|O_EXCL` 原子占位（同秒并发自动 `-1/-2`），落 `<db_dir>\backups\` 并执行 `integrity_check`；源缺失/非法 `--out` 在创建任何文件前拒绝。
- **降级**：`~\.agent\global.db` 损坏（非 SQLite 字节）时，`resume` / `search` 跳过全局并在 `warnings` 标注 `global_db_corrupt`，局部读写不受影响。
- **升格**：`promote` 默认冷态（`pinned=0`），`--pin` 才进全局热桶；家目录不可写时先局部打 `candidate-global` 暂存，恢复后 `promote --flush-candidates` 批量升格并剥离暂存标签。

## 代码与数据分离（关键约定）

| | 位置 | 说明 |
|---|---|---|
| 工具代码 | `E:\Memory`（本仓） | 插件、server、测试、文档 |
| 工作区数据 | `<workspace>\.agent\state.db` | **唯一真相**，每个项目一份，互不干扰 |
| 人读视图 | `<workspace>\TASK.md` | 由 state.db 同事务生成，**禁手改** |

本仓不保存任何项目的 `state.db`。`s.cmd` 不 `cd`，工作区根由 server 按「祖先 `.agent\state.db` → `.git` 主仓根 / Worktree」解析；要强制当前目录建库用 `--here`。

## 快速使用（在项目根目录）

```bat
E:\Memory\s.cmd init                          rem 预建空库（局部 + 全局），不写 TASK.md
E:\Memory\s.cmd init --harness dsh             rem 当轮签发 dsh: session + cli_prefix
E:\Memory\s.cmd init --local-only             rem 只建局部库
E:\Memory\s.cmd init --global                 rem 只建机器级全局库并部署内核
E:\Memory\s.cmd init --here                     rem 忽略向上归并，强制当前目录建库
E:\Memory\s.cmd init --no-gitignore           rem 不自动补 .gitignore
E:\Memory\s.cmd resume --ensure-global        rem 开场时顺手确保全局库（默认只读）
E:\Memory\s.cmd resume --harness claude-code  rem 按客户端路由全局规则
E:\Memory\s.cmd state --limit-events 5
E:\Memory\s.cmd claim --task-id <id> --title "<名>" --session s-dev-xxxx
E:\Memory\s.cmd event --task-id <id> --summary "<≤100字>" --session s-dev-xxxx
E:\Memory\s.cmd decide --key <k> --value "<v>" --rationale "<why>" --session s-dev-xxxx
E:\Memory\s.cmd complete --task-id <id> --summary "<结论>" --evidence "<命令与结果>" --session s-dev-xxxx
E:\Memory\s.cmd search "<关键词>"                    rem 局部优先，0 命中回退全局
E:\Memory\s.cmd search "<关键词>" --local            rem 只查局部
E:\Memory\s.cmd search "<关键词>" --include-deprecated  rem 审计已废弃记录
E:\Memory\s.cmd search --tag "<标签>"                rem 按标签精确召回（可加关键词组合）
E:\Memory\s.cmd deprecate --type decide --id <key> --reason "<原因>"   rem 逻辑废弃，不删库
E:\Memory\s.cmd decide --global --key <k> --value "<本机环境坑>" --tags "node,windows" --session s-dev-xxxx
E:\Memory\s.cmd event  --global --summary "<通用坑>" --tags "general" --session s-dev-xxxx
E:\Memory\s.cmd promote --type decide --id <key> --tags "general" --session s-dev-xxxx
E:\Memory\s.cmd promote --type decide --id <key> --pin --session s-dev-xxxx   rem 升格为热决策
E:\Memory\s.cmd promote --flush-candidates --session s-dev-xxxx               rem 批量升格 candidate-global
E:\Memory\s.cmd backup                        rem 局部库 WAL 在线热备份 + integrity_check
E:\Memory\s.cmd backup --global --out D:\bak\global.db
```

- 退出码：`0` 成功 / `2` 参数错 / `3` 业务拒绝（锁冲突等） / `1` 内部错误。
- `claim` / `complete` / `heartbeat` / `release` **禁止** `--global`（任务与文件锁只属于局部工作区），传了直接 exit 2。
- stdout 永远是单行 JSON；长输出先落 `.tmp` 再过滤。
- 直接 `python server\server.py` 或 `s.cmd` 都以「当前目录」为起点解析工作区根（向上归并 / Worktree）；显式设 `AGENT_STATE_DB` 可覆盖。

## 验证本仓

```bat
python server\cli_test.py
python server\v22_hardening_test.py
python server\memory_v3_test.py
python server\concurrency_test.py
python server\mcp_stdio_smoke.py
node --experimental-test-isolation=none --test dsh-plugins\dsh-workspace-state\test\pre-step.test.mjs
node dsh-plugins\dsh-workspace-state\test\two-tier.e2e.mjs   rem 需真实 python 子进程；沙箱内需完全权限
```

> 沙箱内 Node 默认子进程隔离会报 `spawn EPERM`，加 `--experimental-test-isolation=none` 即可；
> 端到端脚本自己 spawn python，受限沙箱里会 EPERM，需在完全权限下跑。
> 测试统一用系统临时目录下的普通目录（不用 `mkdtemp`：其 0700 DACL 在沙箱里写不进去）。

## 与毕设的关系

- `E:\毕设` 是**第一个使用方**，不是工具的家：它只该有 `.agent\state.db`、`TASK.md` 和调用 `s.cmd` 的习惯。
- DSH profile 的插件 link 已切到本仓（`E:/Memory/dsh-plugins/dsh-workspace-state`），**重启 DSH 后**新会话生效。
- `E:\毕设\s.cmd` 已改为**委托入口**（`pushd` 到毕设根 → `call E:\Memory\s.cmd`），旧副本作为 fallback 保留。
- `E:\毕设\.agent\` 里的旧工具副本因红线「禁 rm/mv」+ 沙箱 ACL 禁删，暂留待清理；见 `docs/迁移说明_与毕设分离.md`。

## 红线

- 禁 `rm` / `mv` / `os.replace`；零第三方依赖；`TASK.md` 禁手改。
- 插件只做「读 + 注入」，状态机业务只在 `server.py`。
- 任何辅助设施失败都必须放行，绝不阻塞主对话。
