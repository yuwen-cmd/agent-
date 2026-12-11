# E:\Memory 约定

本仓是**记忆管理工具源码**（DSH 插件 + 状态服务 + 测试 + 文档），不是任何业务项目。

## 改代码前

- 改 `server\`：先跑 `python server\cli_test.py`；涉及并发/租约再跑 `concurrency_test.py`；
  MCP 契约跑 `mcp_stdio_smoke.py`；双层记忆/迁移/检索跑 `memory_v3_test.py`。
- 改插件：`node --test dsh-plugins\dsh-workspace-state\test\pre-step.test.mjs`；
  端到端跑 `node dsh-plugins\dsh-workspace-state\test\two-tier.e2e.mjs`（需真实子进程）。
- 零第三方依赖（Python stdlib + Node 内置）；禁 `rm` / `mv` / `os.replace`。

## 数据约定

- 各工作区数据在 `<workspace>\.agent\state.db`（唯一真相）；`<workspace>\TASK.md` 是同事务投影，**禁手改**。
- 全局记忆在 `~\.agent\global.db`（跨项目共享）；`<workspace>\.agent\no-global` 可关闭。
- 本仓不保存任何项目的 `state.db`；调试时用 `AGENT_STATE_DB` / `AGENT_GLOBAL_DB` 指到 `.tmp`。
- `s.cmd` 不切 cwd：从哪个项目根调用，就读写哪个项目的状态板。

## 与毕设的关系

- `E:\毕设` 是使用方；工具源码正在从它的 `.agent\` 里迁出。
- 迁移未完成（禁删红线），旧副本仍在 `E:\毕设\.agent\`，切换步骤见 `docs\迁移说明_与毕设分离.md`。
