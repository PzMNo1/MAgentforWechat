# 安全与隐私说明

## 不应提交的内容

- 任何 API Key、token、密码：`aisenyu.env`、`paomian.env`、`engineering-sandbox/engineering.env`、`api-token`、`*.session.json`；
- 微信登录态：`weixin-runtime/config/` 下的数据库、密钥、`xwechat_files/`、`*.db`、登录二维码；
- 群聊/用户数据：记忆 SQLite、`state.json`、聊天导出、附件、图片、视频、日志、群 ID / 用户 wxid（公开示例中使用占位符）；
- 生成的交付物和文件、`agent-jobs/` 下所有工单目录；
- 第三方二进制：微信客户端、APK、JAR 备份、`node_modules`、ffmpeg 可执行文件、DSH runtime 打包产物。

## 权限

- 媒体桥与 root-exec 以 root 运行，仅部署在受信任的单机环境；工程沙箱 daemon 需要 Docker 权限（等同 root），不要给不可信用户。
- `api-token`、env 文件、记忆库应设为 `0600`，属主为运行用户。
- 不要把 MCP（默认 `127.0.0.1:3000`）或工程沙箱目录暴露在公网；工程沙箱只应通过本机文件队列工作，需要远程访问时放在鉴权反向代理/VPN 后面。
- root-exec `queue/` 目录是 root 任意脚本执行入口；示例安装里由运行 bot 的受信任用户 `wxbot` 拥有并可写入，写入的脚本会以 root 执行，切勿给不可信用户写权限。

## 媒体与二维码

媒体桥会读取微信本地配置目录，请确保机器和备份的访问控制。二维码/登录截图仅用于登录，不应提交或发布。

## 发布前检查

```sh
grep -RInE 'sk-[A-Za-z0-9]{10,}|ghp_|github_pat_|password[[:space:]]*=[[:space:]]*[^[:space:]]+|wxid_[a-z0-9]{8,}|[0-9]{11}@chatroom|@im\\.wechat' .
```
