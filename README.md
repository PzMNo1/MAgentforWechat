# MAgentforWechat 使用教程

把 **Linux 微信 + 多群机器人 + 生图/生视频/生文件 + 媒体桥 + DSH Superagent** 串起来的一套可运行参考实现。

这个仓库是**使用教程 + 自定义整合代码**。它不包含任何 API Key、微信登录态、聊天数据库或第三方二进制文件；看完本教程，你可以在自己的 Linux 服务器上从零部署一个能在微信群里：

- 被 `@` 时聊天，或**引用机器人自己的消息**时聊天（不 `@` 也可以），并用**引用消息 + @ 你**的方式回复；
- 识别 `生图 ...`、`生视频 ...`、`生文件 ...` 命令并自动执行；
- 读取群里的图片、视频、文件、文章链接和**视频号引用**；
- 在多个微信群里同时工作，每个群有独立上下文和 7 天记忆；
- 把长任务交给本仓库自带的共享工程沙箱（DSH headless worker + Docker）执行，完成后自动把 HTML/文档/代码等交付物发回群里。

> 文中默认安装目录是 `/opt/wechat-agent`，运行用户是 `wxbot`；你可以按自己的习惯修改路径，但需要同步修改 systemd 单元和 `.env` 里的路径。作者线上实际路径是 `/srv/wxbot/...`。

---

## 0. 整体架构

```
微信手机/桌面客户端（你日常用的微信）
        │
        ▼
┌──────────────────────────────────────────────────────────────┐
│  Linux 服务器（Ubuntu 22.04/24.04）                            │
│                                                              │
│  weixin-runtime 容器                                          │
│   • Linux 微信桌面（浏览器里可扫码登录，Selkies）              │
│   • 协议/本地历史 CLI（wx-cli）                               │
│   • MCP 服务：127.0.0.1:3000/mcp                              │
│                │                                             │
│                ▼                                             │
│  weixin-group-bot（本仓库 weixin-group-bot/）                 │
│   • 轮询群消息 → 聊天 / 生图 / 生视频 / 生文件                 │
│   • 通过 MCP 读写微信消息、用 UI 自动化发送                    │
│                │                                             │
│                ├─► AISenyu 图片/视频 API                        │
│                ├─► DeepSeek 聊天 API                           │
│                ├─► engineering-sandbox daemon（本仓库，文件队列）│
│                │        └─► DSH headless worker（Docker 沙箱）  │
│                └─► wechat-media-bridge（root 媒体解密/引用）    │
│                                                              │
│  superagent/（可选）——魔改版 DSH Superagent，接 GitHub/微信    │
└──────────────────────────────────────────────────────────────┘
```

你需要的外部服务/仓库：

| 组件 | 位置 | 用途 |
|---|---|---|
| `weixin-runtime` | <https://github.com/PzMNo1/weixin-runtime> | Linux 微信桌面 + MCP（独立部署，MIT） |
| 本仓库 `MAgentforWechat` | 当前仓库 | 群 bot、媒体桥、部署脚本、Superagent 魔改快照、工程沙箱 worker/daemon |
| AISenyu API | 按你的账号/服务商 | 图片/视频生成 |
| DeepSeek API / OpenAI-compatible API | 按你的账号/服务商 | 聊天、看图、`生文件` 的 agent 推理 |

---

## 1. 部署前准备

### 1.1 服务器

建议：

- Ubuntu 22.04 或 24.04（其他现代 Linux 也可，命令需自己换算）；
- 2 核 4GB 内存起步；要跑 `生文件` 的 DSH 沙箱建议 4 核 8GB+；
- 至少 30GB 磁盘（Linux 微信、日志、生成图片/视频、工程沙箱任务目录会占用空间）；
- 能访问 GitHub、Docker Hub/GHCR、PyPI/npm、DeepSeek API、AISenyu API；
- 有公网访问需求时，建议通过 SSH 隧道或 HTTPS 反向代理访问，不要把明文 MCP/微信界面直接裸奔在公网。

### 1.2 需要的账号 / API Key

| 用途 | 需要的配置 | 从哪里拿 |
|---|---|---|
| 聊天 / 看图 / `生文件` 推理 | `OPENAI_API_KEY`（DeepSeek 或其他 OpenAI-compatible Key） | DeepSeek 开放平台等 |
| 生图 / 生视频 | `IMAGE_API_KEY`、`VIDEO_API_KEY`（通常可共用一个 AISenyu Key） | AISenyu 账号后台 |
| 微信机器人 | 一个 Linux 微信登录账号（建议用小号，遵守微信平台规则） | 手机微信扫码 |
| Superagent（可选） | GitHub Token / 飞书应用等 | 见 `superagent/SETUP.md` |

**不要把真实 Key 写进 Git。** 本教程所有配置都放在服务器本地的 `*.env` 文件中，权限设为 `600`。

---

## 2. 安装系统基础环境

以下命令以 Ubuntu 为例。确认你有 `sudo` 权限。

### 2.1 基础工具

```bash
sudo apt-get update
sudo apt-get install -y \
  git curl ca-certificates jq ripgrep \
  python3 python3-pip python3-venv python3-cryptography python3-pil \
  ffmpeg \
  openjdk-17-jdk maven redis-server
```

说明：
- `python3-cryptography` 给媒体桥解密微信图片/视频用；
- `python3-pil` 给图片裁剪辅助用；
- `ffmpeg` 给视频帧和视频号封面处理用；
- Java 17 / Maven / Redis 不是群机器人的必需依赖。

### 2.2 安装 Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
sudo docker run --rm hello-world
```

把工程沙箱 daemon 的运行用户加入 Docker 组（下面以 `ubuntu` 为例；注意 docker 组等同 root 权限，群 bot 本身不需要 Docker 权限）：

```bash
sudo groupadd -f docker
sudo usermod -aG docker ubuntu 2>/dev/null || true
```

### 2.3 安装 Node.js 24 和 pnpm（`生文件` / Superagent 需要）

```bash
curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash -
sudo apt-get install -y nodejs
sudo corepack enable
sudo corepack prepare pnpm@latest --activate
node -v && pnpm -v
```

### 2.4 创建运行用户和目录

`wxbot` 用来运行群机器人（`ubuntu` 运行工程沙箱 daemon；媒体桥和 root-exec 需要 root，单独以 systemd 运行）：

```bash
sudo useradd -r -m -d /home/wxbot -s /bin/bash wxbot
sudo mkdir -p /opt/wechat-agent
sudo chown wxbot:wxbot /opt/wechat-agent
```

后续所有 `sudo -u wxbot` 命令都假设源码和运行目录在 `/opt/wechat-agent`。

---

## 3. 安装 Linux 微信（weixin-runtime）

`weixin-runtime` 是独立公开仓库，提供浏览器里的 Linux 微信桌面、`wx` 历史 CLI 和 MCP 服务。使用它的官方镜像即可：

### 3.1 启动容器

```bash
# 给机器人使用，先创建挂载目录
sudo -u wxbot mkdir -p /opt/wechat-agent/weixin-runtime/config \
  /opt/wechat-agent/weixin-runtime/files/bot

WXUID=$(id -u wxbot)
WXGID=$(id -g wxbot)
sudo docker run -d --name weixin-runtime --restart unless-stopped \
  -p 127.0.0.1:3000:3000 \
  -p 127.0.0.1:3001:3001 \
  -e PUID="$WXUID" -e PGID="$WXGID" \
  -e TZ=Asia/Shanghai \
  -v /opt/wechat-agent/weixin-runtime/config:/config \
  -v /opt/wechat-agent/weixin-runtime/files:/config/files \
  --shm-size=1g \
  ghcr.io/ninehills/weixin-runtime:latest
```

> 也可以用 `git clone https://github.com/PzMNo1/weixin-runtime.git` 后在其目录里 `docker compose up -d`（它默认用 `$HOME/.config/weixin-runtime`，需要使用 `WEIXIN_RUNTIME_DIR=/opt/wechat-agent/weixin-runtime/config`、`WEIXIN_FILES_DIR=/opt/wechat-agent/weixin-runtime/files` 覆盖挂载目录）。`docker run` 方式更直接。

如果要从公网浏览器直接访问 Selkies 桌面，必须用 HTTPS(3001) 或 HTTPS 反向代理；上面只绑定 `127.0.0.1` 是为了配合 SSH 隧道：

```bash
# 在你自己的电脑上执行（把 user@server 换成你的服务器）
ssh -L 3000:127.0.0.1:3000 -L 3001:127.0.0.1:3001 user@server
```

### 3.2 查看登录密码并扫码登录

```bash
# 首次启动会自动生成强随机 token（0600）
sudo cat /opt/wechat-agent/weixin-runtime/config/token
```

浏览器打开 `http://localhost:3000`（远程直连用 `https://服务器IP:3001`，自签证书需点继续）：

- 用户名：随便填（可留空）；
- 密码：上一步 `config/token` 的内容；
- 在看到的 Linux 微信桌面里，用手机微信扫码登录。

登录后，给群机器人起一个昵称（例如“群助手（AI版）”），把它拉进要监听的微信群。**建议先用小号测试**，避免影响主账号。

### 3.3 准备 MCP token 和文件目录

机器人默认读取 `/opt/wechat-agent/weixin-runtime/api-token`；微信运行时的 token 在 `config/token`，创建符号链接即可：

```bash
sudo -u wxbot ln -sf /opt/wechat-agent/weixin-runtime/config/token \
  /opt/wechat-agent/weixin-runtime/api-token
sudo chmod 600 /opt/wechat-agent/weixin-runtime/config/token
```

在容器里初始化/检查微信 CLI（如果后面 `wx_history` 报密钥错误，执行一次 `wx init`）：

```bash
sudo docker exec -it weixin-runtime wx init
sudo docker exec -it weixin-runtime wx doctor
sudo docker exec -it weixin-runtime wx sessions
```

记下你打算监听的群的 **username**（形如 `12345678901@chatroom`）和机器人账号的 **wxid**（也可以看 `ls /opt/wechat-agent/weixin-runtime/config/xwechat_files/`，目录名 `wxid_xxx_xxxx` 前半部分）。

---

## 4. 下载本项目

```bash
sudo -u wxbot git clone https://github.com/PzMNo1/MAgentforWechat.git /opt/wechat-agent
```

> 如果 `/opt/wechat-agent` 已存在（比如你已经创建了 `weixin-runtime/`），git clone 要求目标目录为空。可以先 clone 到临时目录再复制，或调整顺序先 clone 本仓库。下面假设最终目录结构为：

```
/opt/wechat-agent/
├── README.md
├── LICENSE
├── weixin-group-bot/          # 群机器人
├── wechat-media-bridge/       # root 媒体桥
├── engineering-sandbox/       # 共享工程沙箱 daemon + worker + headless profile
├── deploy/                    # systemd/root-exec
├── superagent/                # 可选：DSH Superagent 微信魔改版
├── weixin-runtime/            # 第 3 步创建的微信运行时挂载目录
```

---

## 5. 配置 API 和机器人

所有配置文件都在 `/opt/wechat-agent/weixin-group-bot/`，权限 `600`，属主 `wxbot`。不要提交到 Git。

### 5.1 `aisenyu.env` — 生图 / 生视频 API

```bash
sudo -u wxbot tee /opt/wechat-agent/weixin-group-bot/aisenyu.env >/dev/null <<'EOF'
IMAGE_API_KEY=你的图片APIKey
IMAGE_BASE_URL=https://api.aisenyu.com/v1
IMAGE_MODEL=gpt-image-2.6-sunburst
IMAGE_SIZE=
IMAGE_QUALITY=max
IMAGE_RESOLUTION=4k
IMAGE_OUTPUT_FORMAT=png
IMAGE_MODERATION=low
IMAGE_EDIT_COMPLEXITY=high
IMAGE_PROMPT_ENHANCE=1
# 改图提示词模板，必须包含 {prompt}；留空可关闭
# IMAGE_EDIT_PROMPT_TEMPLATE=基于参考图进行修改：{prompt}。只改动上述要求修改的内容，参考图中未要求修改的主体、构图、位置和文字保持不变。
IMAGE_TIMEOUT_SECONDS=300

VIDEO_API_KEY=你的视频APIKey
VIDEO_BASE_URL=https://api.aisenyu.com/v1
VIDEO_MODEL=muse-video-2
VIDEO_ASPECT_RATIO=16:9
VIDEO_TIMEOUT_SECONDS=600
EOF
sudo chmod 600 /opt/wechat-agent/weixin-group-bot/aisenyu.env
```

| 变量 | 说明 |
|---|---|
| `IMAGE_API_KEY` / `VIDEO_API_KEY` | AISenyu 的 Key；可相同 |
| `IMAGE_BASE_URL` / `VIDEO_BASE_URL` | 服务地址，兼容 OpenAI `/images/*` 格式即可 |
| `IMAGE_MODEL` / `VIDEO_MODEL` | 使用的模型；保持默认即可 |
| `IMAGE_SIZE` | 留空让 bot 自动选画幅/尺寸；也可填固定尺寸如 `1024x1024` |
| `IMAGE_QUALITY` | 图片质量档，默认 `max`（可选 `auto` / `low` / `medium` / `high` / `xhigh` / `max`） |
| `IMAGE_RESOLUTION` | 默认尺寸档：`4k`（默认）或 `2k`；默认即 4K 预设；需要更快的 2K 档可同时设 `IMAGE_QUALITY=high` |
| `IMAGE_OUTPUT_FORMAT` | 输出格式：`png`（留空默认）/ `jpeg` / `webp` / `gif` / `svg`；`jpeg` 体积更小 |
| `IMAGE_MODERATION` | 上游内容审核档：`low`（默认，最宽松）/ `auto`；只是传给图片服务的参数，不是本地拦截 |
| `IMAGE_EDIT_COMPLEXITY` | 改图默认复杂度：`low` / `medium` / `high`，默认 `high`（代码默认值）；可按需改低 |
| `IMAGE_EDIT_PROMPT_TEMPLATE` | 改图提示词模板（可选），必须包含 `{prompt}`；留空即关闭，默认关闭（改图提示词原样发送） |
| `IMAGE_PROMPT_ENHANCE` | 文生图是否先用 LLM 自由扩写提示词（无 system prompt/规则），默认 `0`（关闭，原样发送）；当前示例设为 `1` 开启（使用固定版式系统提示词，参考图改图不做扩写） |
| `IMAGE_TIMEOUT_SECONDS` / `VIDEO_TIMEOUT_SECONDS` | 请求超时 |

> `prepare_image_request()` 只根据显式比例/尺寸或参考图比例和分辨率档位选择接口的 `size`（不按内容关键词猜画幅）；文生图默认原样发送不扩写（设 `IMAGE_PROMPT_ENHANCE=1` 才会在 `generate_image()` 里先调 LLM 扩写），改图默认原样发送（只有设置 `IMAGE_EDIT_PROMPT_TEMPLATE` 时才套模板）。`size` 为固定像素时不会发送 `resolution` 字段。

### 5.2 `paomian.env` — 聊天 / DeepSeek

```bash
sudo -u wxbot tee /opt/wechat-agent/weixin-group-bot/paomian.env >/dev/null <<'EOF'
OPENAI_API_KEY=你的DeepSeek或OpenAI兼容Key
OPENAI_BASE_URL=https://api.deepseek.com/v1
OPENAI_MODEL=deepseek-flash
EOF
sudo chmod 600 /opt/wechat-agent/weixin-group-bot/paomian.env
```

- `OPENAI_API_KEY` 用来聊天、看图、`生文件` 时理解需求；支持任意 OpenAI-compatible `/v1` 地址。
- `生文件` 的 DeepSeek 连接配置单独放在第 6 步的 `engineering-sandbox/engineering.env`（同样用这一段 Key 即可），不需要额外的账号登录。

### 5.3 `bot.env` — 监听哪些群、机器人身份

新建 `/opt/wechat-agent/weixin-group-bot/bot.env`：

```bash
sudo -u wxbot tee /opt/wechat-agent/weixin-group-bot/bot.env >/dev/null <<'EOF'
# 主群（必填）
WEIXIN_BOT_CHAT_USERNAME=12345678901@chatroom
WEIXIN_BOT_CHAT_NAME=我的主群

# 其他群（可选，JSON 数组；注意单行）
WEIXIN_BOT_GROUPS=[{"name":"第二个群","username":"98765432109@chatroom"}]

# 机器人自己（用于识别 @ 和自身消息；必填）
WEIXIN_BOT_SELF_WXID=wxid_你的机器人wxid
WEIXIN_BOT_SELF_NAME=你的机器人显示名
WEIXIN_BOT_SELF_GROUP_NICK=群助手（AI版）

# 如果 @ 识别不生效，可额外列出别名（英文逗号分隔）
WEIXIN_BOT_MENTION_NAMES=群助手（AI版）,机器人昵称

# MCP 和文件目录
WEIXIN_BOT_TOKEN_FILE=/opt/wechat-agent/weixin-runtime/api-token
WEIXIN_BOT_MCP_BASE=http://127.0.0.1:3000
WEIXIN_BOT_FILES_DIR=/opt/wechat-agent/weixin-runtime/files/bot
WEIXIN_BOT_ENG_SANDBOX_DIR=/opt/wechat-agent/engineering-sandbox

# 图生图只使用原图：微信只缓存缩略图时最多等待原图下载的秒数
WEIXIN_FULL_IMAGE_WAIT_SECONDS=30
WEIXIN_BOT_WORKERS=6
WEIXIN_BOT_POLL_SECONDS=2
EOF
sudo chmod 600 /opt/wechat-agent/weixin-group-bot/bot.env
```

> 群 username 获取：`sudo docker exec -it weixin-runtime wx sessions`；机器人 wxid 获取：`ls /opt/wechat-agent/weixin-runtime/config/xwechat_files/`。  
> 如果群名和实际群昵称不一致，以群里显示的昵称为准；`WEIXIN_BOT_SELF_GROUP_NICK` 填机器人在群里的群昵称。

### 5.4 媒体桥环境（可选）

媒体桥默认路径就是 `/opt/wechat-agent/weixin-runtime/config` 和 `/opt/wechat-agent/weixin-group-bot/`，一般不需要额外配置。如果有自定义路径，创建 `/opt/wechat-agent/wechat-media-bridge/bridge.env`：

```bash
WECHAT_RUNTIME_CONFIG=/opt/wechat-agent/weixin-runtime/config
WEIXIN_BOT_DIR=/opt/wechat-agent/weixin-group-bot
WEIXIN_BOT_USER=wxbot
WECHAT_FFMPEG_BIN=/usr/bin/ffmpeg
```

---

## 6. 安装共享工程沙箱（`生文件`）

`生文件` 使用本仓库自带的 `engineering-sandbox/`：一个独立的本地 daemon 把任务放进每任务独立目录，再用 `agentworker/sandbox-run.sh` 调 Docker 启动隔离沙箱，在沙箱里运行共享的 DSH headless worker（默认 `deepseek-flash`，推理档 `max`）并回收交付物。

**不需要额外安装其他工程服务，也不需要额外账号登录。** 沙箱 worker 使用的是共享的 DSH headless 引擎；本仓库里的 `engineering-sandbox/` 是自包含实现，不依赖外部站点服务。

> 只使用聊天 / 生图 / 生视频时，可以跳过本节。

### 6.1 确认 Docker 用户

第 2.2 步已把 `ubuntu` 加入 docker 组。工程沙箱 daemon 以该用户运行；群机器人本身不加 docker 组，只通过文件队列提交任务。

### 6.2 构建沙箱镜像

```bash
cd /opt/wechat-agent/engineering-sandbox/agentworker
sudo docker build -f Dockerfile.sandbox -t engineering-sandbox:24.04 .
```

### 6.3 安装 DSH runtime、headless profile 与交付物工具链

先安装 Node.js 24 和全局 DSH（见第 2.3 步），再安装工程沙箱运行环境：

```bash
cd /opt/wechat-agent/engineering-sandbox/agentworker
# 注意：这个目录下必须存在 lib/node_modules/@deepseek-ai/dsh/lib/bin.js
sudo -u ubuntu env \
  DSH_RUNTIME_SOURCE=/usr/local \
  DSH_PROFILE_SOURCE=/opt/wechat-agent/engineering-sandbox/agentworker/headless-profile \
  sh install-engineering-runtime.sh
```

> 如果 `npm root -g` 不是 `/usr/local`（例如用了 nvm），把 `DSH_RUNTIME_SOURCE` 换成 `npm root -g` 的上一级目录。`headless-profile/` 是本仓库提供的 DSH headless profile。

### 6.4 配置沙箱环境与 systemd

创建 `/opt/wechat-agent/engineering-sandbox/engineering.env`（权限 600，属主 `ubuntu`）：

```bash
sudo -u ubuntu tee /opt/wechat-agent/engineering-sandbox/engineering.env >/dev/null <<'EOF'
ENGINEERING_SANDBOX_ROOT=/opt/wechat-agent/engineering-sandbox
ENGINEERING_SANDBOX_IMAGE=engineering-sandbox:24.04
ENGINEERING_MODEL=deepseek-flash
DEEPSEEK_API_KEY=你的DeepSeek API Key
ENGINEERING_SANDBOX_CONCURRENCY=1
PATH=/opt/wechat-agent/engineering-sandbox/agentworker/runtime/venv/bin:/usr/local/bin:/usr/bin:/bin
EOF
sudo chmod 600 /opt/wechat-agent/engineering-sandbox/engineering.env
sudo chown ubuntu:ubuntu /opt/wechat-agent/engineering-sandbox/engineering.env
# daemon 需要对根目录（heartbeat）、queue 和 jobs 可写；bot 用户需要对 queue 可写
sudo chown -R ubuntu:ubuntu /opt/wechat-agent/engineering-sandbox
sudo chmod 777 /opt/wechat-agent/engineering-sandbox/queue
sudo chmod -R a+rX /opt/wechat-agent/engineering-sandbox/agentworker
```

安装并启动 daemon（默认以 `ubuntu` 运行；如果你的 Docker 用户不同，修改 unit 里的 `User/Group/SupplementaryGroups` 和 `WorkingDirectory`）：

```bash
sudo cp /opt/wechat-agent/engineering-sandbox/daemon/engineering-sandbox.service \
  /etc/systemd/system/engineering-sandbox.service
sudo systemctl daemon-reload
sudo systemctl enable --now engineering-sandbox.service
sudo systemctl status engineering-sandbox --no-pager
```

说明：
- 不要设置 `DEEPSEEK_BASE_URL=https://api.deepseek.com/v1`：DSH 的 `deepseek-official` provider 默认走官方 Anthropic 兼容端点，覆盖成 `/v1` 会导致 404。留空使用内置地址即可。
- bot 只通过 `/opt/wechat-agent/engineering-sandbox/queue/` 写请求，daemon 负责启动沙箱、维护 `jobs/<id>/state.json` 和 `deliverables/`；不需要开放 HTTP 端口。
- 如果修改了 `bot.env` 里的 `WEIXIN_BOT_ENG_SANDBOX_DIR`，确保指向同一个根目录，且 bot 用户可读写 `queue/`。
- 首次使用或重启后在 `journalctl -u engineering-sandbox -f` 里应看到 heartbeat 和任务日志；`daemon.heartbeat` 文件存在表示 daemon 活着。

---

## 7. 安装媒体桥、root-exec 并启动群机器人

### 7.1 root 媒体桥（解密图片/视频/引用/视频号）

```bash
sudo cp /opt/wechat-agent/deploy/systemd/wx-media-bridge.service \
  /etc/systemd/system/wx-media-bridge.service
sudo systemctl daemon-reload
sudo systemctl enable --now wx-media-bridge.service
sudo systemctl status wx-media-bridge --no-pager
```

媒体桥以 root 运行，只从本机读取微信配置目录；不需要开放网络端口。日志在 `/opt/wechat-agent/weixin-group-bot/wxmedia_bridge.log`。

### 7.2 root-exec 队列（可选，自动化运维用）

```bash
sudo bash /opt/wechat-agent/deploy/root-exec/install.sh
```

它会把 `queue/*.sh` 每 30 秒以 root 执行。**这是高权限入口**：示例里队列目录由 `wxbot` 拥有，只有受信任的 bot/运维流程可以写入。

### 7.3 群机器人系统服务

```bash
sudo cp /opt/wechat-agent/deploy/systemd/weixin-group-bot.service \
  /etc/systemd/system/weixin-group-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now weixin-group-bot.service
sudo systemctl status weixin-group-bot --no-pager
```

查看日志：

```bash
sudo journalctl -u weixin-group-bot -f
# 或文件日志
tail -f /opt/wechat-agent/weixin-group-bot/bot.log
```

首次启动后，给机器人几秒钟初始化群记忆；然后把机器人拉进群或 @ 它测试。

---

## 8. 开始使用

### 8.1 @ / 引用聊天

在微信群里 @机器人 并说话：

> @群助手（AI版） 解释一下这条新闻讲了什么

也可以直接**引用机器人之前的消息**回复，不需要再 @：

> （引用机器人的回答）那你刚才说的第二点是什么意思？

机器人只处理被 @ 的消息，以及引用了机器人自己消息的引用消息，**回复时会引用你的原消息并 @ 你**。普通群聊既没有 @ 也没有引用机器人时不会回复，也不会刷屏。群记忆默认保留 7 天，每个群独立；机器人不会把 `生文件` 的历史上下文混进新的工程任务。

### 8.2 生图

直接发（不要 @ 机器人）：

> `生图 一只在海边骑自行车的鹈鹕，胶片感`
>
> 默认即 4K 预设 + `quality=max`；提示词原样发送，不扩写、不按内容关键词猜画幅（可用提示词里明确的比例/尺寸如 `16:9`、`1024x1024` 控制画幅）

带参考图/引用图片：

> 先在群里发一张图（或引用一张图），然后发送：`生图 把它变成水彩画风格`

注意：
- 生图命令和 `生视频`/`生文件` 一样，**不用 @**；如果 @ 机器人并写 `生图...`，它只会提示你“直接发送以「生图」开头的消息”；
- 文生图（无参考图）默认原样发送不扩写；设为 `IMAGE_PROMPT_ENHANCE=1` 时，会先用 LLM 按配置的生图系统提示词（`IMAGE_PROMPT_ENHANCE_SYSTEM`，其中【用户输入主要信息】会替换为原提示词）扩写，输出直接作为生图提示词，失败自动回退原提示词；
- 参考图改图同样不做 LLM 扩写、默认不加提示词模板（`IMAGE_EDIT_PROMPT_TEMPLATE` 默认留空；如需要可自行配置），提示词原样发送，建议在提示里写清“只改什么、保留什么”；图生图失败直接报错，不会把参考图描述拼成一条新 prompt 去绕过；
- 画幅只通过接口的 `size` 参数控制（不改 prompt）；默认给 4K 预设（9:16=2160×3840、3:4=2480×3312、1:1=2880×2880、4:3=3312×2480、16:9=3840×2160）并使用 `quality=max`，不会使用 `size=auto`；只在提示词里显式写了比例/尺寸、或有参考图比例时按它选，否则默认 3:4 竖版，不按内容词猜；需要更快的 2K 档可把 `IMAGE_RESOLUTION=2k`、`IMAGE_QUALITY=high`；
- 改图走 `/images/edits` 并带 `complexity`：默认 `high`（可用 `IMAGE_EDIT_COMPLEXITY` 调整）；
- 引用/附带图片时只使用原图；如果微信本地暂时只有缩略图，bot 会先打开会话触发微信下载原图并等待（默认最多 30 秒，`WEIXIN_FULL_IMAGE_WAIT_SECONDS`）；拿不到原图会报错，不会用缩略图凑合；
- 生成结果会发回发起命令的群。

### 8.2.1 生图/生视频内容安全审核

生图/生视频命令提交前，bot 会先调用 DeepSeek 官方安全审核接口（`safety_check=high`）对提示词做审核：

- 涉及色情、暴力血腥、违法犯罪、政治敏感、仇恨歧视、真实人物隐私等敏感内容的请求会被拦截，并回复“这次生图/生视频请求没有通过内容安全审核，换个描述再试。”；
- 审核服务不可用或返回异常时默认**拒绝生成**（fail-closed），不会绕过审核；
- 生成服务自身的策略拦截仍会另外生效；群聊 @聊天 也有独立的原有安全分类。

### 8.3 生视频

> `生视频 一只猫在弹钢琴，电影感，镜头缓慢推进`

也可以引用图片作为参考图，或引用视频作为参考视频。视频参考直接读本地原始 `.mp4` 文件，或者从原视频提取第一帧，**不会用缩略图**；提交视频时也只把用户原文作为 prompt，不会把参考图描述拼进 prompt；引用图片/视频本身仍作为 `images`/`videos` 参考数据完整传给视频接口，参考提交失败时会带着同一份参考重试，不会静默降级成无参考视频。如果本地还没有下载到原视频，可能取不到参考视频/参考画面，建议稍等几秒再发一次命令。

### 8.4 生文件（工程模式）

> `生文件 参考这张图片，做一个 three.js 的 3D 动画页面，完成后把 html 发出来`

支持的引用类型：图片、文件、链接、视频号；任务提交到本机 `engineering-sandbox` daemon，由共享的 DSH headless worker 在 Docker 沙箱里完成。完成后 bot 会自动把生成的 HTML/文档/压缩包等发回群里。每次任务使用独立工作目录、`freshRequest=true`，不继承群聊历史和旧文件。

如果服务器没有启动 `engineering-sandbox` 或未构建沙箱镜像，`生文件` 会失败；请先完成第 6 步。运行进度可看 `journalctl -u engineering-sandbox -f` 和机器人日志。

### 8.4.1 看视频 / 视频号

- 引用/附带**普通视频文件**并 @机器人提问时：bot 会读取本地原始 `.mp4`，均匀抽取多帧画面（默认 6-8 帧）并用 DeepSeek ASR 转写语音，再把多帧和转写文本一起交给聊天模型，不再只看第一帧。
- 引用**视频号卡片**时：本地只有封面和描述；bot 会尝试打开微信视频号播放器抓取多帧画面（best-effort），并把视频号昵称、描述、多帧画面一起交给模型；如果播放器打开失败，则退回封面+描述，不会假装看过完整视频。
- “引用视频文件去生成视频”时仍按需求把完整参考视频和画面帧传给视频接口；上述多帧/转写只用于聊天理解。

### 8.5 引用链接 / 视频号

- 引用公众号文章：bot 会读取文章标题/正文（已处理微信 XML 的 `&amp;` 转义）；
- 引用视频号卡片：bot 会解析视频号昵称、描述、时长和**封面图**交给视觉模型理解；Linux 微信的完整视频帧目前不能直接解码（视频 CDN 是加密/混淆的），所以复杂依赖完整视频画面的问题可能仍受限；
- 引用文件：bot 会解密/读取文件并交给工程任务或聊天。

### 8.5.1 屏蔽指定用户（黑名单）

有些群友可能反复试探敏感内容或骚扰机器人，可以将其加入黑名单：

```bash
# 服务器上直接编辑；每行一个标识（wxid / 群昵称 / 显示名，# 开头为注释）
sudo -u wxbot tee /opt/wechat-agent/weixin-group-bot/blocked_users.txt >/dev/null <<'EOF'
wxid_example_user
某人的群昵称
EOF
sudo chmod 600 /opt/wechat-agent/weixin-group-bot/blocked_users.txt
```

也可以设置环境变量 `WEIXIN_BOT_BLOCKED_USERS`（英文逗号分隔多个标识），或用 `WEIXIN_BOT_BLOCKED_USERS_FILE` 指定其他文件路径。黑名单文件会在运行时自动重新读取，无需重启。

被拉黑的用户：
- @机器人或引用机器人消息都不会回复；
- `生图` / `生视频` / `生文件` 不会建任务、不会生成或发送结果；
- 消息不进入群记忆，也不作为后续引用的参考；
- 已排队但还没执行的任务会在 worker 里被静默丢弃。

建议优先使用稳定的 `wxid`（可通过 `wx contacts` 或日志中的 `sender_username` 获取），群昵称只作为辅助匹配。

### 8.6 Superagent（可选）

`superagent/` 是 DSH Superagent 的微信魔改版，用于工单式/长期任务、GitHub/飞书/微信来源等场景；不影响上面的群 bot 基本使用。需要时：

```bash
cd /opt/wechat-agent/superagent
pnpm install
pnpm check
```

按其 `superagent/SETUP.md` 配置账号、仓库、模型和微信通道。它的 `LICENSE` 是 MIT（DeepSeek Harness Team）。

---

## 9. 部署完成检查清单

```bash
# 1. 微信容器、MCP、token
sudo docker ps | grep weixin-runtime
curl -fsS http://127.0.0.1:3000/skill | head
test -s /opt/wechat-agent/weixin-runtime/api-token && echo "token ok"

# 2. 群机器人服务
systemctl is-active weixin-group-bot wx-media-bridge

# 3. 日志没有持续报错
tail -30 /opt/wechat-agent/weixin-group-bot/bot.log
sudo journalctl -u weixin-group-bot -n 30 --no-pager

# 4. 工程沙箱（如果使用生文件）
systemctl is-active engineering-sandbox
test -f /opt/wechat-agent/engineering-sandbox/daemon.heartbeat && echo "sandbox daemon ok"
```

然后在群里依次测试：@聊天 → `生图 一只猫` → `生视频 一只猫走路` → `生文件 做一个 hello world 页面`。

---

## 10. 常见问题

**Q：群里 @ 机器人没反应？**
- 确认 `bot.env` 里的 `WEIXIN_BOT_CHAT_USERNAME` 是该群 username，`WEIXIN_BOT_SELF_WXID` / `WEIXIN_BOT_SELF_GROUP_NICK` 正确；
- 确认机器人在群里且没有被禁言；
- 查看 `bot.log` 是否识别到 trigger；必要时在 `WEIXIN_BOT_MENTION_NAMES` 加别名。

**Q：`wx_history` 报“解密缓存 sqlite_master 探测失败（密钥可能错误）”？**
- 微信运行时刚启动/密钥缓存暂未就绪时可能短暂出现；等几秒会恢复；
- 持续报错时在容器里执行 `docker exec -it weixin-runtime wx init`，确认微信已登录。

**Q：生图提示“参考图原图尚未下载完成”？**
- 微信先缓存缩略图、后台再下载原图；bot 会打开会话触发下载并最多等 30 秒。可以稍等几秒再发一次命令，或调大 `WEIXIN_FULL_IMAGE_WAIT_SECONDS`。
- 原图实在没下载时不会使用缩略图，避免出现文字糊/线条差。

**Q：生图结果文字很糊/内容不对？**
- 先确认是不是引用了刚收到的微信图片；如果微信只下载了缩略图，等原图下载后再试；
- 文生图默认原样发送不扩写；可设 `IMAGE_PROMPT_ENHANCE=1` 让 LLM 先扩写简短提示词，或把需求写得更具体。改图默认也不加模板，仍不理想时可在提示里明确“只改 X、保留 Y”，或配置 `IMAGE_EDIT_PROMPT_TEMPLATE`。

**Q：`生文件` 一直失败/`engineering sandbox image missing`？**
- 检查 `sudo systemctl status engineering-sandbox` 是否运行、`daemon.heartbeat` 是否存在；
- 检查 `sudo journalctl -u engineering-sandbox -n 50 --no-pager` 和 `/opt/wechat-agent/engineering-sandbox/jobs/<id>/worker.log`；
- 检查 `engineering-sandbox:24.04` 镜像是否构建：`sudo docker images | grep engineering-sandbox`；
- 检查 daemon 运行用户是否有 Docker 权限（第 6.1 步）；
- 检查 DSH runtime 路径/ headless profile 是否安装成功（`agentworker/runtime/dsh/lib/node_modules/@deepseek-ai/dsh/lib/bin.js` 存在）。

**Q：浏览器访问 Linux 微信不安全/打不开？**
- 不要让 `3000` 明文端口暴露公网；使用 SSH 隧道 `ssh -L 3000:127.0.0.1:3000 -L 3001:127.0.0.1:3001 user@server`，或配置 HTTPS 反向代理；
- 远程直连浏览器桌面需要 `https://服务器:3001`（自签证书）。

**Q：API Key 放在哪里？会不会上传？**
- 只放服务器本地的 `aisenyu.env`、`paomian.env`、`bot.env` 和 `engineering-sandbox/engineering.env`，权限 600；
- 本仓库 `.gitignore` 排除了这些文件和登录态/日志/数据库，请不要 `git add -f`。

**Q：如何查看/修改机器人监听群？**
- 修改 `bot.env` 的 `WEIXIN_BOT_CHAT_USERNAME/NAME` 和 `WEIXIN_BOT_GROUPS`，然后 `sudo systemctl restart weixin-group-bot`。

---

## 11. 更新、日志与停止

```bash
# 更新代码（不要覆盖你的本地 env 和数据）
cd /opt/wechat-agent
sudo -u wxbot git pull --ff-only
sudo systemctl restart weixin-group-bot wx-media-bridge
```

```bash
# 停止
sudo systemctl stop weixin-group-bot wx-media-bridge
sudo docker stop weixin-runtime
# 重新启动
sudo systemctl start weixin-group-bot wx-media-bridge
sudo docker start weixin-runtime
```

日志位置：
- 群 bot：`/opt/wechat-agent/weixin-group-bot/bot.log`、`journalctl -u weixin-group-bot`
- 媒体桥：`/opt/wechat-agent/weixin-group-bot/wxmedia_bridge.log`
- 工程沙箱：`journalctl -u engineering-sandbox`、`/opt/wechat-agent/engineering-sandbox/jobs/<id>/worker.log`
- 微信运行时：`docker logs -f weixin-runtime`

备份建议：只备份你的 `*.env`、`aisenyu.env`、`paomian.env`、`engineering-sandbox/engineering.env`、`state.json`、`memory*.sqlite3` 和微信运行时 `config/`（注意都含敏感数据，妥善保管）。

---

## 12. 安全提醒

- 本项目只应部署在你信任的单机环境；媒体桥和 root-exec 需要 root。
- 微信账号登录和消息内容属于隐私数据，不要提交到公开仓库、不要发给不可信第三方。
- API Key 泄露后立即到对应平台吊销/重置。
- 使用 Linux 微信自动化操作有账号风控风险；请遵守微信平台规则，建议用小号测试，避免影响主账号。
- 工程沙箱会在 Docker 容器里执行代码；daemon 运行用户需要 Docker 权限，不要把 MCP/工程沙箱端口暴露公网。

---

## 13. 许可与相关仓库

- 本仓库新增代码：MIT License，见 `LICENSE`；
- `superagent/`：MIT，版权归 DeepSeek Harness Team，见 `superagent/LICENSE`；
- `weixin-runtime`：MIT，<https://github.com/PzMNo1/weixin-runtime>；
- 详见 `NOTICE.md`、`docs/ARCHITECTURE.md`、`docs/SECURITY.md`。

祝玩得开心；有问题可以在仓库提 Issue。
