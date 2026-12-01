# DM Persona Agent

对象优先的微信私聊 Agent，旁路运行在原群控台旁。

- 原群控台 **8078 不动**
- 本服务默认 **8091**
- **模型配置**读写共享的 `runtime/agent-console/config.json`（与 8078 共用）
- **人设 / 任务 / 聊天记录**按对象（好友 username）存储
- 发送侧依赖 `agent_console/wechat_controller.py`：优先复用独立聊天窗，并与 LLM 并行开窗以降低延迟

## 启动

```bash
rsync -av dm-agent/ root@HOST:/opt/dm-agent/
cd /opt/dm-agent && docker compose up -d
```

默认建议配置：

- `poll_interval_seconds=3`
- `history_turns=4`
- `switch_delay_seconds=0.5`
- `send_delay_seconds=0.6`

WireGuard 示例：`http://10.66.66.1:8091/`

迁机 / 备份恢复见仓库文档：[`docs/BACKUP_RESTORE.md`](../docs/BACKUP_RESTORE.md)。
