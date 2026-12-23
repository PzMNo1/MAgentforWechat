# 架构与消息流

## 1. 群消息入口

`weixin-runtime` 容器运行 Linux 微信客户端（Selkies 桌面 + Pelorus UI 自动化）以及 `wx-cli`/MCP。`weixin-group-bot` 通过本地 MCP（默认 `http://127.0.0.1:3000`）读取每个被监听群的历史，使用 `wx_history`、`wx_attachments`、`ui_tool` 等完成：

1. 轮询所有群，对比每群自己的游标（`state.json` 的 `cursors`）；
2. 识别文本、引用、图片、视频、文件、链接等消息；
3. 触发聊天、生图、生视频、生文件任务；
4. 通过 UI 自动化发送文本/媒体/文件。

每个任务进入队列后由 6 个 worker 线程并行处理（可在 `.env` 中设置 `WEIXIN_BOT_WORKERS`）。实际的微信 UI 发送由全局 UI 锁串行化，避免多个 worker 同时操作输入框。

## 2. 引用/媒体解析

`weixin-media-bridge` 是运行在 root 下的 daemon，读取微信本地缓存数据库和加密的 `.dat` 文件：

- 引用图片/视频：定位被引用的原消息，解密并复制媒体；
- 引用文章：解析准确 URL（包含对 XML 中 `&amp;` 的 HTML 实体解码）；
- 视频号卡片（appmsg type 51）：解析 `<finderFeed>` 的昵称、描述、时长，并下载封面图作为视觉参考；
- 文件：解密/读取微信接收文件供工程任务参考。

群 bot 与 daemon 通过 `wxmedia_requests/` 目录里的请求/响应 JSON 文件通信；daemon 不需要开放网络端口。

## 3. 三类生成任务

| 命令 | 处理 | 结果 |
|---|---|---|
| `生图 ...` | 画幅/参考图/尺寸推断 → AISenyu `/images/generations` 或 `/images/edits` → 保存 PNG | 图片发送到来源群 |
| `生视频 ...` | AISenyu 提交/轮询/下载视频 | 视频发送到来源群 |
| `生文件 ...` | 解析引用图片/文件/链接 → 写入本地 `engineering-sandbox/queue` → daemon 启动 DSH headless Docker 沙箱 → 轮询 → 下载交付物 | 文件发送到来源群 |

工程任务由独立的 `engineering-sandbox` daemon 在本机队列中领取，在一次性 Docker 沙箱里用 DSH（DeepSeek Harness）headless agent 执行，模型 `deepseek-flash`，可用 bash/web_search/web_fetch/read_image 等工具；每个任务独立工作区、`freshRequest=true`，不继承群聊历史和旧文件。群 bot 只负责提交、轮询和发送交付物，不需要外部 Web 服务或账号登录。

## 4. @ / 引用聊天与回复格式

- 被 @ 的消息，以及引用了机器人自己消息的引用消息（即使没有 @），都只进入聊天路径；@ 后跟 `生图/生视频/生文件` 时只回复“直接以命令开头即可，不用 @”，不执行命令。
- 回复时 bot 通过 UI 自动引用原消息并 @ 发言人；如果昵称含空格，使用唯一片段过滤 @ 候选。
- 系统提示要求：除非用户明确要求文字，否则不向生成图片中添加多余文字/标题/水印。

## 5. 群记忆

每个群一个 SQLite 记忆库（7 天保留），记录群消息和用户对话轮次；群记忆与用户记忆分别格式化后注入聊天提示，不注入工程任务（工程任务只读取本轮消息的附件/引用）。

## 6. Superagent

`superagent/` 是微信版的 DSH superagent，用于把工单/触发的流程通过微信通道交互；它和本目录的群 bot 可以共享微信媒体/通道能力，部署方式参见 `superagent/SETUP.md`。
