# MAgentforWechat

一个把 **Linux 微信 + 群消息交互 + 生图/生视频/生文件 + 工程沙箱 + Superagent** 拼起来的微信群 Agent 参考实现。

> 本仓库只包含**自定义胶水代码与本项目的修改**，不包含任何 API Key、账号密码、微信登录态、聊天数据库、群/用户隐私数据、日志或第三方二进制文件。请使用 `.env.example` 重新配置。

## 组件地图

```
微信 Linux 客户端 / 协议 / MCP
        │  (PzMNo1/weixin-runtime, MIT — 独立公开仓库)
        ▼
weixin-group-bot (本仓库 weixin-group-bot/)
  ├─ 监听多个群；@ 聊天（引用 + @ 群员回复）
  ├─ 生图 / 生视频（AISenyu API，画幅/质量/参考图处理）
  ├─ 生文件（提交 Ciphertool engineering job，DSH 沙箱执行）
  ├─ 群记忆 / 用户记忆（SQLite，分群隔离，7 天保留）
  ├─ 引用解析、URL 抓取、视频号 finderFeed 封面/描述解析
  └─ wechat-media-bridge（root helper，解密微信本地媒体/引用/封面）
        │
        ├─ PzMCiphertool（公开仓库 — 后端/前端/agent job）
        │     └─ ciphertool/agentworker/ 里的 DSH 工程沙箱 worker（本仓库）
        └─ superagent/（DSH superagent 的微信魔改版，MIT，见其 README）
```

## 目录

- `weixin-group-bot/` — 群机器人主程序，多群、@ 引用回复、命令、群记忆、媒体引用处理。
- `wechat-media-bridge/` — root 媒体桥：微信缓存解密、引用消息定位、视频号 finderFeed 封面提取。
- `ciphertool/agentworker/` — 工程模式沙箱脚本（`run-engineering-job.js`、`run-job.js`、`sandbox-run.sh` 等），需配合 `PzMCiphertool` 使用。
- `superagent/` — 魔改后的 `dsh-superagent` 源码快照（MIT，原 LICENSE 保留）。
- `deploy/` — systemd 单元、root-exec 队列。
- `docs/` — 架构、部署与安全说明。

## 功能概览

- 一个机器人可同时监听多个微信群；每个群独立游标、上下文、媒体缓存和记忆库。
- 被 @ 时只做聊天，并用**引用原消息 + @ 发言人**方式回复（含带空格昵称的 @ 处理）。
- 以 `生图` / `生视频` / `生文件` 开头的命令触发对应任务；@ + 命令会提示改用命令开头，不误触发。
- 生图：按网站生图模式做画幅识别/参考图/自定义尺寸/quality，并默认避免在画面中生成多余文字。
- 生视频：参考图/参考视频、轮询、发送。
- 生文件：提交 Ciphertool 工程任务，轮询到终态，下载交付文件并发送；支持引用文件/图片/URL/视频号。
- 引用解析：精确读取被引用消息的本地媒体、文件、链接（含 HTML 实体解码）和视频号卡片（封面+描述）。
- 群记忆：SQLite 持久化，按群隔离；用户记忆与群记忆分开标注。

## 快速部署（概览）

本仓库假设安装在 `/opt/wechat-agent/`（也可以改路径后用环境变量覆盖）：

```text
/opt/wechat-agent/
  weixin-runtime/         # 独立部署 PzMNo1/weixin-runtime，并完成 Linux 微信扫码登录
  weixin-group-bot/       # 复制本仓库 weixin-group-bot/
  wechat-media-bridge/    # 复制本仓库 wechat-media-bridge/
  deploy/                 # 复制本仓库 deploy/（含 root-exec 与 systemd 示例）
```

1. 部署 [`PzMNo1/weixin-runtime`](https://github.com/PzMNo1/weixin-runtime)，用微信扫码登录机器人账号，确认 MCP 服务监听 `127.0.0.1:3000`，`api-token` 可读。
2. 部署 [`PzMNo1/PzMCiphertool`](https://github.com/PzMNo1/PzMCiphertool) 后端/前端，并放入本仓库 `ciphertool/agentworker/` 的工程执行脚本，准备 DSH runtime 目录。
3. 把本仓库复制到 `/opt/wechat-agent`；在 `weixin-group-bot/` 下创建 `aisenyu.env` 和 `paomian.env`（参考 `.env.example`，权限 0600，**不要把真实 Key 提交到 Git**）。
4. 安装 `wechat-media-bridge`（daemon 需要 root 读取微信配置目录）和 systemd 单元（`deploy/systemd/` + `deploy/root-exec/install.sh`）。
5. 启动 `weixin-group-bot` 和 `wx-media-bridge`；在群里 @ 机器人验证聊天，再测试 `生图`、`生视频`、`生文件`。

依赖：Python 3.10+（bot 本体基本只用标准库）、PyPI `cryptography`（媒体桥）、可选 `Pillow`（图片裁剪）、`ffmpeg`（视频帧/视频号封面视频帧）、`node`（Ciphertool agentworker）、`gh`（Superagent 若接 GitHub）。详细的配置项见 `.env.example` 和 `docs/SETUP.md`。

## 配置与密钥

- `.env.example` 列出所有变量名与示例值（均为空或占位符）。
- `aisenyu.env` / `paomian.env` / Ciphertool `.env` / 微信 token、登录态需要在服务器本地生成。
- 本仓库不包含任何实际密钥；提交前已做 `sk-*`、token、password、wxid、群 ID 等模式扫描。

## 许可与归属

- 本项目新增代码：MIT（见 `LICENSE`）。
- `superagent/` 保留上游 MIT 声明（DeepSeek Harness Team）。
- `weixin-runtime`、`PzMCiphertool` 等外部项目的许可与归属见 `NOTICE.md` 和各仓库。
- 微信 Linux 客户端由腾讯提供，本项目不重分发客户端本体；使用时请遵守其许可和微信平台规则。

## 安全边界

媒体桥与 root-exec 需要 root 权限，只应部署在受信任的单机环境。不要把机器人监听端口、MCP 端口直接暴露公网；不要把真实群聊记录或用户数据提交到公开仓库。更多请见 `docs/SECURITY.md`。
