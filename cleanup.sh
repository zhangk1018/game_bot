#!/bin/sh
# 定期清理：删除 Chrome 端侧 AI 模型（OptGuideOnDeviceModel，约 4G）与体积过大的日志
# 不碰 .chrome-profile 里的登录态（Cookies / Local Storage / IndexedDB / Preferences）
# 用法：./cleanup.sh（建议配合定时任务，每周日凌晨执行）
set -u

DIR=$(cd "$(dirname "$0")" && pwd)
MODEL="$DIR/.chrome-profile/OptGuideOnDeviceModel"
LOG_LIMIT=10485760          # 单个日志超过 10MB 就清空
CLEAN_LOG="$DIR/logs/cleanup.log"

mkdir -p "$DIR/logs"
now=$(date '+%Y-%m-%d %H:%M:%S')
before=$(du -sh "$DIR" 2>/dev/null | awk '{print $1}')
freed=""

if [ -d "$MODEL" ]; then
    model_size=$(du -sh "$MODEL" 2>/dev/null | awk '{print $1}')
    rm -rf "$MODEL"
    freed="$freed 端侧模型 ${model_size:-?}；"
fi

for f in "$DIR"/logs/*.log; do
    [ -f "$f" ] || continue
    [ "$f" = "$CLEAN_LOG" ] && continue
    size=$(stat -f%z "$f" 2>/dev/null || echo 0)
    if [ "$size" -gt "$LOG_LIMIT" ]; then
        # 游戏进程以 append 模式写日志，原地截断不会破坏写入句柄
        : > "$f"
        freed="$freed $(basename "$f") $(($size / 1024 / 1024))MB；"
    fi
done

find "$DIR" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null

after=$(du -sh "$DIR" 2>/dev/null | awk '{print $1}')
line="[$now] 目录 $before → $after${freed:+，清理：$freed}"
echo "$line" >> "$CLEAN_LOG"
echo "$line"

# cleanup.log 自身超过 1000 行就只保留最后 1000 行
if [ -f "$CLEAN_LOG" ] && [ "$(wc -l < "$CLEAN_LOG")" -gt 1000 ]; then
    tail -n 1000 "$CLEAN_LOG" > "$CLEAN_LOG.tmp" && mv "$CLEAN_LOG.tmp" "$CLEAN_LOG"
fi
