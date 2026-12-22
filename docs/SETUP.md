# 部署说明

本仓库以 `/opt/wechat-agent` 为默认安装目录；所有路径都可通过环境变量或 systemd 单元修改。作者线上的实际路径是 `/srv/wxbot/...`，仓库内代码中的默认值已尽量改成 `/opt/wechat-agent/...`。

## 依赖

- Python 3.10+；`wechat-media-bridge` 额外依赖 `cryptography`；`image_crop.py` 可选依赖 `Pillow`。
- `ffmpeg`（可执行文件在 PATH，或用 `WECHAT_FFMPEG_BIN` 指定；也可以把 `imageio_ffmpeg` 的二进制放到 `weixin-group-bot/vendor/imageio_ffmpeg/binaries/`）。
- Node.js 22+（Ciphertool agentworker / Superagent）。
- Docker（Ciphertool 工程沙箱；`eng-job-*` 容器）。
- `PzMNo1/weixin-runtime` 的 Docker 镜像/容器（提供 Linux 微信 UI 与本地 MCP）。
- 微信 Linux 客户端与账号（自行安装并按腾讯许可使用）。

## 1. 微信运行时

部署 `PzMNo1/weixin-runtime`，启动容器并完成扫码登录；确认：

- 本地 MCP 端点默认 `http://127.0.0.1:3000`；
- 容器配置目录映射到宿主机（默认 `/opt/wechat-agent/weixin-runtime/config`）；
- API token 文件（默认 `/opt/wechat-agent/weixin-runtime/api-token`）只给 bot 用户读。

## 2. 配置环境变量

在 `weixin-group-bot/` 创建：

- `aisenyu.env`：`IMAGE_*`、`VIDEO_*` 变量（见 `.env.example`）；
- `paomian.env`：`OPENAI_*`、`DEV_LOGIN_*`、`CIPHERTOOL_API_BASE`、`AGENT_ENGINEERING_ALLOWED_ACCOUNTS` 等。

权限设为 `chmod 600`，属主为运行 bot 的用户。群配置 `WEIXIN_BOT_CHAT_USERNAME` / `WEIXIN_BOT_CHAT_NAME` / `WEIXIN_BOT_GROUPS` 根据实际群填写；机器人自己在该群的昵称/账号用于识别 @ 与自身消息：

```sh
WEIXIN_BOT_CHAT_USERNAME='12345678901@chatroom'
WEIXIN_BOT_CHAT_NAME='我的群'
WEIXIN_BOT_GROUPS='[{"name":"第二个群","username":"98765432109@chatroom"}]'
WEIXIN_BOT_SELF_WXID='wxid_your_bot'
WEIXIN_BOT_SELF_GROUP_NICK='群助手（AI版）'
WEIXIN_BOT_SELF_NAME='你的机器人显示名'
```

记忆库默认在 `weixin-group-bot/memory*.sqlite3`，会自动创建；不需要可清空。

## 3. 工程任务（Ciphertool + 沙箱）

1. 部署 `PzMCiphertool`（默认后端 `127.0.0.1:8080`）。
2. 将 `ciphertool/agentworker/` 中的 `run-engineering-job.js`、`run-job.js`、`sandbox-run.sh`、`Dockerfile.sandbox`、`install-engineering-runtime.sh` 放入 Ciphertool 的 `backendcipher/agentworker/`。
3. 安装 DSH runtime/profile（`install-engineering-runtime.sh`，按脚本中的环境变量指定 `DSH_RUNTIME_SOURCE`、`DSH_PROFILE_SOURCE`），并确保 Docker 镜像 `engineering-sandbox:24.04` 可构建/启动。
4. 在 Ciphertool `.env` 中配置模型/API Key（本仓库不包含），启动后端；群 bot 用 `DEV_LOGIN_ACCOUNT/PASSWORD` 登录调用 `/api/agent-jobs`。

## 4. 媒体桥与 root-exec

```sh
# 以 root 运行（读取微信本地加密数据）
install -d -o root -g root /opt/wechat-agent/wechat-media-bridge
cp -a wechat-media-bridge/* /opt/wechat-agent/wechat-media-bridge/
cp deploy/systemd/wx-media-bridge.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now wx-media-bridge.service
```

`deploy/root-exec/install.sh` 安装 root 队列（每 30 秒运行 `queue/*.sh`，root 执行后移入 `done/`）。这个队列是高权限接口，只有受信任的 ops 流程可以写 `queue/`，建议目录权限 `root:root 0700`。

## 5. bot 与系统服务

```sh
cp -a weixin-group-bot /opt/wechat-agent/
cp deploy/systemd/weixin-group-bot.service /etc/systemd/system/
cp deploy/systemd/wxbot-root-exec.service deploy/systemd/wxbot-root-exec.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now weixin-group-bot.service wx-media-bridge.service wxbot-root-exec.timer
journalctl -u weixin-group-bot -f
```

## 6. Superagent（可选）

`superagent/` 是 DSH superagent 的微信版本地源码，具体账号、模型、GitHub/Feishu/微信配置请按其 `SETUP.md` 和 `docs/` 执行；`cordis.patch.yml` 中的 `dsh-superagent-wechat` / `wechatmq` 插件默认关闭，需在配置中启用。

## 7. 验证

- 群里 @ 机器人：应收到引用原消息并 @ 发言人的回复；
- @ + `生图`：应提示直接以 `生图` 开头，不误生图；
- 直接发送 `生图 一只猫`：应返回图片；
- 直接发送 `生文件 做一个简单的 HTML 页面`：应提交工程任务并在完成后自动发送交付文件；
- 发送文件传输助手消息应在自身账号的“文件传输助手”中可用于调试，但请不要把测试内容发送到公开群。

## 常见问题

- 微信登录失效：需要重新扫码；token/登录数据库不要提交到 Git。
- 媒体桥无法读取：确认以 root 运行，且容器配置目录路径与 `WECHAT_RUNTIME_CONFIG` 一致。
- 微信 UI 发送失败：确认没有被其他程序抢占焦点，且 `api-token`/MCP 可用。
