# weixin-group-bot

Python 群机器人与调度器。主要文件：

- `weixin_group_bot.py` — MCP/UI 客户端、多群轮询、消息分类、任务队列、发送、聊天/工程/媒体处理。
- `group_memory.py` — 每群一个 SQLite 记忆库（7 天保留）。
- `aisenyu_client.py` — AISenyu 图片/视频 API（预设画幅、参考图、质量/超时配置）。
- `paomian_client.py` / `deepseek_official.py` — DeepSeek 聊天/视觉/搜索客户端。
- `engineering_sandbox_client.py` — 本地共享工程沙箱队列客户端（`生文件`）。
- `image_crop.py` — 引用图片裁剪辅助（需要 Pillow）。
- `deploy-service-root.sh`、`weixin-group-bot.service` — systemd 部署示例。

主要配置在 `.env.example`；`aisenyu.env` 和 `paomian.env` 分开存放不同 API 凭据。最小启动：

```sh
python3 weixin_group_bot.py
```

请先部署 `weixin-runtime` 并完成微信登录，否则 bot 无法读取消息或调用 UI。


说明：普通消息需要 @ 机器人才会进入聊天；直接引用机器人自己发出的消息（不必 @）也会进入聊天。图生图时只使用微信本地原图；如果微信只缓存了缩略图，会先打开会话触发原图下载并等待（`WEIXIN_FULL_IMAGE_WAIT_SECONDS`，默认 30 秒），不会用缩略图去编辑。文生图默认原样发送不扩写（设 `IMAGE_PROMPT_ENHANCE=1` 才会先用 LLM 自由扩写，无 system prompt/规则）；改图默认也不加模板（只有设置 `IMAGE_EDIT_PROMPT_TEMPLATE` 时才套用），并带 `complexity`（默认 `high`，可用 `IMAGE_EDIT_COMPLEXITY` 调整）；画幅默认 4K（`IMAGE_RESOLUTION=4k`、`IMAGE_QUALITY=max`，如 3:4=2480×3312、16:9=3840×2160），不按内容词猜画幅；输出格式可用 `IMAGE_OUTPUT_FORMAT`（当前示例 `png`，也可设 `jpeg`/`webp` 等），上游审核档 `IMAGE_MODERATION` 默认 `low`（最宽松）；画幅只通过接口的 `size` 参数控制。
