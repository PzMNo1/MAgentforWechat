#!/bin/sh
# root 执行器：每 30 秒检查一次队列，执行并记录，执行后移到 done/
Q="${ROOT_EXEC_DIR:-/opt/wechat-agent/ops/root-exec}"
LOG=$Q/root.log
for f in "$Q"/queue/*.sh; do
  [ -f "$f" ] || continue
  n=$(basename "$f")
  { echo "=== $(date '+%F %T') $n"; sh "$f" 2>&1; echo "[exit=$?]"; } >> "$LOG"
  mv "$f" "$Q/done/$n.$(date +%s)"
done
