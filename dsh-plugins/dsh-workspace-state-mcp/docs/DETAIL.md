# 工作区状态板 MCP（dsh-workspace-state-mcp）

这是一个**纯配置型 bundle**：没有 Host/Client 代码，只往 profile 里插一行
`@deepseek-ai/dsh-mcp-client`，把 `E:\毕设` 的状态板挂成 MCP 服务。

## patch 内容

```yaml
- insert:
    - id: workspace-state-mcp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: workspace
        transport: stdio
        command: python
        args: [-X, utf8, .agent/mcp-state-server/server.py, --mcp]
        cwd: E:\毕设
        failOnStartupError: true
```

## 暴露的工具

挂上后模型可直接调用（按 MCP 常规命名应为 `mcp__workspace__<tool>`）：

| 工具 | 用途 |
|---|---|
| `get_workspace_state` | 读任务 / 决策 / 事件 / 最近完工 |
| `claim_task` | 领任务并锁文件 |
| `append_event` | 追加进度（隐式续租） |
| `complete_task` | 收尾并释放锁 |
| `set_decision` | 写决策（`pinned` 可选） |
| `search_memory` | FTS 检索 |

## 注意事项

1. `server.py` 的 `main()` 对未知参数一律进 MCP serve 模式，所以 `--mcp` 是显式声明、非必需。
2. `cwd` 写死 `E:\毕设`：本 bundle 是**项目专用**，换项目要改 `cwd`（或删掉 `cwd` 让它继承会话工作区）。
3. `failOnStartupError: true` 会让 workspace 不存在时该行报错；如需软失败可改 `false`。
4. 未安装前，本 bundle 不产生任何效果。
