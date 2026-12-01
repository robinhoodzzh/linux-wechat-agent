# 备份与快速恢复（偏「整机备份」）

目标：服务器要挪作他用时，能尽快在同类 Linux + Docker 环境恢复到「Selkies 可登录 / 8078 可用 / 8091 私聊 Agent 可回」。

> **重要：** 代码仓库只保存程序与文档，不保存微信登录态、解密 key、模型 Key、私聊人设库。  
> 真正能「迅速恢复」的是：**私有仓库里的代码 + 你单独保存的 runtime 备份包**。

## 0. 仓库可见性

请确认 GitHub 仓库为 **Private**：

- 打开：https://github.com/robinhoodzzh/linux-wechat-agent/settings  
- 拉到 Danger Zone → **Change repository visibility** → Private  

若为 Public，不要把含密钥的 `.env` / `config.json` / `keys` 推进仓库。

## 1. 两层备份分别是什么

| 层 | 内容 | 存放哪里 |
| --- | --- | --- |
| A. 代码 | 本仓库（含 `agent_console/wechat_controller.py`、`dm-agent/`） | GitHub Private |
| B. 运行态 | `.env`、微信 `config/`、解密 keys、控制台模型配置、dm-agent sqlite、可选 WireGuard | 加密盘 / 另一台机器 / 对象存储（**不要进 git**） |

没有 B，就只能「重新部署 + 重新扫码登录 + 重配模型/人设」，不能叫迅速恢复。

## 2. 建议备份清单（服务器上）

假设部署根目录为 `/opt/linux-wechat-agent`，DM Agent 在 `/opt/dm-agent`。

**必备：**

```text
/opt/linux-wechat-agent/.env
/opt/linux-wechat-agent/config/                  # 微信登录与本地数据（体积大）
/opt/linux-wechat-agent/runtime/agent-console/   # 模型配置等
/opt/linux-wechat-agent/runtime/wechat-decrypt/keys/
/opt/linux-wechat-agent/runtime/wechat-decrypt/config.json
/opt/dm-agent/docker-compose.yml
/opt/dm-agent/runtime/                           # 对象人设、水位、聊天日志
```

**强烈建议：**

```text
/opt/linux-wechat-agent/runtime/wechat-decrypt/   # 含 decrypted（可加快恢复，可再生成）
/opt/linux-wechat-agent/agent_console/wechat_controller.py  # 若服务器有未提交热修
WireGuard / 反代配置（若你用内网穿透）
docker compose 实际使用的 .env 里 WECHAT_SELF_WXID、账号目录名
```

**可不备 / 可重建：**

- Docker 镜像（可再 pull）
- `decrypted/` 全量（有 keys + 登录态后可再同步）
- 临时日志、`__pycache__`、截图

## 3. 一键打包（在服务器执行）

仓库提供脚本：`scripts/backup-runtime.sh`。

```bash
# 在已部署的服务器上
cd /opt/linux-wechat-agent
bash scripts/backup-runtime.sh /root/wechat-agent-backup

# 生成类似：
# /root/wechat-agent-backup/wechat-agent-runtime-YYYYMMDD-HHMMSS.tgz
# /root/wechat-agent-backup/wechat-agent-runtime-YYYYMMDD-HHMMSS.sha256
```

把 `.tgz` + `.sha256` 拷走（scp/网盘），建议再加一层加密（`age` / `gpg`）。

恢复前先校验：

```bash
sha256sum -c wechat-agent-runtime-*.sha256
```

## 4. 从零恢复到可用（同类服务器）

### 4.1 机器要求

- Linux x86_64 或 arm64
- Docker + Docker Compose
- ≥8GB 内存更稳（Selkies + 微信）
- 开放或隧道：`3000/3001`（或你改过的 Selkies 端口）、`8078`、`8091`（按需）

### 4.2 恢复代码

```bash
git clone git@github.com:robinhoodzzh/linux-wechat-agent.git /opt/linux-wechat-agent
cd /opt/linux-wechat-agent
```

### 4.3 恢复运行态

```bash
# 停掉可能冲突的旧容器
docker ps -a | grep -E 'wechat|dm-agent' || true

# 解压备份（示例）
tar -xzf wechat-agent-runtime-XXXX.tgz -C /
# 若打包时用的是相对路径，按脚本说明解到 /opt
```

确保至少存在：

- `/opt/linux-wechat-agent/.env`
- `/opt/linux-wechat-agent/config/`
- `/opt/linux-wechat-agent/runtime/agent-console/`
- `/opt/linux-wechat-agent/runtime/wechat-decrypt/keys/`
- `/opt/dm-agent/`（代码 + `runtime/`）

若备份里没有最新 `dm-agent` 代码：

```bash
rsync -a /opt/linux-wechat-agent/dm-agent/ /opt/dm-agent/
# 保留原 runtime
```

### 4.4 启动主栈

```bash
cd /opt/linux-wechat-agent
docker compose up -d
docker compose ps
```

浏览器打开 Selkies（默认常见为宿主映射端口，以你的 `.env` 为准）。  
若会话仍有效，应直接进入已登录桌面；失效则重新扫码。

### 4.5 启动私聊 Agent

```bash
cd /opt/dm-agent
# 确认 docker-compose.yml 中 WECHAT_SELF_WXID 与当前账号一致
docker compose up -d
curl -s http://127.0.0.1:8091/api/health
```

控制台：

| 服务 | 地址（按你的网络改） |
| --- | --- |
| Selkies 真桌面 | `http://HOST:3000/` 或你的映射端口 |
| 群控台 | `http://HOST:8078/` |
| DM Agent | `http://HOST:8091/` |

### 4.6 冒烟检查

1. `8091/api/health` → `ok: true`，`router.running: true`  
2. 对象仍在、`enabled=true`  
3. Selkies 里微信主窗口可见；私聊对象可开独立聊天窗更稳  
4. 手机给该账号发一条测试私聊，应在约十几秒到半分钟内自动回  

## 5. 没有 runtime 备份时（降级恢复）

1. 只 clone 代码，按 `docs/DEPLOY_NAS.md` 从零部署  
2. Selkies 扫码登录  
3. 跑账号目录探测 / 解密 key 流程  
4. 在 8078 配模型  
5. 部署 `dm-agent/`，设置 `WECHAT_SELF_WXID`  
6. 在 8091 重新注册对象与人设  

这能复刻能力，但**不能**复刻聊天水位与历史人设，除非你另有导出。

## 6. 迁机前最小动作清单

服务器改作他用之前，至少做一次：

```bash
cd /opt/linux-wechat-agent && bash scripts/backup-runtime.sh /root/wechat-agent-backup
docker compose -f /opt/linux-wechat-agent/docker-compose.yml stop
docker compose -f /opt/dm-agent/docker-compose.yml stop
# 确认 .tgz 已拷离本机后再清理磁盘
```

## 7. 与「当前这台」相关的路径约定

当前联调约定（可按实际修改，但备份/恢复要一致）：

```text
主项目:   /opt/linux-wechat-agent
DM Agent: /opt/dm-agent
控制器:   /opt/linux-wechat-agent/agent_console -> 容器内 /opt/wechat-controller
解密库:   /opt/linux-wechat-agent/runtime/wechat-decrypt/decrypted
```

`dm-agent/docker-compose.yml` 默认按上述绝对路径挂载；换目录时请同步改 compose。
