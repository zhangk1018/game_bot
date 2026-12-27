#!/bin/sh
# 我的花园世界自动脚本 —— 启停管理
# 用法: ./run.sh setup | start [功能...] | stop | status | restart [功能...] | log | stats
#   首次运行先执行 ./run.sh setup 建独立环境（只需联网一次）
#   不带功能 = 跑全部功能
#   ./run.sh start 顾客 居民单   # 只跑顾客单和居民单（种植含播种/浇水/收获，始终运行）
#   ./run.sh 竞赛 22            # 省略 start 也行：只跑竞赛，且只接 22 分以上的任务
#   ./run.sh 种植 1000          # 空地优先种植仓库数量少于 1000 的鲜花
set -u
# 固定为 C locale：非 UTF-8 locale 下 pgrep 会报 illegal byte sequence 导致进程检测失效
export LC_ALL=C

DIR=$(cd "$(dirname "$0")" && pwd)
cd "$DIR" || exit 1

# 优先用程序目录下的 .venv（换机器时只依赖本地环境），再退回旧机器的固定路径
resolve_py() {
    PY="$DIR/.venv/bin/python"
    [ -x "$PY" ] || PY=/Volumes/MyData/Quantitative_trading/venv/bin/python
    [ -x "$PY" ] || PY=$(command -v python3 2>/dev/null || echo python3)
}
resolve_py

# 防止 Mac 空闲休眠把进程冻住（合盖仍会休眠：需要接电源，或关闭睡眠）
CAFFEINATE=""
command -v caffeinate >/dev/null 2>&1 && CAFFEINATE="caffeinate -i -m -s"

PIDFILE="$DIR/logs/game_auto.pid"
OUT="$DIR/logs/stdout.log"
WATCHDOG_LOG="$DIR/logs/watchdog.log"
INTERVAL=${INTERVAL:-30}

mkdir -p "$DIR/logs"

is_running() {
    [ -f "$PIDFILE" ] || return 1
    pid=$(cat "$PIDFILE" 2>/dev/null)
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    # PID 可能被系统复用，确认还是我们的守护进程（watchdog.sh 或 game_auto.py）
    ps -o command= -p "$pid" 2>/dev/null | grep -Eq "game_auto\.py|watchdog\.sh"
}

# 列出本程序相关进程（守护 sh / caffeinate / python），不用 pgrep，避免 locale 问题
bot_pids() {
    ps -axo pid=,command= | awk '/game_auto\.py|watchdog\.sh/ && !/awk/ {print $1}'
}

# 等待本程序进程全部退出，参数为最多等待秒数
wait_bots_gone() {
    n=$(( $1 * 2 ))
    while [ "$n" -gt 0 ]; do
        [ -z "$(bot_pids)" ] && return 0
        sleep 0.5
        n=$((n - 1))
    done
    [ -z "$(bot_pids)" ]
}

# 启动失败时把日志尾巴打出来，省得再去翻文件
show_log_tail() {
    if [ -s "$OUT" ]; then
        echo "---- $OUT 最后 15 行 ----"
        tail -n 15 "$OUT"
    fi
    if [ -s "$WATCHDOG_LOG" ]; then
        echo "---- $WATCHDOG_LOG 最后 5 行 ----"
        tail -n 5 "$WATCHDOG_LOG"
    fi
}

# 首次运行：在程序目录建独立虚拟环境并装依赖（只需联网一次）
setup() {
    if [ -x "$DIR/.venv/bin/python" ]; then
        PY="$DIR/.venv/bin/python"
    else
        base=$(command -v python3 2>/dev/null)
        if [ -z "$base" ]; then
            echo "找不到 python3，请先安装 Python 3.9（macOS 10.15 可用 python.org 的安装包）"
            return 1
        fi
        ver=$("$base" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
        case "$ver" in
            3.8|3.9|3.10|3.11|3.12) ;;
            *)
                echo "当前 python3 版本为 ${ver}，请安装 3.8 - 3.12"
                return 1
                ;;
        esac
        echo "创建虚拟环境：$DIR/.venv"
        "$base" -m venv "$DIR/.venv" || return 1
        PY="$DIR/.venv/bin/python"
    fi
    "$PY" -m pip install --upgrade pip >/dev/null 2>&1
    # macOS 10.15 只能用 Playwright 1.22；更新的系统用新版以匹配系统 Chrome
    REQ="$DIR/requirements.txt"
    if [ "$(sw_vers -productVersion 2>/dev/null | cut -d. -f1)" = "10" ]; then
        REQ="$DIR/requirements-macos10.15.txt"
    fi
    if ! "$PY" -m pip install -r "$REQ"; then
        echo "依赖安装失败，请检查网络后重试"
        return 1
    fi
    resolve_py
    echo "环境就绪：$PY"
    echo "启动：$DIR/run.sh start"
}

# 先取出子命令，剩下的都是功能名
CMD=${1:-}
[ $# -gt 0 ] && shift

# 页面控制台传入 --config PATH：整个配置由 config.json 决定，不再解析功能关键词
CFG_OPTS=""
while [ $# -gt 0 ]; do
    case "$1" in
        --config)
            [ $# -ge 2 ] || { echo "--config 缺少路径"; exit 1; }
            CFG_OPTS="--config $2"
            shift 2
            ;;
        --config=*)
            CFG_OPTS="--config ${1#*=}"
            shift
            ;;
        *) break ;;
    esac
done

# 允许省略 start：./run.sh 竞赛 22 等价于 ./run.sh start 竞赛 22
case "$CMD" in
    ""|setup|start|stop|restart|status|log|stats|web) ;;
    *)
        set -- "$CMD" "$@"
        CMD=start
        ;;
esac

# 把「功能名」翻译成 game_auto.py 的开关；带功能参数时默认全关，只打开列出的
# （种花/收花/浇水属于基础流程，始终运行）
FEAT_OPTS=""
if [ -n "$CFG_OPTS" ]; then
    :   # 配置文件模式：忽略功能关键词，配置里已有全部开关
elif [ "$CMD" = "web" ]; then
    :   # 控制台子命令，不解析功能关键词
elif [ $# -gt 0 ]; then
    FEAT_OPTS="--no-orders --no-racks --no-pearls --no-residents --no-guild --no-race --no-ads"
    ALL=0
    EXTRA=""
    prev=""
    for f in "$@"; do
        case "$f" in
            全部|所有|all) ALL=1 ;;
            顾客|顾客单|订单|orders)   FEAT_OPTS="$FEAT_OPTS --orders" ;;
            居民|居民单|residents)     FEAT_OPTS="$FEAT_OPTS --residents" ;;
            珍珠|pearl|pearls)         FEAT_OPTS="$FEAT_OPTS --pearls" ;;
            花架|上架|racks)           FEAT_OPTS="$FEAT_OPTS --racks" ;;
            公会|guild)                FEAT_OPTS="$FEAT_OPTS --guild" ;;
            竞赛|公会竞赛|race)        FEAT_OPTS="$FEAT_OPTS --race" ;;
            广告|ads)                  FEAT_OPTS="$FEAT_OPTS --ads" ;;
            种植|播种|浇水|plant|water) ;;   # 基础流程，始终开启；后面的数字表示低库存种植阈值
            [0-9]*)
                # 数字跟在「种植」后面 = 低库存种植阈值；否则 = 竞赛最低分值
                case "$prev" in
                    种植|播种|浇水|plant|water) EXTRA="$EXTRA --plant-under $f" ;;
                    *)                           EXTRA="$EXTRA --race-score $f" ;;
                esac
                ;;
            *)
                echo "未知功能：$f"
                echo "可选：顾客 居民单 珍珠 花架 公会 竞赛 广告 种植 all 数字（种植含播种/浇水/收获，始终运行）"
                echo "示例：$0 竞赛 22    # 只跑竞赛，只接 22 分以上的任务"
                echo "      $0 种植 1000  # 空地优先种植库存少于 1000 的鲜花"
                exit 1
                ;;
        esac
        prev="$f"
    done
    if [ "$ALL" = 1 ]; then
        FEAT_OPTS="$EXTRA"      # 全部功能，仅叠加分值参数
    else
        FEAT_OPTS="$FEAT_OPTS$EXTRA"
    fi
fi

start() {
    if is_running; then
        if [ -z "$FEAT_OPTS" ] && [ -z "$CFG_OPTS" ]; then
            echo "已在运行，PID=$(cat "$PIDFILE")"
            web_start || true
            return 0
        fi
        # 带了功能/参数或配置文件就是明确想换配置，直接按新参数重启，避免旧参数继续生效
        echo "已在运行，按新参数重启…"
        stop
    fi
    resolve_py
    if ! "$PY" -c "import playwright" >/dev/null 2>&1; then
        echo "当前 Python（${PY}）缺少 playwright 依赖"
        echo "首次运行请先执行：$DIR/run.sh setup"
        return 1
    fi
    # 有残留实例（含上次没登记进 pidfile 的守护循环）时，它会占着单实例锁，
    # 导致新进程秒退、守护循环反复报 exit code=1，必须先彻底清理
    stray=$(bot_pids)
    if [ -n "$stray" ]; then
        echo "清理已有 game_auto.py 进程：$(echo "$stray" | tr '\n' ' ')"
        kill -TERM $stray 2>/dev/null
        if ! wait_bots_gone 10; then
            echo "优雅退出超时，强制结束"
            kill -KILL $(bot_pids) 2>/dev/null
            sleep 1
        fi
    fi
    rm -f "$PIDFILE"
    # 先拉起控制台再启动挂机：挂机连上 Chrome 时控制台已就绪，才会自动补开标签页
    web_start || true
    # 外层 while 做崩溃自动重启。这里生成守护脚本，再用 python 双 fork + setsid
    # 放进独立会话，彻底和终端脱钩（macOS 没有 setsid 命令）。
    # 不再套 nohup：新会话本就不受 SIGHUP 影响，从无 tty 的环境（Web 控制台）调用时
    # macOS 的 nohup 还会往日志里写「can't detach from console」的噪声
    LOOP="$DIR/logs/watchdog.sh"
    # 配置文件模式不再传 --interval，轮询间隔由 config.json 决定
    INTERVAL_OPT="--interval $INTERVAL"
    [ -n "$CFG_OPTS" ] && INTERVAL_OPT=""
    cat > "$LOOP" <<EOF
#!/bin/sh
BAN="$DIR/logs/ban_state.json"
STATE="$DIR/logs/risk_retry.state"
DONE="$DIR/logs/risk_retry.done"
GAP=600
say() { printf '[%s] %s\n' "\$(date '+%Y-%m-%d %H:%M:%S')" "\$*" >> "$WATCHDOG_LOG"; }
run_bot() {
    ${CAFFEINATE:+$CAFFEINATE }"$PY" "$DIR/game_auto.py" $INTERVAL_OPT $CFG_OPTS $FEAT_OPTS
    code=\$?
    say "game_auto exit code=\$code"
}
while true; do
    if [ -f "\$BAN" ]; then
        # 风控锁号：锁定后 10 / 20 / 30 分钟各自动重试一次；三次都再被锁就彻底静默，
        # 等人工确认账号后删除 ban_state.json 再处理
        if [ ! -f "\$STATE" ]; then
            now=\$(date +%s)
            mt=\$(stat -f %m "\$BAN" 2>/dev/null || echo "\$now")
            printf 'ban_at=%s\nattempts=0\nlast_attempt=0\n' "\$mt" > "\$STATE"
        fi
        . "\$STATE"
        if [ "\$attempts" -ge 3 ]; then
            if [ ! -f "\$DONE" ]; then
                say "风控自动重试三次均失败，已静默，等待人工处理（确认账号后删除 \$BAN 并重新启动）"
                touch "\$DONE"
            fi
            sleep 3600
            continue
        fi
        due=\$((ban_at + GAP * (attempts + 1)))
        if [ "\$attempts" -gt 0 ] && [ "\$due" -lt \$((last_attempt + GAP)) ]; then
            due=\$((last_attempt + GAP))
        fi
        now=\$(date +%s)
        if [ "\$now" -lt "\$due" ]; then
            left=\$((due - now)); [ "\$left" -gt 30 ] && left=30
            sleep "\$left"
            continue
        fi
        attempts=\$((attempts + 1))
        printf 'ban_at=%s\nattempts=%s\nlast_attempt=%s\n' "\$ban_at" "\$attempts" "\$(date +%s)" > "\$STATE"
        say "风控自动重试第 \$attempts 次（距锁定 \$(( (now - ban_at) / 60 )) 分钟）"
        run_bot
        sleep 10
        continue
    fi
    rm -f "\$STATE" "\$DONE"
    run_bot
    sleep 10
done
EOF
    chmod +x "$LOOP"
    "$PY" -c '
import os, sys
if os.fork() > 0:
    os._exit(0)
os.setsid()
if os.fork() > 0:
    os._exit(0)
with open(sys.argv[1], "w") as f:
    f.write(str(os.getpid()))
os.execvp("/bin/sh", ["sh", sys.argv[2]])
' "$PIDFILE" "$LOOP" >> "$OUT" 2>&1 < /dev/null &
    sleep 3
    if ! is_running; then
        echo "启动失败，请查看 $OUT"
        show_log_tail
        rm -f "$PIDFILE"
        return 1
    fi
    pid=$(cat "$PIDFILE")
    # 风控锁号期间守护脚本按 10/20/30 分钟自动重试，不能当成启动失败
    if [ -f "$DIR/logs/ban_state.json" ]; then
        echo "风控锁定中：守护进程将按锁定后 10/20/30 分钟各自动重试一次，"
        echo "三次均失败则静默等待人工处理（确认账号后删除 $DIR/logs/ban_state.json）"
        return 0
    fi
    # 守护进程活着不代表 python 起来了（如被单实例锁挡住会秒退），再确认一次
    i=0
    child=""
    while [ $i -lt 20 ]; do
        child=$(ps -axo pid=,ppid=,command= | awk -v p="$pid" '$2==p && /game_auto\.py/ {print $1; exit}')
        [ -n "$child" ] && break
        sleep 0.5
        i=$((i + 1))
    done
    if [ -z "$child" ]; then
        echo "启动失败：game_auto.py 未在运行，请查看 $OUT 与 $WATCHDOG_LOG"
        show_log_tail
        kill -TERM "$pid" 2>/dev/null
        rm -f "$PIDFILE"
        return 1
    fi
    echo "已启动，PID=${pid}，日志: $OUT"
}

stop() {
    if ! is_running; then
        # pidfile 丢失但进程还在（历史遗留）：按进程名兜底清理
        stray=$(bot_pids)
        if [ -n "$stray" ]; then
            echo "pidfile 缺失，按进程清理：$(echo "$stray" | tr '\n' ' ')"
            kill -TERM $stray 2>/dev/null
            wait_bots_gone 10 || kill -KILL $(bot_pids) 2>/dev/null
        fi
        echo "未在运行"
        rm -f "$PIDFILE"
        return 0
    fi
    pid=$(cat "$PIDFILE")
    pids=$(bot_pids)
    [ -n "$pids" ] || pids="$pid"
    echo "正在停止 $(echo "$pids" | tr '\n' ' ')..."
    # 只给守护脚本和挂机 Python 发 TERM，不杀整个进程组：
    # Playwright 的 node 驱动与它们同组，组杀会让挂机在收尾时抛
    # 「Connection closed while reading from the driver」
    kill -TERM $pids 2>/dev/null
    i=0
    while [ $i -lt 20 ]; do
        [ -z "$(ps -axo pid=,command= | awk '/game_auto\.py/ && !/awk/')" ] && break
        sleep 0.5
        i=$((i + 1))
    done
    left=$(bot_pids)
    if [ -n "$left" ]; then
        echo "优雅退出超时，强制结束"
        kill -KILL $left 2>/dev/null
    fi
    rm -f "$PIDFILE"
    echo "已停止"
}

status() {
    if is_running; then
        echo "运行中，PID=$(cat "$PIDFILE")"
        ps -axo pid=,command= | awk '/game_auto\.py|watchdog\.sh/ && !/awk/ {print}' | head -5
    else
        echo "未在运行"
        return 1
    fi
}

# 本地 Web 控制台：默认后台常驻（关掉终端也能访问），挂机进程不受影响
WEB_PIDFILE="$DIR/logs/webui.pid"
WEB_LOG="$DIR/logs/webui.log"
WEB_PORT=8642

web_running() {
    [ -f "$WEB_PIDFILE" ] || return 1
    wp=$(cat "$WEB_PIDFILE" 2>/dev/null)
    [ -n "$wp" ] || return 1
    kill -0 "$wp" 2>/dev/null || return 1
    ps -o command= -p "$wp" 2>/dev/null | grep -q "webui/server.py"
}

web_urls() {
    echo "本机访问：http://127.0.0.1:$WEB_PORT"
    wip=$(ipconfig getifaddr en0 2>/dev/null || true)
    [ -n "$wip" ] && echo "局域网访问：http://$wip:$WEB_PORT"
}

web_start() {
    if web_running; then
        echo "控制台已在运行，PID=$(cat "$WEB_PIDFILE")"
        web_urls
        return 0
    fi
    if lsof -nP -iTCP:$WEB_PORT -sTCP:LISTEN >/dev/null 2>&1; then
        echo "端口 $WEB_PORT 已被其它进程占用："
        lsof -nP -iTCP:$WEB_PORT -sTCP:LISTEN | tail -n +2
        return 1
    fi
    resolve_py
    touch "$WEB_LOG"
    # 双 fork + setsid：控制台脱离当前终端，关窗口/断 SSH 后仍可访问
    # （不套 nohup：无 tty 环境下 nohup 会往日志里写 can't detach from console）
    "$PY" -c '
import os, sys
if os.fork() > 0:
    os._exit(0)
os.setsid()
if os.fork() > 0:
    os._exit(0)
with open(sys.argv[1], "w") as f:
    f.write(str(os.getpid()))
os.execvp(sys.argv[2], [sys.argv[2], "-u", sys.argv[3]])
' "$WEB_PIDFILE" "$PY" "$DIR/webui/server.py" >> "$WEB_LOG" 2>&1 < /dev/null &
    sleep 2
    if web_running; then
        echo "控制台已启动，PID=$(cat "$WEB_PIDFILE")，日志：$WEB_LOG"
        web_urls
    else
        echo "控制台启动失败，日志：$WEB_LOG"
        tail -n 15 "$WEB_LOG"
        rm -f "$WEB_PIDFILE"
        return 1
    fi
}

web_stop() {
    if ! web_running; then
        stray=$(ps -axo pid=,command= | awk '/webui\/server\.py/ && !/awk/ {print $1}')
        if [ -n "$stray" ]; then
            kill -TERM $stray 2>/dev/null
            sleep 1
            kill -KILL $stray 2>/dev/null
        fi
        rm -f "$WEB_PIDFILE"
        echo "控制台未在运行"
        return 0
    fi
    wp=$(cat "$WEB_PIDFILE")
    echo "正在停止控制台 PID=$wp ..."
    kill -TERM -"$wp" 2>/dev/null || kill -TERM "$wp" 2>/dev/null
    i=0
    while [ $i -lt 10 ]; do
        kill -0 "$wp" 2>/dev/null || break
        sleep 0.5
        i=$((i + 1))
    done
    kill -0 "$wp" 2>/dev/null && kill -KILL -"$wp" 2>/dev/null
    rm -f "$WEB_PIDFILE"
    echo "控制台已停止"
}

web_status() {
    if web_running; then
        echo "控制台运行中，PID=$(cat "$WEB_PIDFILE")"
        web_urls
    else
        echo "控制台未运行"
        return 1
    fi
}

web() {
    sub=${1:-start}
    case "$sub" in
        ""|start)   web_start ;;
        stop)       web_stop ;;
        restart)    web_stop; sleep 1; web_start ;;
        status)     web_status ;;
        log)        tail -f "$WEB_LOG" ;;
        fg)         resolve_py; exec "$PY" "$DIR/webui/server.py" ;;
        *)          echo "用法: $0 web [start|stop|restart|status|log|fg]"; return 1 ;;
    esac
}

case "$CMD" in
    setup)   setup ;;
    start)   start ;;
    stop)    stop ;;
    restart) stop; sleep 6; start ;;   # 等旧实例完全退出，避免新进程抢不到单实例锁而秒退
    status)  status ;;
    log)     tail -f "$OUT" ;;
    stats)   "$PY" "$DIR/flower_stats.py" ;;
    web)     web "$@" ;;
    *)       echo "用法: $0 {setup|start [功能...]|stop|restart [功能...]|status|log|stats|web [start|stop|status|log|fg]}"; exit 1 ;;
esac
