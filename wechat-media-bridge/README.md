# wechat-media-bridge

微信本地媒体桥（root helper）：

- `wx-media-bridge.py`：读取微信本地缓存，解密图片/视频、定位引用消息、解析视频号 finderFeed（昵称、描述、封面图）。
- `wx-media-bridge-daemon.py`：轮询 `wxmedia_requests/req_*.json`，把结果写到对应 `resp_*.json` 并 chown 给 bot 用户。

依赖：`cryptography`、`ffmpeg`（或 `imageio-ffmpeg` 二进制）、可读的微信运行配置目录。服务以 root 运行，建议只在本机使用。详见 `docs/SETUP.md`。
