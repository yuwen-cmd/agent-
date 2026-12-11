# 工作区状态板唤醒（dsh-workspace-state · v1.3 四态版）

## 它解决什么

workspace-state 状态板要求每个会话先跑 `cd` + `s.cmd resume`。手动步骤一多，Agent 就会绕过它直接干活，锁和决策账本就失效。这个插件把这一步挪到 `agent/pre-step`：**会话第一轮自动完成开局**，用户直接说自然语言即可。

## 行为

1. 在首个 `agent/pre-step` 取当前会话工作区 `cwd`；
2. 探测工作区（v3.2）：
   - 先按 `resolveWorkspaceRoot` 归并：祖先 `.agent/state.db` → 最近 `.git` 的
     Monorepo 根 / Worktree 主仓（`gitdir` + `commondir`）；
   - 局部 `<root>/.agent/state.db`、全局 `~/.agent/global.db`；工程指纹同样按 root 判定；
   - 三者皆无 → **no-op**：不启动子进程、不注入、不写日志；
   - 有局部库或工程指纹（且无 `no-global`）时，首轮追加 `--ensure-global` 静默建空全局库；
3. 解析内核（零依赖 `server.py`，三级回退 + 版本择优）：
   - 优先 `<root>/.agent/mcp-state-server/server.py`；
   - 其次比较 `~/.agent/server.py` 与插件同仓 `server/server.py` 的 `SERVER_VERSION`
     （只读前 512 B），选高版本，平手优先家目录；不可解析/截断的一方视为低版本；
   - 都不可用 → 静默跳过；
4. 以 `cwd` 为该工作区执行一次：
   ```text
   python -X utf8 <server> --cli resume --harness dsh --no-create-local [--ensure-global] --role dev
   ```
   超时 3000 ms（`timeoutMs` 可配），`windowsHide: true`，不弹窗；
   `--no-create-local` 固定透传：未纳管目录绝不创建 `.agent/` 或 `state.db`；
   `--ensure-global` 仅在「有局部库或工程指纹且无 no-global」时追加；
5. 解析 stdout JSON：
   - 未纳管（无局部库）且全局无命中 → **0 Token 静默**（仍记账）；
   - 已纳管且全空（`managed_empty`）→ 只注入 `stub_line`（≤120 B，含 session_id）；
   - 局部空、全局有命中 → 只注入全局段，并在末尾附同一行局部写提示；
   - 否则按双桶正常注入：
   ```text
   <workspace-state>
   session_id: s-dev-xxxx
   tags: python,windows,dsh
   global: {"decisions":[…≤512 B…]}
   local: {…≤1536 B 的 tasks / decisions / recent_done / events / meta…}
   cold_index: local=[tag1,tag2] | global=[tag3]
   budget: global 310/512B | local 1520/1536B (2 truncated)

   日常状态变更写局部；跨项目通用习惯或本机环境坑追加 --global --tags "..." 或 promote 升格。
   严禁要求用户手动执行 cd。
   </workspace-state>
   ```
   全局桶在前建立通用底线，局部桶在后保证项目决策覆盖全局；总计 ≤2048 B。
   水位行提示被预算裁掉的决策/完工条数，便于按需 `--unpin` 或 `search`。

## 每个会话只做一次（四态机）

`agent/pre-step` 每个步骤都会触发。重复注入会浪费 Token 并击穿前缀缓存，所以插件维护进程内
`Map<dshSessionId, {state, injectedAt}>`：

| 状态 | 含义 | 后续轮次 |
|---|---|---|
| `unmanaged` | 已确认无局部库且未命中全局规则（0 Token 放行） | 只做意图预筛 |
| `global_only` | 无局部库，但已注入命中的全局规则（含 `--ensure-global` 兜底） | 只做意图预筛 |
| `init_guided` | 已下发一次局部建库指引 | 直接放行，不再重复 |
| `managed` | 局部库已存在且完成注入（含 `managed_empty` 存根） | 彻底锁定 |

失败同样记账为 `unmanaged`，避免每一步都重启子进程。

## 未纳管目录的意图预筛（v1.3）

- 仅当 `resolveWorkspaceRoot` 确认无局部库、且会话状态不是 `managed` / `init_guided` 时运行；
- 只取 `messages` 中**最后一条 `role === 'user'`** 的纯文本（兼容 string 与
  `{type:'text', text}` 数组；忽略 assistant/system 与自己注入的 `workspace-state` 消息）；
- 轻量正则匹配中英文开启意图（建立/开启/启用/初始化/创建记忆管理，`init workspace memory` 等）：
  - **未命中**：零子进程、零 Token、直接放行；
  - **命中**：即使目录无 `.git` / `package.json`，也按三级回退解析内核，注入一条 ≤300 B
    的一次性指引（精确 `init --harness dsh` 命令 + “仅当用户确需…否则忽略”语义约束 +
    “建库后用返回的 session_id/cli_prefix 继续”），状态切 `init_guided`；
- 已纳管目录即使说出“建立记忆管理”也走标准注入，**绝不注入建库指引**；
- 插件自身永不创建局部库；真正建库由用户确认后的显式 `init` 执行。

## 降级语义（绝不阻塞对话）

| 情况 | 行为 |
|---|---|
| 无局部库、无全局库、无工程指纹 | 直接放行，零注入、零日志、不启动子进程（命中建库意图时只注入指引，仍不 spawn） |
| 已纳管空库（有局部库、无数据） | 只注入 `stub_line` 单行存根 |
| 三处内核都找不到 | 直接放行 |
| 子进程超时 / 退出码非 0 | `logger.warn` 一行，放行 |
| stdout 不是 JSON 或缺 `session_id`/`state` | 同上 |
| 注入文本超过安全上限 | 同上 |
| 插件自身抛错 | 同上 |

`ctx.workingDirectory.ensure(agent, signal)` 取 cwd 失败时退回 `agent.session.header.cwd`，再退回 `process.cwd()`。

## 与状态机的关系

插件只负责「探测 + 开局 + 注入」；所有状态变更走 CLI：
`claim` / `event` / `complete` 写局部，`decide` / `event --global` 写全局，
`promote` 把局部记录升格。插件内**没有任何状态机业务逻辑**，也不依赖 MCP 通道。

## 配置项

| 键 | 默认 | 说明 |
|---|---|---|
| `role` | `dev` | resume 签发的身份前缀 |
| `harness` | `dsh` | 传给 `resume --harness`，并入 detected_tags |
| `timeoutMs` | `3000` | 子进程超时 |
| `python` | `python` | 解释器；无 torch 依赖，系统 Python 即可 |

## 安装

DSH → **Plugins** → **Add plugin** → 选择本目录（绝对路径）。
装好后**新建会话**才会生效（已存在的会话不追溯）。
