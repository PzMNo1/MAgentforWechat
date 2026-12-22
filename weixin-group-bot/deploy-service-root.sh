#!/bin/sh
set -e
BOT_DIR="${WEIXIN_BOT_DIR:-/opt/wechat-agent/weixin-group-bot}"
LOG="$BOT_DIR/deploy-service.log"
{
echo "=== deploy $(date -Is)"
install -m 0644 "$BOT_DIR/weixin-group-bot.service" /etc/systemd/system/weixin-group-bot.service
systemctl daemon-reload
systemctl enable weixin-group-bot.service
systemctl restart weixin-group-bot.service
sleep 3
systemctl is-active weixin-group-bot.service || true
systemctl status weixin-group-bot.service --no-pager -l | head -30 || true
echo '--- log'
tail -30 "$BOT_DIR/bot.log" || true
} > "$LOG" 2>&1
