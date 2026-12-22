# deploy

- `systemd/` — 微信群 bot、媒体桥、root-exec 的 systemd 单元示例（路径按 `/opt/wechat-agent` 填写，可自行修改）。
- `root-exec/` — root 队列 runner/install 脚本。`queue/*.sh` 会被 root 每 30 秒执行；这是高权限入口，请严格限制目录权限。

安装与启用步骤见 `docs/SETUP.md`。
