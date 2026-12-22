#!/bin/sh
# 以 root 执行一次即可
set -e
Q="${ROOT_EXEC_DIR:-/opt/wechat-agent/ops/root-exec}"
mkdir -p "$Q/queue" "$Q/done"
chown -R wxbot:wxbot "$Q"
chmod 755 "$Q/runner.sh"
cat > /etc/systemd/system/wxbot-root-exec.service <<UNIT
[Unit]
Description=wxbot root exec queue
[Service]
Type=oneshot
ExecStart=/opt/wechat-agent/deploy/root-exec/runner.sh
UNIT
cat > /etc/systemd/system/wxbot-root-exec.timer <<UNIT
[Unit]
Description=run wxbot root exec queue every 30s
[Timer]
OnBootSec=30
OnUnitActiveSec=30
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now wxbot-root-exec.timer
echo "根执行器已装好：把要执行的脚本丢进 $Q/queue/ 即可，结果看 $Q/root.log"
