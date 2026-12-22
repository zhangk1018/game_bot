#!/usr/bin/env python3
"""花园管家 GardenKeeper —— 本地 Web 控制台

只用标准库：http.server + json + subprocess + threading。
监听 127.0.0.1:8642（可用环境变量 GK_PORT 修改），页面与 API 同源。

接口：
    GET  /                      页面
    GET  /api/state             运行状态 + 日志里解析出的统计
    GET  /api/config            当前配置 + 模块 schema
    PUT  /api/config            校验并保存配置（运行中会自动重启）
    POST /api/control           {action: start|stop|restart}
    GET  /api/logs?limit=500    最近日志
    GET  /api/logs/stream       SSE 实时日志 + 状态
    POST /api/water/collect     写请求文件，挂机下一轮收取水桶
    GET  /api/residents/bonus   广告加成剩余时间（挂机写入的快照）
    POST /api/residents/bonus   写请求文件，挂机下一轮看广告领取双倍金币加成
    GET  /api/flowers           鲜花品质 / 名称（来自 flower_stats.json）
    POST /api/flowers/refresh   执行 flower_stats.py 重新统计（等同 ./run.sh stats）
    GET  /api/cleanup           统计 .chrome-profile 占用与可清理空间
    POST /api/cleanup           清理缓存（deep=true 时含 AI 模型/站点文件缓存）
    GET  /api/health            健康检查

进程模型：页面是唯一启停入口，实际启动仍走 run.sh（watchdog + game_auto.py），
因此命令行用法、单实例锁、崩溃重启都保持不变。
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

# 允许在 webui/ 目录下直接 python server.py：把程序根目录加入模块搜索路径
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import modules
import sys_clean

STATIC = Path(__file__).resolve().parent / "static"
RUN_SH = ROOT / "run.sh"
PIDFILE = ROOT / "logs" / "game_auto.pid"
LOGFILE = ROOT / "logs" / "stdout.log"
WATER_FILE = ROOT / "water_state.json"
WATER_REQUEST_FILE = ROOT / "water_collect.request"
RIPEN_REQUEST_FILE = ROOT / "ripen.request"
FLOWER_SPEED_REQUEST_FILE = ROOT / "garden_flower_speed.request"
SHOP_GIFT_REQUEST_FILE = ROOT / "shop_gift.request"
SHOP_GIFT_STATE_FILE = ROOT / "shop_gift_state.json"
PEARL_FREE_REQUEST_FILE = ROOT / "pearl_free.request"
PEARL_FREE_STATE_FILE = ROOT / "pearl_free_state.json"
PEARL_HIRE_REQUEST_FILE = ROOT / "pearl_hire.request"
PEARL_HIRE_STATE_FILE = ROOT / "pearl_hire_state.json"
PEARL_PLACES_STATE_FILE = ROOT / "pearl_state.json"
GUILD_STATE_FILE = ROOT / "guild_state.json"
PEARL_DRAW_REQUEST_FILE = ROOT / "pearl_draw.request"
FEAST_REQUEST_FILE = ROOT / "feast.request"
FEAST_STATE_FILE = ROOT / "feast_state.json"
SPOOL_AUTO = ROOT / "webui" / "spool_auto.py"
MEOW_SHOP = ROOT / "webui" / "meow_shop.py"
ANT_MOVING = ROOT / "webui" / "ant_moving.py"
WELFARE_REQUEST_FILE = ROOT / "welfare_draw.request"
WELFARE_STATE_FILE = ROOT / "welfare_state.json"
RACKS_STATE_FILE = ROOT / "racks_state.json"
PEARL_DRAW_STATE_FILE = ROOT / "pearl_draw_state.json"
RESIDENT_BONUS_FILE = ROOT / "resident_bonus.request"
RESIDENT_BONUS_STATE_FILE = ROOT / "resident_bonus_state.json"
RESIDENT_AD_STATE_FILE = ROOT / "resident_ad_state.json"
RESIDENT_STATE_FILE = ROOT / "resident_state.json"
CUSTOMER_STATE_FILE = ROOT / "customer_orders_state.json"
RACE_STATE_FILE = ROOT / "race_state.json"
LAND_USAGE_FILE = ROOT / "land_usage_state.json"
HOST = os.environ.get("GK_HOST", "0.0.0.0")   # 0.0.0.0 = 同一局域网可访问
PORT = int(os.environ.get("GK_PORT", "8642"))

_control_lock = threading.Lock()
_stats_lock = threading.Lock()
_state_cache = {"at": 0.0, "running": False, "pid": 0, "cmd": ""}


# --------------------------------------------------------------------------
# 进程与状态
# --------------------------------------------------------------------------

def _read_pid() -> int:
    try:
        return int(PIDFILE.read_text().strip())
    except Exception:
        return 0


def _proc_cmd(pid: int) -> str:
    if not pid:
        return ""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=3)
        return out.stdout.decode("utf-8", "ignore").strip()
    except Exception:
        return ""


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def running_info() -> dict:
    """1.5 秒内复用上次结果，避免页面 1 秒轮询时反复起 ps"""
    now = time.time()
    if now - _state_cache["at"] < 1.5:
        return dict(_state_cache)
    pid = _read_pid()
    cmd = _proc_cmd(pid) if _pid_alive(pid) else ""
    running = bool(cmd) and ("game_auto.py" in cmd or "watchdog.sh" in cmd)
    uptime = 0
    if running:
        try:
            uptime = max(0, int(now - PIDFILE.stat().st_mtime))
        except OSError:
            uptime = 0
    _state_cache.update(at=now, running=running, pid=pid if running else 0, cmd=cmd,
                        uptime=uptime)
    return dict(_state_cache)


_PLOT_RE = re.compile(r"地块\s*(\d+)：空\s*(\d+)\s*/\s*缺水\s*(\d+)\s*/\s*生长\s*(\d+)\s*/\s*可收\s*(\d+)")
_ACTION_RE = re.compile(r"本轮执行\s*(\d+)\s*个动作")
_RACE_LEFT_RE = re.compile(r"本周剩余\s*(\d+)")


def _tail_lines(path: Path, limit: int) -> list:
    """读取文件末尾 limit 行；不整文件读入，避免日志几十 MB 时卡住"""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    chunk = min(256 * 1024, max(4096, size))
    with open(path, "rb") as f:
        f.seek(max(0, size - chunk))
        data = f.read()
    lines = data.decode("utf-8", "ignore").splitlines()
    if size > chunk and lines:
        lines = lines[1:]        # 首行可能被截断
    return lines[-limit:]


def _tail_lines_since(path: Path, hours: int, limit: int) -> list:
    """从文件末尾向前读取，返回最近 N 小时内最多 limit 行（按时间升序）。

    新日志行带完整日期；旧格式 [HH:MM:SS] 无法确定日期，视为超出时间窗口。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return []
    cutoff = datetime.now() - timedelta(hours=hours)
    block = 64 * 1024
    pos = size
    tail = b""
    out = []
    with open(path, "rb") as f:
        while pos > 0 and len(out) < limit:
            n = min(block, pos)
            pos -= n
            f.seek(pos)
            data = f.read(n) + tail
            lines = data.split(b"\n")
            tail = lines[0] if pos > 0 else b""
            complete = lines if pos == 0 else lines[1:]
            for raw in reversed(complete):
                if not raw.strip():
                    continue
                line = raw.decode("utf-8", "ignore")
                m = _TIME_RE.match(line)
                if not m or " " not in m.group(1):
                    return list(reversed(out))     # 旧格式，停止向前
                try:
                    dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    return list(reversed(out))
                if dt < cutoff:
                    return list(reversed(out))
                out.append(line)
                if len(out) >= limit:
                    break
    return list(reversed(out))


def latest_stats() -> dict:
    """从日志尾部提取页面右侧概览需要的统计（拿不到就返回空值）"""
    lines = _tail_lines(LOGFILE, 400)
    stats = {"plots": None, "last_actions": None, "race_left": None,
             "last_line": "", "last_ts": 0}
    for line in reversed(lines):
        if not stats["plots"]:
            m = _PLOT_RE.search(line)
            if m:
                stats["plots"] = {
                    "total": int(m.group(1)), "empty": int(m.group(2)),
                    "dry": int(m.group(3)), "growing": int(m.group(4)),
                    "mature": int(m.group(5)),
                }
        if stats["last_actions"] is None:
            m = _ACTION_RE.search(line)
            if m:
                stats["last_actions"] = int(m.group(1))
        if stats["race_left"] is None:
            m = _RACE_LEFT_RE.search(line)
            if m:
                stats["race_left"] = int(m.group(1))
        if stats["plots"] and stats["last_actions"] is not None \
                and stats["race_left"] is not None:
            break
    if lines:
        stats["last_line"] = lines[-1][:300]
        m = re.match(r"^\[(\d{2}):(\d{2}):(\d{2})\]", lines[-1])
        if m:
            today = datetime.now()
            ts = today.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                               second=int(m.group(3)), microsecond=0)
            stats["last_ts"] = int(ts.timestamp())
    return stats


def state_payload() -> dict:
    info = running_info()
    try:
        cfg_mtime = int(config.CONFIG_PATH.stat().st_mtime)
    except OSError:
        cfg_mtime = 0
    return {
        "running": info["running"],
        "pid": info["pid"],
        "uptime": info.get("uptime") or 0,
        "cmd": info.get("cmd") or "",
        "now": int(time.time()),
        "config_mtime": cfg_mtime,
        "log_size": LOGFILE.stat().st_size if LOGFILE.exists() else 0,
        "stats": latest_stats(),
        "last_package": latest_package(),
    }


# --------------------------------------------------------------------------
# 代码打包
# --------------------------------------------------------------------------

def share_state() -> dict:
    """分享奖励最近一次统计快照（挂机每轮写入 logs/share_reward_state.json）"""
    p = ROOT / "logs" / "share_reward_state.json"
    try:
        d = json.loads(p.read_text("utf-8"))
    except Exception:
        return {"ok": True, "status": None}
    return {"ok": True, "status": d.get("status") or None,
            "last_check": d.get("last_check"),
            "pending": d.get("pending") or {},
            "today_gain": d.get("today_gain") or {}}

# 打包策略：除了运行环境、日志和缓存，其余全部打包（源码 + 配置 + 状态数据）
# .venv / .chrome-profile 与系统版本绑定，必须在目标机器上重新生成，不能跨机复制
PACKAGE_EXCLUDE_DIRS = {
    ".venv", ".chrome-profile", "logs", "dist", "__pycache__",
    ".git", ".idea", ".vscode", ".trae",
}
PACKAGE_EXCLUDE_NAMES = {".DS_Store"}
PACKAGE_EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".tmp", ".lock", ".log", ".swp", ".request"}


def _package_files():
    """收集需要打包的文件（相对 ROOT）：完整同步源码、配置与状态数据"""
    out = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if any(part in PACKAGE_EXCLUDE_DIRS for part in rel.parts):
            continue
        if p.name in PACKAGE_EXCLUDE_NAMES or p.name.startswith(".#"):
            continue
        if p.suffix in PACKAGE_EXCLUDE_SUFFIXES:
            continue
        out.append(rel)
    return out


def make_package() -> dict:
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = f"gardenkeeper_{stamp}"
    out = dist / f"{name}.zip"
    files = _package_files()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            z.write(str(ROOT / rel), f"{name}/{rel.as_posix()}")
        z.writestr(f"{name}/启动说明.txt",
                   "花园管家 GardenKeeper\n"
                   "1. 解压到任意目录；\n"
                   "2. 首次运行：./run.sh setup（需联网安装 playwright；macOS 10.15 会自动使用\n"
                   "   requirements-macos10.15.txt）；\n"
                   "3. 启动挂机：./run.sh start --config config.json；\n"
                   "4. 打开控制台：./run.sh web，然后访问 http://127.0.0.1:8642\n"
                   "5. 本包已包含全部源码、配置与状态数据（config.json、flower_stats.json、\n"
                   "   water_state.json）；不包含 .venv、.chrome-profile、logs，\n"
                   "   目标机器首次运行需执行 setup 并在自己的 Chrome 里登录游戏。\n")
    size = out.stat().st_size
    return {"ok": True, "name": name, "file": str(out.relative_to(ROOT)),
            "size": size, "count": len(files)}


def latest_package():
    """最近一次打包结果，供页面展示"""
    dist = ROOT / "dist"
    try:
        files = sorted(dist.glob("gardenkeeper_*.zip"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    if not files:
        return None
    p = files[0]
    st = p.stat()
    return {"name": p.stem, "file": str(p.relative_to(ROOT)),
            "size": st.st_size, "mtime": int(st.st_mtime)}


# --------------------------------------------------------------------------
# 日志解析
# --------------------------------------------------------------------------

_MOD_RULES = [
    # 仅用于兼容历史日志（旧格式没有 [模块] 前缀）：新日志一律带显式模块标签，
    # 这里按「越具体越靠前」的顺序兜底；仍无法判定的标记为「未分类」，不塞进「系统」。
    ("弹窗清理", ("广告弹窗", "活动弹窗", "每日广告", "今日不再提示", "祈愿", "公告弹窗")),
    ("公会竞赛", ("公会竞赛", "竞赛")),
    ("公会种植", ("公会鲜花", "公会收获", "[公会]")),
    ("福利宝箱", ("福利宝箱", "宝箱")),
    ("巧手烹糕", ("巧手烹糕", "烹糕")),
    ("梳丝引线", ("梳丝引线", "梳丝")),
    ("喵铺消消", ("喵铺消消", "喵铺")),
    ("我的水滴", ("水滴", "水桶", "取水", "送水人", "收桶")),
    ("采集珍珠", ("珍珠",)),
    ("花艺售卖", ("花架", "上架", "花艺售卖")),
    ("顾客订单", ("顾客单", "顾客订单")),
    ("居民订单", ("居民单", "居民订单", "团体单", "广告加成")),
    ("我的商城", ("元宝礼包", "我的商城", "商城")),
    ("我的鲜花", ("鲜花统计",)),
    ("鲜花种植", ("地块", "种植", "浇水", "收获", "加速", "布局", "种花",
                  "缺省花", "补库存", "补种", "成熟", "空地", "FarmMap",
                  "鲜花", "批量", "种子")),
    ("自愈", ("断线", "重启", "顶号", "无回包", "恢复", "重连", "重试连接",
              "CDP", "Chrome", "游戏页", "会话挂死", "全屏", "重载", "卡死", "请求层")),
    # 真正的系统级历史日志（启动/停止、加载阶段、轮询汇总、配置）
    ("系统", ("本轮执行", "加载阶段", "收到停止信号", "已停止", "启动同步",
              "已载入配置", "已连接 CDP", "开始游戏", "配置项", "轮询")),
]

_ERR_WORDS = ("失败", "异常", "错误", "不可用", "超时", "挂死", "已断开", "退出")
_WARN_WORDS = ("跳过", "警告", "疑似", "上限", "不足", "未开始", "未拥有", "开发计划",
               "需看广告", "稍后", "放弃")


def infer_module(msg: str) -> str:
    """历史日志（无模块标签）的关键词兜底；判不出来返回「未分类」"""
    for name, words in _MOD_RULES:
        for w in words:
            if w in msg:
                return name
    return "未分类"


def infer_level(msg: str) -> str:
    if any(w in msg for w in _ERR_WORDS):
        return "err"
    if any(w in msg for w in _WARN_WORDS):
        return "warn"
    return "info"


_TIME_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2})\]\s?(.*)$")
_TAG_RE = re.compile(r"^\[([^\[\]]{1,20})\]\s?(.*)$")


def parse_log_line(line: str) -> dict:
    """解析一行运行日志。

    新格式：[YYYY-MM-DD HH:MM:SS] [模块] 正文 —— 模块直接取自日志自身，不做关键词猜测；
    旧格式：[HH:MM:SS] 正文 —— 仅对历史日志用 infer_module 兜底。
    """
    m = _TIME_RE.match(line)
    t, rest = (m.group(1), m.group(2)) if m else ("", line)
    tm = _TAG_RE.match(rest)
    if tm:
        mod, msg = tm.group(1), tm.group(2)
    else:
        mod, msg = infer_module(rest), rest
    return {"t": t, "mod": mod, "lv": infer_level(msg), "msg": msg}


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def ensure_config() -> dict:
    """首次访问时生成 config.json，保证 run.sh --config 有文件可读"""
    if not config.CONFIG_PATH.exists():
        cfg, _ = config.validate(config.load())
        config.save(cfg)
    return config.load()


def config_payload() -> dict:
    cfg = ensure_config()
    try:
        # 纳秒时间戳超出 JS 安全整数范围，必须用字符串传给页面，否则会被四舍五入
        mtime = str(int(config.CONFIG_PATH.stat().st_mtime_ns))
    except OSError:
        mtime = "0"
    try:
        land_total = int(json.loads((ROOT / "land_state.json").read_text("utf-8")).get("total") or 0)
    except Exception:
        land_total = 0
    return {
        "config": cfg,
        "modules": modules.MODULES,
        "groups": modules.GROUPS,
        "qualities": modules.QUALITIES,
        "log_modules": modules.LOG_MODULES,
        "mtime": mtime,
        "land_total": land_total,
    }


# --------------------------------------------------------------------------
# 控制
# --------------------------------------------------------------------------

def _run(cmd: list, timeout: int = 120) -> dict:
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=timeout)
        out = p.stdout.decode("utf-8", "ignore").strip()
        return {"code": p.returncode, "output": out[-4000:]}
    except subprocess.TimeoutExpired:
        return {"code": -1, "output": "命令超时"}
    except Exception as e:
        return {"code": -1, "output": repr(e)}


def refresh_flowers(timeout: float = 240.0) -> dict:
    """执行 flower_stats.py（等同于 ./run.sh stats），统计已拥有的鲜花后返回最新数据"""
    if not _stats_lock.acquire(blocking=False):
        return {"ok": False, "error": "鲜花统计正在进行，请稍候"}
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "flower_stats.py")],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        output = (proc.stdout or b"").decode("utf-8", "ignore")
        payload = {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "output": output[-2000:],
            "qualities": modules.QUALITIES,
            "flowers": config.flowers_by_quality(force=True),
            "counts": config.flower_quality_counts(force=True),
            "updated_at": (config.flower_stats(force=True) or {}).get("updated_at", ""),
        }
        if proc.returncode != 0:
            payload["error"] = "统计失败，游戏可能不在主场景"
            print(f"[refresh-flowers] 失败 code={proc.returncode}\n{output[-800:]}", flush=True)
        else:
            print(f"[refresh-flowers] 完成 {payload.get('updated_at')}", flush=True)
        return payload
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"统计超时（>{int(timeout)} 秒）"}
    except Exception as e:
        return {"ok": False, "error": repr(e)}
    finally:
        _stats_lock.release()


def flowers_csv() -> tuple[str, str]:
    """导出「我的鲜花」清单：(文件名, CSV 文本)，表头与页面口径一致"""
    data = config.flower_stats() or {}
    lines = ["鲜花编号,鲜花名称,品质,种植时间,朵/每块,现有库存,补充地块数"]
    for q in modules.QUALITIES:
        for it in (data.get("owned") or {}).get(q) or []:
            name = str(it.get("name") or "").replace('"', '""')
            grow = str(it.get("growTime") or "").replace('"', '""')
            per = it.get("perPlotHarvest")
            stock = it.get("stock")
            add = it.get("addPlots")
            lines.append('%s,"%s",%s,"%s",%s,%s,%s' % (
                it.get("iid") or "", name, q, grow,
                "" if per is None else per,
                "" if stock is None else stock,
                "" if add is None else add))
    filename = "flowers_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M%S")
    return filename, "\n".join(lines) + "\n"


def water_payload() -> dict:
    """读取挂机每轮写入的 water_state.json（水滴 / 水桶 / 缺水）"""
    try:
        data = json.loads(WATER_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    return {"ok": True, "water": data}


def water_collect() -> dict:
    """控制台「收取水桶」：写请求文件，由挂机下一轮执行（避免第二个 CDP 连接抢页面）"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    if not (cfg.get("modules", {}).get("water", {}) or {}).get("enabled", True):
        return {"ok": False, "error": "「我的水滴」模块未开启"}
    try:
        if WATER_REQUEST_FILE.exists() and time.time() - WATER_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        WATER_REQUEST_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True, "msg": "已提交，挂机将在下一轮收取水桶"}


def garden_ripen(body=None) -> dict:
    """控制台「立即成熟」：写请求文件，挂机下一轮用加速卡把已种鲜花全部催熟"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    g = (cfg.get("modules", {}) or {}).get("garden", {}) or {}
    if not g.get("enabled", True):
        return {"ok": False, "error": "「鲜花种植」模块未开启"}
    mode = str((body or {}).get("mode") or "").strip()
    if mode not in ("all", "card"):
        mode = "all"
    try:
        if RIPEN_REQUEST_FILE.exists() and time.time() - RIPEN_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        RIPEN_REQUEST_FILE.write_text(json.dumps({"at": int(time.time()), "mode": mode}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    label = "全部加速" if mode == "all" else "加速"
    return {"ok": True, "queued": True, "mode": mode,
            "msg": f"已提交「{label}」，挂机将在下一轮把已种鲜花全部催熟"}


def garden_flower_speed(body=None) -> dict:
    """控制台「地块使用-加速」：写请求文件，挂机下一轮用加速卡催熟指定品种"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    g = (cfg.get("modules", {}) or {}).get("garden", {}) or {}
    if not g.get("enabled", True):
        return {"ok": False, "error": "「鲜花种植」模块未开启"}
    try:
        fid = int((body or {}).get("flowerId") or 0)
    except (TypeError, ValueError):
        fid = 0
    if fid <= 0:
        return {"ok": False, "error": "缺少有效的鲜花 id"}
    try:
        if FLOWER_SPEED_REQUEST_FILE.exists() \
                and time.time() - FLOWER_SPEED_REQUEST_FILE.stat().st_mtime < 60:
            try:
                old = int((json.loads(FLOWER_SPEED_REQUEST_FILE.read_text("utf-8")) or {}).get("flowerId") or 0)
            except Exception:
                old = 0
            if old == fid:
                return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        FLOWER_SPEED_REQUEST_FILE.write_text(
            json.dumps({"at": int(time.time()), "flowerId": fid}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": "已提交，挂机将在下一轮用加速卡催熟该鲜花"}


def shop_gift_state() -> dict:
    """读取挂机写入的免费元宝礼包状态"""
    try:
        data = json.loads(SHOP_GIFT_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    return {"ok": True, "gift": data}


def shop_gift_claim() -> dict:
    """控制台「免费元宝礼包」：写请求文件，挂机下一轮看广告领取"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    shop = (cfg.get("modules", {}) or {}).get("shop") or {}
    if shop.get("enabled") is False:
        return {"ok": False, "error": "「我的商城」已关闭"}
    try:
        if SHOP_GIFT_REQUEST_FILE.exists() and time.time() - SHOP_GIFT_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        SHOP_GIFT_REQUEST_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": "已提交，挂机将在下一轮看广告领取免费元宝礼包"}


def pearl_free_state() -> dict:
    """读取挂机写入的免费珍珠领取状态与抽奖状态"""
    try:
        data = json.loads(PEARL_FREE_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    try:
        draw = json.loads(PEARL_DRAW_STATE_FILE.read_text("utf-8"))
    except Exception:
        draw = {}
    # 顺带返回当前配置的预算，页面在空闲时用它提示「下次抽奖预算」
    try:
        pearls = ((ensure_config().get("modules") or {}).get("pearls") or {})
        draw["config_budget"] = int(pearls.get("draw_budget") or 0)
    except Exception:
        pass
    try:
        places = json.loads(PEARL_PLACES_STATE_FILE.read_text("utf-8"))
    except Exception:
        places = {}
    return {"ok": True, "free": data, "draw": draw, "places": places}


def pearl_hire_state() -> dict:
    """读取挂机写入的每日雇佣书领取状态"""
    try:
        data = json.loads(PEARL_HIRE_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    return {"ok": True, "hire": data}


def pearl_hire_claim() -> dict:
    """控制台「领取雇佣书」：写请求文件，挂机下一轮调 gs.pearl.recvDailyFree 领取"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    # 每日雇佣书是手动领取动作，不依赖「采集珍珠」自动模块是否开启
    # 状态已同步今天领过就不再发请求，避免无意义的写请求
    try:
        cur = json.loads(PEARL_HIRE_STATE_FILE.read_text("utf-8"))
    except Exception:
        cur = {}
    if cur.get("today_date") == time.strftime("%Y-%m-%d") and cur.get("claimed"):
        return {"ok": True, "msg": "今日已领取雇佣书，明天可再领 2 个"}
    try:
        if PEARL_HIRE_REQUEST_FILE.exists() and time.time() - PEARL_HIRE_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        PEARL_HIRE_REQUEST_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": "已提交，挂机将在下一轮领取每日雇佣书（2 个）"}


def guild_state() -> dict:
    """读取挂机写入的公会地块状态（每块地的等级/鲜花/工作状态）"""
    try:
        data = json.loads(GUILD_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    data["ok"] = True
    return data


def pearl_draw_start() -> dict:
    """控制台「珍珠抽奖」按钮：写请求文件，挂机下一轮按预算开抽"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    pearls = (cfg.get("modules", {}) or {}).get("pearls") or {}
    if pearls.get("enabled") is False:
        return {"ok": False, "error": "「采集珍珠」已关闭"}
    budget = int(pearls.get("draw_budget") or 0)
    if budget < 100:
        return {"ok": False, "error": "每次抽奖预算不足 100 珍珠，请在参数中设置"}
    try:
        if PEARL_DRAW_REQUEST_FILE.exists() and time.time() - PEARL_DRAW_REQUEST_FILE.stat().st_mtime < 120:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        PEARL_DRAW_REQUEST_FILE.write_text(
            json.dumps({"at": int(time.time()), "budget": budget}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": f"已提交，挂机下一轮按预算 {budget} 珍珠抽奖"}


def feast_state() -> dict:
    """巧手烹糕：挂机写入的会话状态 + 当前配置（次数/保留）"""
    try:
        data = json.loads(FEAST_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    try:
        fe = ((ensure_config().get("modules") or {}).get("feast") or {})
        data["config_times"] = int(fe.get("times") or 0)
        data["config_reserve"] = int(fe.get("reserve") or 0)
    except Exception:
        pass
    return {"ok": True, "state": data}


def feast_start() -> dict:
    """控制台「开始制作」：按配置的次数/保留份数写请求文件，挂机下一轮执行"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    fe = (cfg.get("modules", {}) or {}).get("feast") or {}
    if fe.get("enabled") is False:
        return {"ok": False, "error": "「巧手烹糕」已关闭"}
    times = int(fe.get("times") or 0)
    reserve = int(fe.get("reserve") or 0)
    try:
        if FEAST_REQUEST_FILE.exists() and time.time() - FEAST_REQUEST_FILE.stat().st_mtime < 120:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        FEAST_REQUEST_FILE.write_text(
            json.dumps({"at": int(time.time()), "times": times, "reserve": reserve}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    plan = f"{times} 次" if times > 0 else "材料用完为止"
    return {"ok": True, "queued": True, "msg": f"已提交，挂机下一轮制作（{plan}）"}


def meow_ctl(action: str, games: int = 1) -> dict:
    """《喵铺消消》自动游玩：调用 meow_shop.py"""
    if not MEOW_SHOP.exists():
        return {"ok": False, "error": "缺少 meow_shop.py"}
    py = ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    cmd = [str(py), str(MEOW_SHOP), action]
    if action == "start":
        cmd += ["--games", str(max(1, int(games or 1)))]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "页面响应超时，请确认游戏页面已打开"}
    except Exception as e:
        return {"ok": False, "error": f"调用失败：{e}"}
    lines = [x for x in r.stdout.decode("utf-8", "ignore").splitlines() if x.strip()]
    if not lines:
        err = r.stderr.decode("utf-8", "ignore").strip()[-300:]
        return {"ok": False, "error": err or "自动游玩无输出"}
    try:
        return json.loads(lines[-1])
    except Exception:
        return {"ok": False, "error": lines[-1][:300]}


def ant_ctl(action: str, games: int = 1) -> dict:
    """《行蚁搬画》自动游玩：调用 ant_moving.py"""
    if not ANT_MOVING.exists():
        return {"ok": False, "error": "缺少 ant_moving.py"}
    py = ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    cmd = [str(py), str(ANT_MOVING), action]
    if action == "start":
        cmd += ["--games", str(max(1, int(games or 1)))]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=40)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "页面响应超时，请确认游戏页面已打开"}
    except Exception as e:
        return {"ok": False, "error": f"调用失败：{e}"}
    lines = [x for x in r.stdout.decode("utf-8", "ignore").splitlines() if x.strip()]
    if not lines:
        err = r.stderr.decode("utf-8", "ignore").strip()[-300:]
        return {"ok": False, "error": err or "自动游玩无输出"}
    try:
        return json.loads(lines[-1])
    except Exception:
        return {"ok": False, "error": lines[-1][:300]}


# 状态轮询缓存：spool 状态每次都要起 Python + Playwright 连游戏页，2~5 秒级轮询太贵
_STATUS_CACHE_TTL = 10.0
_status_cache = {}


def cached_status(key: str, fn) -> dict:
    """状态类接口 10 秒内直接返回缓存，避免反复拉起子进程"""
    now = time.time()
    hit = _status_cache.get(key)
    if hit and now - hit[0] < _STATUS_CACHE_TTL:
        return hit[1]
    val = fn()
    _status_cache[key] = (now, val)
    return val


def drop_status_cache(key: str) -> None:
    """启停操作后立刻失效缓存，下一次轮询拿到最新状态"""
    _status_cache.pop(key, None)


def spool_ctl(action: str) -> dict:
    """《梳丝引线》自动游玩：调用 spool_auto.py（需 .venv 里的 playwright）"""
    if not SPOOL_AUTO.exists():
        return {"ok": False, "error": "缺少 spool_auto.py"}
    py = ROOT / ".venv" / "bin" / "python"
    if not py.exists():
        py = Path(sys.executable)
    try:
        r = subprocess.run([str(py), str(SPOOL_AUTO), action],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=40)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "页面响应超时，请确认游戏页面已打开"}
    except Exception as e:
        return {"ok": False, "error": f"调用失败：{e}"}
    lines = [x for x in r.stdout.decode("utf-8", "ignore").splitlines() if x.strip()]
    if not lines:
        err = r.stderr.decode("utf-8", "ignore").strip()[-300:]
        return {"ok": False, "error": err or "自动游玩无输出"}
    try:
        return json.loads(lines[-1])
    except Exception:
        return {"ok": False, "error": lines[-1][:300]}


def pearl_free_claim() -> dict:
    """控制台「免费珍珠领取」：写请求文件，挂机下一轮看广告领取"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    pearls = (cfg.get("modules", {}) or {}).get("pearls") or {}
    if pearls.get("enabled") is False:
        return {"ok": False, "error": "「采集珍珠」已关闭"}
    try:
        if PEARL_FREE_REQUEST_FILE.exists() and time.time() - PEARL_FREE_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        PEARL_FREE_REQUEST_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": "已提交，挂机将在下一轮看广告领取免费珍珠"}


def racks_state() -> dict:
    """读取挂机写入的花架售卖状态（台位、花艺、剩余时间）"""
    try:
        data = json.loads(RACKS_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    return {"ok": True, "racks": data.get("racks") or [],
            "updated_at": data.get("updated_at") or ""}


def welfare_state() -> dict:
    """读取挂机写入的福利宝箱状态（x/8 与下次恢复时间）"""
    try:
        data = json.loads(WELFARE_STATE_FILE.read_text("utf-8"))
    except Exception:
        data = {}
    return {"ok": True, "box": data}


def welfare_draw() -> dict:
    """控制台「抽奖」：写请求文件，挂机下一轮把攒下的次数一次领完"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    try:
        if WELFARE_REQUEST_FILE.exists() and time.time() - WELFARE_REQUEST_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        WELFARE_REQUEST_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True,
            "msg": "已提交，挂机下一轮抽奖（约 30 秒内）"}


def resident_bonus() -> dict:
    """控制台「看广告得加成」：写请求文件，由挂机下一轮执行（避免第二个 CDP 连接抢页面）"""
    info = running_info()
    if not info.get("running"):
        return {"ok": False, "error": "挂机未运行，请先启动挂机"}
    cfg = ensure_config()
    if not (cfg.get("modules", {}).get("residents", {}) or {}).get("enabled", True):
        return {"ok": False, "error": "「居民订单」模块未开启"}
    try:
        if RESIDENT_BONUS_FILE.exists() and time.time() - RESIDENT_BONUS_FILE.stat().st_mtime < 60:
            return {"ok": True, "queued": True, "msg": "已提交，等待挂机执行"}
        RESIDENT_BONUS_FILE.write_text(json.dumps({"at": int(time.time())}), "utf-8")
    except OSError as e:
        return {"ok": False, "error": f"写入请求失败：{e}"}
    return {"ok": True, "queued": True, "msg": "已提交，挂机将在下一轮看广告领取加成"}


def garden_speed_state() -> dict:
    """加速卡状态：今日全部加速已用次数 + 拥有张数（挂机每轮写入）"""
    try:
        data = json.loads((ROOT / "garden_speed_state.json").read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return {"ok": True, **data}


def resident_bonus_status() -> dict:
    """读取挂机写入的广告加成剩余时间快照 + 普通居民单看广告元宝统计"""
    try:
        data = json.loads(RESIDENT_BONUS_STATE_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    try:
        ad = json.loads(RESIDENT_AD_STATE_FILE.read_text("utf-8"))
        if not isinstance(ad, dict):
            ad = {}
    except Exception:
        ad = {}
    return {
        "ok": True,
        "active": bool(data.get("active")),
        "remainSec": int(data.get("remainSec") or 0),
        "endTime": int(data.get("endTime") or 0),
        "canAd": data.get("canAd"),
        "updated_at": data.get("updated_at") or "",
        "bot_running": bool(running_info().get("running")),
        "ad": ad,
    }


def resident_state() -> dict:
    """今日各类型居民单完成数量与上限（挂机每轮写入 resident_state.json）"""
    try:
        data = json.loads(RESIDENT_STATE_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    # 跨零点后快照还是昨天的：完成数与暂停标记都按新的一天处理
    today = time.strftime("%Y-%m-%d")
    fresh = data.get("date") == today
    return {"ok": True,
            "date": data.get("date") or "",
            "counts": (data.get("counts") or {}) if fresh else {},
            "limits": data.get("limits") or {},
            "paused": bool(data.get("paused")) and fresh,
            "updated_at": data.get("updated_at") or ""}


def customer_orders_state() -> dict:
    """今日顾客单已完成数 / 可接单上限（挂机写入 customer_orders_state.json）"""
    try:
        data = json.loads(CUSTOMER_STATE_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    today = time.strftime("%Y-%m-%d")
    done = int(data.get("done") or 0) if data.get("date") == today else 0
    limit = int(data.get("limit") or 0)
    return {"ok": True, "date": data.get("date") or "",
            "done": done, "limit": limit,
            "paused": bool(limit > 0 and done >= limit),
            "updated_at": data.get("updated_at") or ""}


def race_state() -> dict:
    """认领中的竞赛任务快照（挂机写入 race_state.json）"""
    try:
        data = json.loads(RACE_STATE_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return {"ok": True,
            "quota": int(data.get("quota") or 0),
            "status": int(data.get("status") or 0),
            "note": data.get("note") or "",
            "mine": data.get("mine") or [],
            "updated_at": data.get("updated_at") or ""}


def land_usage() -> dict:
    """当前地块使用情况：按鲜花品种汇总（挂机写入 land_usage_state.json）"""
    try:
        data = json.loads(LAND_USAGE_FILE.read_text("utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    return {"ok": True,
            "total": int(data.get("total") or 0),
            "rows": data.get("rows") or [],
            "updated_at": data.get("updated_at") or ""}


def control(action: str) -> dict:
    """启停统一走 run.sh，保持与命令行一致的行为"""
    with _control_lock:
        ensure_config()
        cfg_arg = ["--config", str(config.CONFIG_PATH)]
        if action == "start":
            res = _run([str(RUN_SH), "start"] + cfg_arg)
        elif action == "stop":
            res = _run([str(RUN_SH), "stop"])
        elif action == "restart":
            res = _run([str(RUN_SH), "restart"] + cfg_arg)
        else:
            return {"ok": False, "error": f"未知操作：{action}"}
        _state_cache["at"] = 0        # 让下一次状态查询重新取进程信息
        info = running_info()
        return {"ok": res["code"] == 0, "output": res["output"],
                "running": info["running"], "pid": info["pid"]}


def save_config(payload: dict) -> dict:
    """校验 + 原子保存；运行中由挂机进程下一轮热更新，不重启进程（重启会断 CDP、可能误杀 Chrome）"""
    base_mtime = payload.pop("base_mtime", None) if isinstance(payload, dict) else None
    # 必须携带页面加载时的配置版本：旧页面（或没刷新的页面）不允许覆盖新配置
    if base_mtime is None or not str(base_mtime).isdigit():
        return {"ok": False, "stale": True,
                "errors": {"_": "页面版本过旧，请刷新页面后再保存"}}
    try:
        current = str(int(config.CONFIG_PATH.stat().st_mtime_ns))
    except OSError:
        current = "0"
    # 时间戳用字符串比较，避免 JS 大整数精度丢失导致永远判定为“已被修改”
    if str(base_mtime) != current:
        return {"ok": False, "stale": True,
                "errors": {"_": "配置已被其他页面修改，请刷新页面后再保存"}}
    clean, errors = config.validate(payload)
    if errors:
        return {"ok": False, "errors": errors}
    config.save(clean)
    try:
        mtime = str(int(config.CONFIG_PATH.stat().st_mtime_ns))
    except OSError:
        mtime = "0"
    info = running_info()
    return {"ok": True, "restarting": False, "hot": bool(info["running"]),
            "config": clean, "mtime": mtime}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "GardenKeeper/0.2"

    def log_message(self, fmt, *args):
        # 访问日志只写 stderr，不污染运行日志
        pass

    # ---------- 基础输出 ----------
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _file(self, path: Path):
        if not path.exists() or not path.is_file():
            self._json({"ok": False, "error": "not found"}, 404)
            return
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }.get(path.suffix, "application/octet-stream")
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _csv(self, text: str, filename: str):
        # BOM 让 Excel 直接按 UTF-8 打开中文表头
        data = ("\ufeff" + text).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---------- 路由 ----------
    def _same_origin(self) -> bool:
        """写操作校验 Origin：局域网开放后，阻止其它网站跨站调用控制接口"""
        origin = self.headers.get("Origin")
        if not origin:
            return True          # curl / 同源请求可能不带 Origin
        host = self.headers.get("Host") or ""
        try:
            return urlparse(origin).netloc == host
        except Exception:
            return False

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path in ("/", "/index.html"):
            self._file(STATIC / "index.html")
        elif path.startswith("/static/"):
            rel = path[len("/static/"):]
            if ".." in rel:
                self._json({"ok": False, "error": "bad path"}, 400)
                return
            self._file(STATIC / rel)
        elif path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif path == "/api/health":
            self._json({"ok": True, "time": int(time.time())})
        elif path == "/api/state":
            self._json(state_payload())
        elif path == "/api/config":
            self._json(config_payload())
        elif path == "/api/flowers":
            # force=True：每次都重新读 flower_stats.json，避免下拉展开时拿到进程内旧缓存
            self._json({
                "qualities": modules.QUALITIES,
                "flowers": config.flowers_by_quality(force=True),
                "counts": config.flower_quality_counts(force=True),
                "updated_at": (config.flower_stats(force=True) or {}).get("updated_at", ""),
            })
        elif path == "/api/flowers/export.csv":
            filename, text = flowers_csv()
            self._csv(text, filename)
        elif path == "/api/water":
            self._json(water_payload())
        elif path == "/api/shop/gift":
            self._json(shop_gift_state())
        elif path == "/api/pearl/free":
            self._json(pearl_free_state())
        elif path == "/api/pearl/hire":
            self._json(pearl_hire_state())
        elif path == "/api/guild/state":
            self._json(guild_state())
        elif path == "/api/feast/state":
            self._json(feast_state())
        elif path == "/api/spool/status":
            self._json(cached_status("spool", lambda: spool_ctl("status")))
        elif path == "/api/meow/status":
            self._json(cached_status("meow", lambda: meow_ctl("status")))
        elif path == "/api/ant/status":
            self._json(cached_status("ant", lambda: ant_ctl("status")))
        elif path == "/api/share/status":
            self._json(share_state())
        elif path == "/api/welfare":
            self._json(welfare_state())
        elif path == "/api/racks":
            self._json(racks_state())
        elif path == "/api/garden/speed":
            self._json(garden_speed_state())
        elif path == "/api/residents/bonus":
            self._json(resident_bonus_status())
        elif path == "/api/residents/state":
            self._json(resident_state())
        elif path == "/api/orders/state":
            self._json(customer_orders_state())
        elif path == "/api/race/state":
            self._json(race_state())
        elif path == "/api/garden/usage":
            self._json(land_usage())
        elif path == "/api/logs":
            q = parse_qs(u.query)
            try:
                limit = max(1, min(5000, int((q.get("limit") or ["500"])[0])))
            except ValueError:
                limit = 500
            raw_hours = (q.get("hours") or [""])[0]
            if raw_hours:
                try:
                    hours = max(1, min(24, int(raw_hours)))
                except ValueError:
                    hours = 24
                lines = _tail_lines_since(LOGFILE, hours, limit)
            else:
                lines = _tail_lines(LOGFILE, limit)
            items = [parse_log_line(x) for x in lines]
            self._json({"logs": items})
        elif path == "/api/logs/stream":
            self._stream_logs()
        elif path == "/api/package":
            self._json({"ok": True, "last": latest_package()})
        elif path == "/api/cleanup":
            self._json(sys_clean.scan())
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        if not self._same_origin():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        path = urlparse(self.path).path
        if path == "/api/control":
            body = self._body()
            action = (body.get("action") or "").strip()
            self._json(control(action))
        elif path == "/api/water/collect":
            self._json(water_collect())
        elif path == "/api/garden/ripen":
            self._json(garden_ripen(self._body()))
        elif path == "/api/garden/flower-speed":
            self._json(garden_flower_speed(self._body()))
        elif path == "/api/shop/gift":
            self._json(shop_gift_claim())
        elif path == "/api/pearl/free":
            self._json(pearl_free_claim())
        elif path == "/api/pearl/hire":
            self._json(pearl_hire_claim())
        elif path == "/api/pearl/draw":
            self._json(pearl_draw_start())
        elif path == "/api/feast/start":
            self._json(feast_start())
        elif path == "/api/spool/start":
            drop_status_cache("spool")
            self._json(spool_ctl("start"))
        elif path == "/api/spool/stop":
            drop_status_cache("spool")
            self._json(spool_ctl("stop"))
        elif path == "/api/meow/start":
            drop_status_cache("meow")
            body = self._body() or {}
            self._json(meow_ctl("start", body.get("games", 1)))
        elif path == "/api/meow/stop":
            drop_status_cache("meow")
            self._json(meow_ctl("stop"))
        elif path == "/api/ant/start":
            drop_status_cache("ant")
            body = self._body() or {}
            self._json(ant_ctl("start", body.get("games", 1)))
        elif path == "/api/ant/stop":
            drop_status_cache("ant")
            self._json(ant_ctl("stop"))
        elif path == "/api/welfare/draw":
            self._json(welfare_draw())
        elif path == "/api/residents/bonus":
            self._json(resident_bonus())
        elif path == "/api/package":
            try:
                self._json(make_package())
            except Exception as e:
                self._json({"ok": False, "error": repr(e)}, 500)
        elif path == "/api/cleanup":
            try:
                body = self._body()
                cats = body.get("categories")
                self._json(sys_clean.clean(deep=bool(body.get("deep")),
                                           categories=cats if isinstance(cats, list) else None))
            except Exception as e:
                self._json({"ok": False, "error": repr(e)}, 500)
        elif path == "/api/flowers/refresh":
            try:
                self._json(refresh_flowers())
            except Exception as e:
                self._json({"ok": False, "error": repr(e)}, 500)
        elif path == "/api/logs/clear":
            # 只清页面侧列表，不动运行日志文件
            self._json({"ok": True})
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_PUT(self):
        if not self._same_origin():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        path = urlparse(self.path).path
        if path == "/api/config":
            self._json(save_config(self._body()))
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    # ---------- SSE ----------
    def _sse_send(self, event: str, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False)
        self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _stream_logs(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            # 连接/重连时让页面清空旧列表；历史日志由页面按所选时间范围调用 /api/logs 拉取
            self._sse_send("reset", {})
            pos = LOGFILE.stat().st_size if LOGFILE.exists() else 0
            last_state = 0.0
            while True:
                time.sleep(0.5)
                try:
                    size = LOGFILE.stat().st_size
                except OSError:
                    size = 0
                if size < pos:            # 日志被清空/轮转
                    pos = 0
                if size > pos:
                    with open(LOGFILE, "rb") as f:
                        f.seek(pos)
                        data = f.read(size - pos)
                    pos = size
                    text = data.decode("utf-8", "ignore")
                    for line in text.splitlines():
                        if line.strip():
                            self._sse_send("log", parse_log_line(line))
                now = time.time()
                if now - last_state >= 3:
                    last_state = now
                    self._sse_send("state", state_payload())
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class Server(ThreadingHTTPServer):
    """忽略浏览器关闭 SSE 连接时的 ConnectionReset，避免刷 traceback"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def lan_ip() -> str:
    """取本机局域网 IP（不真正发包，只让系统选出口网卡）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def main() -> int:
    ensure_config()
    httpd = Server((HOST, PORT), Handler)
    print(f"本机访问：http://127.0.0.1:{PORT}")
    if HOST in ("0.0.0.0", ""):
        print(f"局域网访问：http://{lan_ip()}:{PORT}")
        print("提示：局域网内可直接控制挂机，请仅在可信网络使用")
    else:
        print(f"监听地址：http://{HOST}:{PORT}")
    print(f"程序目录：{ROOT}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出控制台（挂机进程不受影响）")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
